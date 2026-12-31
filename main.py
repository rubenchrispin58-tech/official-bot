import asyncio
import base64
import hashlib
import hmac
import io
import json
import logging
import math
import os
import random
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
    WebAppInfo,
)
from cryptography.fernet import Fernet, InvalidToken
from PIL import Image, ImageDraw, ImageFilter, ImageFont

import mt5_bot
import signals
from po_client import POError, PocketOptionWS, validate_ssid

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
log = logging.getLogger("b2k_stable_bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if "REMPLACE" in BOT_TOKEN.upper():   # valeur provisoire : le serveur web tourne, le bot attend le vrai token
    BOT_TOKEN = ""
PORT = int(os.getenv("PORT", "10000"))
PUBLIC_URL = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")   # fourni tout seul par Render
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip() or PUBLIC_URL
KEEP_ALIVE = os.getenv("KEEP_ALIVE", "1").strip() != "0"   # empêche Render gratuit de s'endormir

ADMIN_USERNAME = "b2k_ruben"
# Seul cet ID Telegram a l'auto-trading et les commandes admin (un pseudo peut changer de main, pas un ID).
ADMIN_ID = int(os.getenv("ADMIN_ID", "").strip() or 8557941525)
ADMIN_URL = f"https://t.me/{ADMIN_USERNAME}"
PROMO_CODE = "FRIENDXYZLOERADB"
PARTNER_LINK = "https://pocket-friends.co/r/xyzloeradb"

STATE_FILE = Path(__file__).parent / "bot_state.json"
ASSETS_DIR = Path(__file__).parent / "assets"
ASSETS_DIR.mkdir(parents=True, exist_ok=True)

OTC_PAIRS = [
    "GBP/USD OTC",
    "AED/CNY OTC",
    "AUD/CAD OTC",
    "NZD/CHF OTC",
    "EUR/USD OTC",
    "GBP/JPY OTC",
    "EUR/GBP OTC",
]
MARKET_PICKS = [
    "Bitcoin",
    "Ethereum",
    "100 GBP",
    "CAC40",
]
ALL_PAIRS = OTC_PAIRS + MARKET_PICKS
TIMEFRAMES = {"S5": 5, "S15": 15, "S30": 30, "M1": 60, "M5": 300}

# Paire affichée dans le bot -> code d'actif Pocket Option.
# Les paires OTC sont standard ; vérifie les 4 marchés réels (Bitcoin, Ethereum, 100 GBP, CAC40)
# sur ta plateforme : un code inconnu donnera "Ordre refusé" dans Telegram, sans rien casser.
PO_ASSETS = {
    "GBP/USD OTC": "GBPUSD_otc",
    "AED/CNY OTC": "AEDCNY_otc",
    "AUD/CAD OTC": "AUDCAD_otc",
    "NZD/CHF OTC": "NZDCHF_otc",
    "EUR/USD OTC": "EURUSD_otc",
    "GBP/JPY OTC": "GBPJPY_otc",
    "EUR/GBP OTC": "EURGBP_otc",
    "Bitcoin": "BTCUSD",
    "Ethereum": "ETHUSD",
    "100 GBP": "100GBP",
    "CAC40": "F40EUR",
    # Paires crypto du mini-app (symbole Binance -> code Pocket Option ; à vérifier sur ta plateforme)
    "BTCUSDT": "BTCUSD",
    "ETHUSDT": "ETHUSD",
    "SOLUSDT": "SOLUSD",
    "BNBUSDT": "BNBUSD",
    "XRPUSDT": "XRPUSD",
}


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


# Sécurités auto-trading
AUTO_MAX_STAKE = _env_float("AUTO_MAX_STAKE", 100.0)          # plafond de mise (martingale incluse)
ALLOW_REAL_ACCOUNT = os.getenv("ALLOW_REAL_ACCOUNT", "").strip() == "1"  # compte réel interdit par défaut
PAYOUT = _env_float("PAYOUT", 92.0) / 100                     # gain payé par trade gagnant, pour les tests
RESULT_GRACE_S = 40                                            # attente du résultat après l'expiration


# ───────────────────────────── Sauvegarde Persistante ─────────────────────────────
def default_session() -> dict:
    return {
        "opened": 0, "wins": 0, "losses": 0, "ties": 0, "unknown": 0,
        "pnl": 0.0, "loss_streak": 0, "lat_sum": 0.0, "lat_n": 0,
        "marks": "",   # un caractère par trade : W, L, T ou ?
    }


def default_autotrade() -> dict:
    return {
        "enabled": False,
        "max_trades": 5,
        "base_stake": 1.0,
        "martingale": False,
        "mult": 2.0,
        "pair": "EUR/USD OTC",   # paire et durée jouées par la boucle automatique
        "tf": "M1",
        "chat_id": None,          # où envoyer les notifications de la boucle
        "continuous": True,       # enchaîne les sessions sans s'arrêter (compte démo seulement)
        "loss_limit": 10.0,       # arrêt quand la perte depuis le lancement atteint ce montant ($)
        "run_pnl": 0.0,           # résultat depuis le dernier lancement
        "sessions": 0,
        "engine": "random",       # "random" : tirage au hasard ; "real" : analyse des vraies bougies
        "stats": {"random": [0, 0, 0.0], "real": [0, 0, 0.0]},   # gagnés, perdus, résultat en $
        "total_pnl": 0.0,
        "total_trades": 0,
        "session": default_session(),
    }


class PersistentState:
    def __init__(self, path: Path):
        self.path = path
        self.dirty = False      # changement pas encore copié dans la sauvegarde Telegram
        self.data = {
            "lang": {},             # str(uid) -> "fr" | "en"
            "used_trials": {},      # str(uid) -> int
            "authorized_ids": [],   # list[int]
            "pending_claims": {},   # str(uid) -> {"ref_id": str, "declared_10": bool, "ts": int}
            "photo_file_ids": {},   # "buy" | "sell" | "menu" -> file_id
        }
        self.load()
        self._ensure_defaults()

    def _ensure_defaults(self):
        auto = self.data.get("autotrade")
        auto = auto if isinstance(auto, dict) else {}
        merged = default_autotrade()
        merged.update({k: v for k, v in auto.items() if k != "session"})
        sess = default_session()
        if isinstance(auto.get("session"), dict):
            sess.update(auto["session"])
        merged["session"] = sess
        self.data["autotrade"] = merged

    def load(self):
        if not self.path.exists():
            return
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                self.data.update(loaded)
        except Exception as exc:
            log.warning("Erreur lecture %s : %s", self.path, exc)

    def save(self):
        self.dirty = True
        try:
            self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:
            log.warning("Erreur sauvegarde %s : %s", self.path, exc)


store = PersistentState(STATE_FILE)


# ───────────────────────────── Visuels /set_photo_* ─────────────────────────────
BANNERS = {   # slot -> (titre, couleur)
    "menu": ("B2K SIGNAL", (255, 31, 51)),
    "auto": ("AUTO-TRADING", (255, 31, 51)),
    "signal": ("SIGNAL", (255, 31, 51)),
    "buy": ("BUY", (34, 200, 120)),
    "sell": ("SELL", (255, 138, 77)),
}


def build_default_banner(kind: str) -> bytes:
    title, accent = BANNERS.get(kind, BANNERS["menu"])
    w, h = 1000, 400
    glow = Image.new("RGB", (w, h), (5, 5, 6))
    ImageDraw.Draw(glow).ellipse([450, -260, 1150, 240], fill=tuple(c // 3 for c in accent))
    img = glow.filter(ImageFilter.GaussianBlur(110))
    draw = ImageDraw.Draw(img)
    # Bougies : elles montent pour BUY, descendent pour SELL.
    rng = random.Random(kind)
    drift = {"buy": -13, "sell": 13}.get(kind, -5)
    y = {"buy": 290.0, "sell": 120.0}.get(kind, 240.0)
    for i in range(15):
        o = y
        y = min(330, max(70, y + drift + rng.uniform(-34, 34)))
        top, bot, x = min(o, y), max(max(o, y), min(o, y) + 6), 560 + i * 28
        col = accent if (y < o) != (kind == "sell") else (62, 62, 70)
        draw.line([x + 8, top - rng.randint(8, 26), x + 8, bot + rng.randint(8, 26)], fill=col, width=2)
        draw.rectangle([x, top, x + 16, bot], fill=col)
    font = ImageFont.load_default(size=78 if len(title) < 9 else 60)
    draw.text((56, 200), title, font=font, fill=(245, 245, 247), anchor="lm")
    draw.rectangle([58, 262, 178, 268], fill=accent)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


async def get_slot_photo(bot: Bot, slot: str) -> BufferedInputFile:
    for ext in ("jpg", "png"):
        p = ASSETS_DIR / f"{slot}.{ext}"
        if p.exists():
            return BufferedInputFile(p.read_bytes(), filename=p.name)
    fid = store.data["photo_file_ids"].get(slot)
    if fid:
        try:
            buf = io.BytesIO()
            await bot.download(fid, destination=buf)
            return BufferedInputFile(buf.getvalue(), filename=f"{slot}.jpg")
        except Exception:
            pass
    return BufferedInputFile(build_default_banner(slot), filename=f"{slot}.png")


def parse_photo_cmd(text: str) -> str | None:
    c = text.strip().lower()
    if c in ("/set_photo_buy", "/set photo buy", "set photo buy"):
        return "buy"
    if c in ("/set_photo_sell", "/set photo sell", "set photo sell"):
        return "sell"
    if c in ("/set_photo_menu", "/set photo menu", "set photo menu"):
        return "menu"
    return None


# ───────────────────────────── Un seul message par discussion ─────────────────────────────
class ChatCleaner:
    """Le bot garde UN message par discussion : il le modifie au lieu d'en envoyer d'autres.

    Chaque écran est une photo avec légende : la bulle, donc les boutons, prend toute la largeur.
    """

    def __init__(self):
        self.screen: dict[int, tuple[int, str]] = {}   # chat -> (message_id, visuel affiché)
        self.view: dict[int, str] = {}                 # chat -> écran affiché ("auto", ...)
        self.file_ids: dict[str, str] = {}             # visuel -> file_id Telegram (évite de renvoyer l'image)
        self.keep: set[int] = set()                    # messages à ne jamais effacer (sauvegarde)
        self._locks: dict[int, asyncio.Lock] = {}

    async def _photo(self, bot: Bot, slot: str):
        return self.file_ids.get(slot) or await get_slot_photo(bot, slot)

    def _remember(self, chat_id: int, msg, slot: str) -> None:
        self.screen[chat_id] = (msg.message_id, slot)
        if getattr(msg, "photo", None):
            self.file_ids[slot] = msg.photo[-1].file_id

    async def show(
        self, bot: Bot, chat_id: int, text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
        slot: str = "menu", view: str = "", fresh: bool = False,
    ) -> None:
        """Affiche un écran. fresh=True : nouveau message (donc notification), l'ancien est effacé."""
        text = text[:1024]
        async with self._locks.setdefault(chat_id, asyncio.Lock()):
            self.view[chat_id] = view
            cur = self.screen.get(chat_id)
            if cur and not fresh:
                try:
                    if cur[1] == slot:
                        await bot.edit_message_caption(
                            chat_id=chat_id, message_id=cur[0], caption=text, reply_markup=reply_markup)
                    else:
                        msg = await bot.edit_message_media(
                            chat_id=chat_id, message_id=cur[0], reply_markup=reply_markup,
                            media=InputMediaPhoto(media=await self._photo(bot, slot), caption=text))
                        self._remember(chat_id, msg, slot)
                    return
                except Exception as exc:
                    if "not modified" in str(exc):
                        return
                    if "retry after" in str(exc).lower():      # trop de modifications : la prochaine passera
                        return
            self.screen.pop(chat_id, None)
            try:
                msg = await bot.send_photo(
                    chat_id=chat_id, photo=await self._photo(bot, slot), caption=text, reply_markup=reply_markup)
                self._remember(chat_id, msg, slot)
            except Exception as exc:
                log.warning("Erreur envoi chat %s : %s", chat_id, exc)
            if cur:
                try:
                    await bot.delete_message(chat_id=chat_id, message_id=cur[0])
                except Exception:
                    pass

    async def sweep(self, bot: Bot, chat_id: int, last_id: int, count: int = 300) -> None:
        """Efface les anciens messages (Telegram l'autorise pendant 48 h). La sauvegarde est gardée."""
        self.screen.pop(chat_id, None)
        ids = [i for i in range(last_id, max(0, last_id - count), -1) if i not in self.keep]
        for k in range(0, len(ids), 100):
            try:
                await bot.delete_messages(chat_id=chat_id, message_ids=ids[k:k + 100])
            except Exception as exc:
                log.info("Nettoyage partiel : %s", exc)


cleaner = ChatCleaner()


# ───────────────────────────── Sauvegarde chiffrée dans Telegram ─────────────────────────────
class Backup:
    """Render gratuit efface tout au redémarrage. La clé Pocket Option et les réglages sont donc
    gardés dans un message épinglé chez l'admin, chiffrés avec une clé tirée du BOT_TOKEN."""

    HEADER = "🔐 Sauvegarde du bot (chiffrée). Ne l'efface pas.\n"

    def __init__(self):
        self.fernet = Fernet(base64.urlsafe_b64encode(hashlib.sha256(f"b2k:{BOT_TOKEN}".encode()).digest()))
        self.msg_id: int | None = None

    def _text(self, ssid: str) -> str:
        data = {
            "ssid": ssid, "autotrade": store.data["autotrade"],
            "lang": access.get_lang(ADMIN_ID), "photos": store.data["photo_file_ids"],
            "screen": cleaner.screen.get(ADMIN_ID),
        }
        return self.HEADER + self.fernet.encrypt(json.dumps(data, separators=(",", ":")).encode()).decode()

    async def save(self, bot: Bot, ssid: str) -> None:
        if not ssid:
            return
        store.dirty = False
        text = self._text(ssid)
        if len(text) > 4096:
            log.warning("Sauvegarde trop longue (%s caractères), non envoyée", len(text))
            return
        if self.msg_id:
            try:
                await bot.edit_message_text(text, chat_id=ADMIN_ID, message_id=self.msg_id)
                return
            except Exception as exc:
                if "not modified" in str(exc):
                    return
                log.info("Sauvegarde recréée : %s", exc)
        try:
            msg = await bot.send_message(ADMIN_ID, text, disable_notification=True)
            self.msg_id = msg.message_id
            cleaner.keep = {msg.message_id}
            await bot.pin_chat_message(ADMIN_ID, msg.message_id, disable_notification=True)
        except Exception as exc:
            log.warning("Sauvegarde impossible : %s", exc)

    async def load(self, bot: Bot) -> str:
        """Relit la sauvegarde. Retourne la clé Pocket Option, ou une chaîne vide."""
        for _ in range(3):
            try:
                pinned = (await bot.get_chat(ADMIN_ID)).pinned_message
                break
            except Exception as exc:
                log.info("Lecture de la sauvegarde : %s", exc)
                await asyncio.sleep(2)
        else:
            return ""
        text = getattr(pinned, "text", None) or ""
        if not text.startswith(self.HEADER):
            return ""
        self.msg_id = pinned.message_id
        cleaner.keep = {pinned.message_id}
        try:
            data = json.loads(self.fernet.decrypt(text[len(self.HEADER):].strip().encode()))
        except (InvalidToken, ValueError):
            log.warning("Sauvegarde illisible (BOT_TOKEN changé ?)")
            return ""
        store.data["autotrade"] = data["autotrade"]
        store.data["photo_file_ids"].update(data.get("photos") or {})
        store._ensure_defaults()
        access.set_lang(ADMIN_ID, data.get("lang", "fr"))
        if data.get("screen"):
            cleaner.screen[ADMIN_ID] = tuple(data["screen"])
        log.info("Sauvegarde relue")
        return data.get("ssid", "")


# ───────────────────────────── Accès & Vérification 10$ ─────────────────────────────
class AccessManager:
    def __init__(self):
        self.awaiting_photo: dict[int, str] = {}

    def get_lang(self, uid: int) -> str:
        return store.data["lang"].get(str(uid), "fr")

    def set_lang(self, uid: int, lang: str):
        store.data["lang"][str(uid)] = lang
        store.save()

    def is_admin(self, uid: int | None) -> bool:
        return uid is not None and int(uid) == ADMIN_ID

    def status_text(self, uid: int, lang: str) -> str:
        if self.is_admin(uid):
            return "Admin"
        return "Signaux de test gratuits" if lang == "fr" else "Free test signals"


access = AccessManager()


# ───────────────────────────── Analyse Technique 80% + Random 20% ─────────────────────────────
def compute_ema(values: list[float], period: int) -> float | None:
    if len(values) < period:
        return None
    k = 2.0 / (period + 1.0)
    val = sum(values[:period]) / period
    for px in values[period:]:
        val = px * k + val * (1.0 - k)
    return val


def compute_rsi(values: list[float], period: int = 10) -> float | None:
    if len(values) < period + 1:
        return None
    gains = losses = 0.0
    for i in range(1, period + 1):
        d = values[i] - values[i - 1]
        gains += max(d, 0.0)
        losses += max(-d, 0.0)
    ag, al = gains / period, losses / period
    for i in range(period + 1, len(values)):
        d = values[i] - values[i - 1]
        ag = (ag * (period - 1) + max(d, 0.0)) / period
        al = (al * (period - 1) + max(-d, 0.0)) / period
    if al == 0.0:
        return 100.0
    return 100.0 - (100.0 / (1.0 + ag / al))


def clamp(x: float, lo: float = -1.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


class SeriesTracker:
    def __init__(self, tf_sec: int, seed_val: float, step_scale: float, maxlen: int = 120):
        self.tf_sec = tf_sec
        self.step_scale = step_scale
        self.closes: deque[float] = deque(maxlen=maxlen)
        self._bucket: int | None = None
        self._cur: float = seed_val
        self._trend: float = 0.0
        for _ in range(18):
            self._step()
            self.closes.append(self._cur)

    def _step(self):
        self._trend = 0.88 * self._trend + random.gauss(0.0, self.step_scale * 0.25)
        self._cur = max(0.01, self._cur + self._trend + random.gauss(0.0, self.step_scale))

    def tick(self, ts: float):
        self._step()
        bucket = int(ts) // self.tf_sec
        if self._bucket is None:
            self._bucket = bucket
        elif bucket != self._bucket:
            self.closes.append(self._cur)
            self._bucket = bucket

    def series(self) -> list[float]:
        return list(self.closes) + [self._cur]


@dataclass
class SignalCard:
    pair: str
    tf: str
    action: str
    prob_pct: float
    trend_label: str
    uncertainty: str
    engine: str = ""      # moteur à l'origine du trade, pour les statistiques


class MarketAnalyzer:
    SEEDS = {
        "GBP/USD OTC": (1.3380, 0.00022),
        "AED/CNY OTC": (1.9740, 0.00025),
        "AUD/CAD OTC": (0.9120, 0.00020),
        "NZD/CHF OTC": (0.5210, 0.00018),
        "EUR/USD OTC": (1.0840, 0.00020),
        "GBP/JPY OTC": (196.40, 0.035),
        "EUR/GBP OTC": (0.8540, 0.00016),
        "Bitcoin": (94500.0, 45.0),
        "Ethereum": (3180.0, 4.5),
        "100 GBP": (8240.0, 2.2),
        "CAC40": (7420.0, 1.8),
    }

    def __init__(self):
        self.trackers: dict[str, dict[str, SeriesTracker]] = {}
        for pair in ALL_PAIRS:
            base, scale = self.SEEDS[pair]
            tf_mult = {"S5": 0.65, "S15": 1.0, "S30": 1.35, "M1": 1.75, "M5": 2.6}
            self.trackers[pair] = {
                tf: SeriesTracker(sec, base, scale * tf_mult[tf])
                for tf, sec in TIMEFRAMES.items()
            }

    async def run(self):
        next_t = time.monotonic()
        while True:
            try:
                now = time.time()
                for pair_map in self.trackers.values():
                    for tr in pair_map.values():
                        tr.tick(now)
            except Exception as exc:
                log.warning("Erreur tick analyseur : %s", exc)
            next_t += 1.0
            await asyncio.sleep(max(0.05, next_t - time.monotonic()))

    def analyze(self, pair: str, tf: str, lang: str) -> SignalCard:
        closes = self.trackers[pair][tf].series()
        diffs = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
        vol = math.sqrt(sum(d * d for d in diffs[-12:]) / max(1, len(diffs[-12:]))) or 1e-9

        ema_f = compute_ema(closes, 5)
        ema_s = compute_ema(closes, 13)
        r_val = compute_rsi(closes, 10)

        tech_signals: list[float] = []
        if ema_f is not None and ema_s is not None:
            tech_signals.append(clamp(math.tanh((ema_f - ema_s) / vol)))
        if r_val is not None:
            tech_signals.append(clamp((50.0 - r_val) / 22.0))
        if diffs:
            tech_signals.append(clamp(math.tanh(sum(diffs[-3:]) / vol)))

        tech_score = sum(tech_signals) / len(tech_signals) if tech_signals else 0.0
        trend_dir = 1.0 if tech_score >= 0.0 else -1.0
        rand_score = clamp(trend_dir * abs(random.gauss(0.35, 0.45)) + random.uniform(-0.35, 0.35))

        combined = 0.80 * tech_score + 0.20 * rand_score
        action = "BUY" if combined >= 0.0 else "SELL"
        prob = round(55.0 + min(1.0, abs(combined)) * 23.0, 1)

        if lang == "en":
            trend_txt = "Bullish trend" if tech_score > 0.12 else ("Bearish trend" if tech_score < -0.12 else "Range / sideways")
            unc = "Risk notice: every signal carries risk and is not 100% guaranteed."
        else:
            trend_txt = "Tendance haussiere" if tech_score > 0.12 else ("Tendance baissiere" if tech_score < -0.12 else "Zone de range")
            unc = "Rappel : tout signal comporte des risques et n'est pas garanti a 100%."

        return SignalCard(pair, tf, action, prob, trend_txt, unc)


analyzer = MarketAnalyzer()


# ───────────────────────────── Auto-Trading Pocket Option ─────────────────────────────
def tr(lang: str, fr: str, en: str) -> str:
    return en if lang == "en" else fr


def money(x: float, signed: bool = False) -> str:
    txt = f"{abs(x):.2f}"
    if txt.endswith(".00"):
        txt = txt[:-3]
    elif txt.endswith("0"):
        txt = txt[:-1]
    if signed:
        sign = "+" if x > 0 else ("-" if x < 0 else "")
    else:
        sign = "-" if x < 0 else ""
    return f"{sign}{txt}$"


MARKET = {   # état du marché -> texte français, anglais
    "hausse": ("📈 tendance haussière", "📈 uptrend"),
    "baisse": ("📉 tendance baissière", "📉 downtrend"),
    "range": ("↔️ marché stable", "↔️ sideways market"),
    "agite": ("⚡ trop agité", "⚡ too volatile"),
    "plat": ("😴 trop calme", "😴 too quiet"),
    "flou": ("🌫 pas clair", "🌫 unclear"),
}
VERDICT = {
    "court": ("⚪ Trop peu de trades pour juger.", "⚪ Too few trades to judge."),
    "gagnant": ("🟢 Gagnant sur cette période. À confirmer en démo.", "🟢 Winning over this period. Confirm it on demo."),
    "perdant": ("🔴 Perdant : ne l'utilise pas avec de l'argent réel.", "🔴 Losing: do not use it with real money."),
    "incertain": ("🟡 Rien de prouvé : ça peut être de la chance.", "🟡 Nothing proven: it may be luck."),
}


class AutoTrader:
    """Exécute sur Pocket Option les signaux BUY/SELL générés par l'admin (un seul trade à la fois)."""

    def __init__(self, po: PocketOptionWS):
        self.po = po
        self.in_flight = False
        self._tasks: set[asyncio.Task] = set()
        self.bot: Bot | None = None                  # renseigné par run_bot()
        self.history: deque = deque(maxlen=30)       # derniers trades (mémoire)
        self.last_latency_ms: int | None = None
        self._loop_failures = 0
        self._loop_opened: int | None = None         # trades ouverts avant la dernière tentative
        self.balance: float | None = None            # solde annoncé par Pocket Option
        self.current: str = ""                       # trade en cours, en une ligne
        self.last_line: str = ""                     # dernier résultat ou dernière alerte
        self._warned_key = False
        self.market = ""                             # dernier état du marché vu par l'analyse
        self.testing = False
        self.visitors = 0                            # demandes de prix du mini-app en cours
        self._bar = 0                                # dernière bougie analysée
        self._cache: dict = {}                       # (paire, durée) -> (heure, lecture)
        po.add_listener(self._on_po_event)

    def _on_po_event(self, event: str, payload) -> None:
        if event not in ("successupdateBalance", "updateBalance") or not isinstance(payload, dict):
            return
        if payload.get("isDemo") is not None and int(payload["isDemo"]) != int(self.po.is_demo):
            return
        for key in ("balance", "demoBalance" if self.po.is_demo else "liveBalance"):
            try:
                self.balance = float(payload[key])
                return
            except (KeyError, TypeError, ValueError):
                continue

    # ---------- état ----------
    @property
    def cfg(self) -> dict:
        return store.data["autotrade"]

    @property
    def sess(self) -> dict:
        return store.data["autotrade"]["session"]

    def max_trades(self) -> int:
        return int(self.cfg["max_trades"])

    def session_finished(self) -> bool:
        return int(self.sess["opened"]) >= self.max_trades()

    def loss_limit_hit(self) -> bool:
        return float(self.cfg["run_pnl"]) <= -float(self.cfg["loss_limit"])

    def next_choice(self, key: str) -> None:
        """Passe à la paire OTC ou à la durée suivante (boutons du menu)."""
        options = [*OTC_PAIRS, "ALL"] if key == "pair" else list(TIMEFRAMES)
        cur = self.cfg[key]
        self.cfg[key] = options[(options.index(cur) + 1) % len(options)] if cur in options else options[0]
        store.save()

    def current_stake(self) -> float:
        c = self.cfg
        stake = float(c["base_stake"])
        if c["martingale"]:
            stake *= float(c["mult"]) ** int(self.sess["loss_streak"])
        return round(max(1.0, min(stake, AUTO_MAX_STAKE)), 2)

    def new_session(self) -> None:
        self.cfg["session"] = default_session()
        store.save()

    def set_engine(self, name: str) -> None:
        self.cfg["engine"] = "real" if name == "real" else "random"
        self.market, self._bar = "", 0
        store.save()

    async def look(self, pair: str, tf: str) -> dict:
        """Lit les vraies bougies et les analyse. Gardé 2 s en mémoire pour ne pas surcharger Pocket Option."""
        hit = self._cache.get((pair, tf))
        if hit and time.monotonic() - hit[0] < 2:
            return hit[1]
        data = signals.read(await self.po.candles(PO_ASSETS[pair], TIMEFRAMES[tf], 140))
        if data is None:
            raise POError("Pas assez de bougies pour analyser")
        self._cache[(pair, tf)] = (time.monotonic(), data)
        return data

    async def past_test(self) -> dict:
        """Rejoue l'analyse sur les vraies bougies passées, toutes paires choisies confondues."""
        tf = self.cfg["tf"]
        pairs = OTC_PAIRS if self.cfg["pair"] == "ALL" else [self.cfg["pair"]]
        want = 1500 if len(pairs) > 1 else 4000
        total = {"wins": 0, "losses": 0, "ties": 0, "bars": 0}
        rows, missing = [], []
        self.testing = True
        try:
            for pair in pairs:
                try:
                    bars = await self.po.candles(PO_ASSETS[pair], TIMEFRAMES[tf], want, max_pages=want // 100)
                except POError:
                    missing.append(pair)
                    continue
                if len(bars) <= signals.WARMUP + 1:
                    missing.append(pair)
                    continue
                r = await asyncio.to_thread(signals.backtest, bars, PAYOUT)
                rows.append({"pair": pair, "wins": r["wins"], "losses": r["losses"]})
                for k in total:
                    total[k] += r[k]
        finally:
            self.testing = False
        if not rows:
            raise POError("Aucun historique reçu")
        n = total["wins"] + total["losses"]
        return {
            **total, "tf": tf, "rows": rows, "missing": missing, "trades": n,
            "rate": total["wins"] / n if n else 0.0, "need": 1 / (1 + PAYOUT),
            "net": round(total["wins"] * PAYOUT - total["losses"], 2),
            "verdict": signals.verdict(total["wins"], total["losses"], PAYOUT),
        }

    def test_text(self, r: dict, lang: str) -> str:
        en = lang == "en"
        lines = [
            tr(lang, f"🧪 Test sur le passé, {r['tf']}", f"🧪 Past test, {r['tf']}"), "",
            tr(lang, f"{r['bars']} vraies bougies, {r['trades']} trades", f"{r['bars']} real candles, {r['trades']} trades"),
            tr(lang, f"Gagnés : {r['rate'] * 100:.1f} % (il faut plus de {r['need'] * 100:.1f} %)",
               f"Won: {r['rate'] * 100:.1f}% (more than {r['need'] * 100:.1f}% needed)"),
            tr(lang, f"Résultat à 1$ par trade : {money(r['net'], True)}", f"Result at $1 per trade: {money(r['net'], True)}"),
            "", VERDICT[r["verdict"]][en],
        ]
        if len(r["rows"]) > 1:
            lines.append("")
            lines += [f"{x['pair']} : {x['wins']} ✅ {x['losses']} ❌" for x in r["rows"]]
        if r["missing"]:
            lines.append(tr(lang, "Sans prix : ", "No price: ") + ", ".join(r["missing"]))
        return "\n".join(lines)

    def stats_line(self, name: str, lang: str) -> str:
        w, l, pnl = self.cfg["stats"][name]
        label = tr(lang, "🎲 Hasard", "🎲 Random") if name == "random" else tr(lang, "🧠 Analyse", "🧠 Analysis")
        rate = f"{w / (w + l) * 100:.0f} %" if w + l else "--"
        return f"{label} : {w} ✅ {l} ❌, {rate}, {money(pnl, True)}"

    def reset_stats(self) -> None:
        self.cfg["stats"] = default_autotrade()["stats"]
        self.cfg.update(total_pnl=0.0, total_trades=0, sessions=0, run_pnl=0.0)
        self.history.clear()
        self.last_line = ""
        self.new_session()

    def set_enabled(self, on: bool, lang: str) -> str | None:
        """Active / désactive. Retourne un message d'erreur si c'est refusé."""
        if on:
            if self.po.status == "no_ssid":
                return tr(lang, "Compte pas encore connecté : colle d'abord la clé copiée depuis Safari.", "Account not connected yet: paste the key copied from Safari first.")
            if not self.po.is_demo and not ALLOW_REAL_ACCOUNT:
                return tr(
                    lang,
                    "Compte RÉEL détecté : auto-trading bloqué (ALLOW_REAL_ACCOUNT=1 pour l'autoriser).",
                    "REAL account detected: auto-trading blocked (set ALLOW_REAL_ACCOUNT=1 to allow it).",
                )
            if self.session_finished() or self.loss_limit_hit():
                self.new_session()
            self._loop_failures, self._loop_opened = 0, None
            self.cfg["run_pnl"] = 0.0
            self.last_line = ""
        self.cfg["enabled"] = on
        store.save()
        return None

    def set_max_trades(self, n: int) -> None:
        self.cfg["max_trades"] = max(1, min(int(n), 100))
        store.save()

    def set_base_stake(self, x: float) -> None:
        self.cfg["base_stake"] = round(max(1.0, min(float(x), AUTO_MAX_STAKE)), 2)
        store.save()

    def set_mult(self, x: float) -> None:
        self.cfg["mult"] = round(max(1.1, min(float(x), 5.0)), 2)
        store.save()

    def set_loss_limit(self, x: float) -> None:
        self.cfg["loss_limit"] = round(max(1.0, min(float(x), 10000.0)), 2)
        store.save()

    def set_martingale(self, on: bool) -> None:
        self.cfg["martingale"] = bool(on)
        self.sess["loss_streak"] = 0
        store.save()

    # ---------- affichage ----------
    def marks_text(self) -> str:
        s, n = self.sess, self.max_trades()
        done = "".join({"W": "✅", "L": "❌", "T": "➖"}.get(m, "❔") for m in s.get("marks", ""))
        if n > 15:
            return f"{s['opened']}/{n} ({s['wins']} ✅ {s['losses']} ❌)"
        return done + "▫️" * max(0, n - len(s.get("marks", "")))

    def connection_line(self, lang: str) -> str:
        kind = tr(lang, "démo", "demo") if self.po.is_demo else tr(lang, "RÉEL", "REAL")
        return {
            "ready": tr(lang, f"✅ Votre compte est connecté avec succès ({kind})", f"✅ Your account is connected ({kind})"),
            "auth_refused": tr(lang, "❌ Clé expirée : recopie-la depuis Safari et colle-la ici", "❌ Key expired: copy it again from Safari and paste it here"),
            "no_ssid": tr(lang, "🔑 Compte non connecté : colle ici la clé copiée depuis Safari", "🔑 Not connected: paste here the key copied from Safari"),
        }.get(self.po.status, tr(lang, "⏳ Connexion à Pocket Option...", "⏳ Connecting to Pocket Option..."))

    def menu_text(self, lang: str) -> str:
        c, s = self.cfg, self.sess
        if self.current:
            state = f"🚀 {self.current}"
        elif c["enabled"]:
            state = tr(lang, "🟢 Auto-trading actif", "🟢 Auto-trading running")
            if c["engine"] == "real":
                state += "\n" + tr(lang, "J'attends un bon signal", "Waiting for a good signal")
                if self.market:
                    state += f" ({MARKET[self.market][lang == 'en']})"
        else:
            state = tr(lang, "⏹ Auto-trading arrêté", "⏹ Auto-trading stopped")
        lines = [
            self.connection_line(lang), "",
            f"💰 {tr(lang, 'Solde actuel', 'Balance')} : {money(self.balance) if self.balance is not None else '...'}",
            f"📈 {tr(lang, 'Profit de la session', 'Session profit')} : {money(s['pnl'], True)}",
            f"🏆 {tr(lang, 'Profit total', 'Total profit')} : {money(c['total_pnl'], True)} ({c['total_trades']} trades)",
            "", f"{self.marks_text()}", state,
        ]
        if self.last_line:
            lines.append(self.last_line)
        lines += [
            "",
            f"{tr(lang, 'Prochaine mise', 'Next stake')} : {money(self.current_stake())}. "
            + tr(lang, f"Arrêt à -{money(c['loss_limit'])} de perte.", f"Stops at -{money(c['loss_limit'])}."),
            "", self.stats_line("random", lang), self.stats_line("real", lang),
        ]
        return "\n".join(lines)

    def kb(self, lang: str) -> InlineKeyboardMarkup:
        c = self.cfg
        b = lambda text, data: InlineKeyboardButton(text=text, callback_data=data)
        step = lambda label, key, d: [b("➖", f"at:{key}:-{d}"), b(label, "at:noop"), b("➕", f"at:{key}:+{d}")]
        rows = [
            [b(tr(lang, "⏹ Arrêter", "⏹ Stop") if c["enabled"] else tr(lang, "▶️ Lancer l'auto-trading", "▶️ Start auto-trading"), "at:toggle")],
            [b(tr(lang, "Moteur : ", "Engine: ") + (tr(lang, "🧠 Analyse", "🧠 Analysis") if c["engine"] == "real" else tr(lang, "🎲 Hasard", "🎲 Random")), "at:engine"),
             b(tr(lang, "🧪 Tester l'analyse", "🧪 Test analysis"), "at:test")],
            [b(f"💱 {c['pair'] if c['pair'] != 'ALL' else tr(lang, 'Toutes', 'All pairs')}", "at:pair"), b(f"⏱ {c['tf']}", "at:tf")],
            step(f"{tr(lang, 'Mise', 'Stake')} {money(c['base_stake'])}", "stake", 1),
            step(f"{c['max_trades']} trades", "max", 1),
            step(f"{tr(lang, 'Perte max', 'Max loss')} {money(c['loss_limit'])}", "loss", 5),
            [b(f"♾ {tr(lang, 'Continu', 'Non-stop')} : {'ON' if c['continuous'] else 'OFF'}", "at:cont"),
             b(f"♟ Martingale : {'ON' if c['martingale'] else 'OFF'}", "at:mg")],
        ]
        if c["martingale"]:
            rows.append(step(f"x{c['mult']:g}", "mult", 0.5))
        rows.append([b(tr(lang, "🔄 Actualiser", "🔄 Refresh"), "at:menu"), b(tr(lang, "🧹 Remettre à zéro", "🧹 Reset"), "at:reset")])
        rows.append([b(tr(lang, "⬅️ Menu", "⬅️ Menu"), "go:home")])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    async def draw(self, chat_id: int, lang: str, fresh: bool = False) -> None:
        """Met à jour l'écran Auto. Sans fresh, on ne dérange pas quelqu'un qui regarde un autre écran."""
        if self.bot is None or (not fresh and cleaner.view.get(chat_id) != "auto"):
            return
        await cleaner.show(self.bot, chat_id, self.menu_text(lang), self.kb(lang), slot="auto", view="auto", fresh=fresh)

    # ---------- API du mini-app ----------
    def snapshot(self) -> dict:
        c, s = self.cfg, self.sess
        n = int(s.get("lat_n", 0))
        return {
            "ok": True,
            "enabled": bool(c["enabled"]),
            "max_trades": int(c["max_trades"]),
            "base_stake": float(c["base_stake"]),
            "martingale": bool(c["martingale"]),
            "mult": float(c["mult"]),
            "pair": c["pair"], "tf": c["tf"], "engine": c["engine"], "stats": c["stats"], "market": self.market,
            "continuous": bool(c["continuous"]), "loss_limit": float(c["loss_limit"]),
            "balance": self.balance, "total_pnl": round(float(c["total_pnl"]), 2),
            "total_trades": int(c["total_trades"]), "current": self.current,
            "next_stake": self.current_stake(),
            "max_stake_cap": AUTO_MAX_STAKE,
            "in_flight": self.in_flight,
            "session": {
                "opened": int(s["opened"]), "wins": int(s["wins"]), "losses": int(s["losses"]),
                "ties": int(s["ties"]), "unknown": int(s.get("unknown", 0)),
                "pnl": round(float(s["pnl"]), 2), "loss_streak": int(s["loss_streak"]),
                "marks": s.get("marks", ""),
                "lat_avg_ms": round(float(s.get("lat_sum", 0.0)) / n) if n else None,
            },
            "last_latency_ms": self.last_latency_ms,
            "po": {"status": self.po.status, "is_demo": int(self.po.is_demo)},
            "history": list(self.history)[:15],
            "server_time": int(time.time()),
        }

    def apply_config(self, data: dict) -> str | None:
        """Applique max_trades / base_stake / mult / martingale. Retourne une erreur ou None."""
        try:
            if "max_trades" in data:
                self.set_max_trades(int(data["max_trades"]))
            if "base_stake" in data:
                self.set_base_stake(float(data["base_stake"]))
            if "mult" in data:
                self.set_mult(float(data["mult"]))
            if "loss_limit" in data:
                self.set_loss_limit(float(data["loss_limit"]))
            if "pair" in data:
                if data["pair"] not in (*OTC_PAIRS, "ALL"):
                    return "Paire inconnue"
                self.cfg["pair"] = data["pair"]
            if "tf" in data:
                if data["tf"] not in TIMEFRAMES:
                    return "Durée inconnue"
                self.cfg["tf"] = data["tf"]
            if "engine" in data:
                self.set_engine(data["engine"])
            if "continuous" in data:
                self.cfg["continuous"] = data["continuous"] is True
            store.save()
            if "martingale" in data:
                if not isinstance(data["martingale"], bool):
                    return "martingale doit être true ou false"
                self.set_martingale(data["martingale"])
        except (TypeError, ValueError):
            return "Valeur invalide"
        return None

    async def submit_signal(self, chat_id: int, lang: str, pair: str, tf: str, direction: str) -> tuple[bool, str]:
        """Signal venu du mini-app : exécuté comme un signal du bot (mêmes règles et mêmes notifications)."""
        if pair not in PO_ASSETS or tf not in TIMEFRAMES or direction not in ("BUY", "SELL"):
            return False, "bad_request"
        if self.bot is None:
            return False, "bot_not_ready"
        if self.in_flight:
            return False, "in_flight"
        if self.session_finished():
            self.new_session()
        if not self.po.authenticated:
            return False, "po_" + self.po.status
        self.in_flight = True   # créneau réservé tout de suite : un 2e envoi sera refusé (in_flight)
        self.spawn(self.bot, chat_id, lang, SignalCard(pair, tf, direction, 0.0, "", ""), reserved=True)
        return True, "ok"

    # ---------- boucle automatique ----------
    async def loop_step(self) -> None:
        """Lance un signal et son trade si rien n'est en cours. Un seul trade à la fois."""
        c = self.cfg
        chat_id = c.get("chat_id")
        if not c["enabled"] or self.in_flight or self.bot is None or not chat_id:
            return
        lang = access.get_lang(chat_id)
        if self.session_finished():
            await self._finish_session(self.bot, chat_id, lang)
            return
        if self.loss_limit_hit():
            await self._finish_session(self.bot, chat_id, lang, loss=True)
            return
        if not self.po.authenticated:
            if self.po.status == "auth_refused" and not self._warned_key:
                self._warned_key = True          # prévenir une seule fois ; reprise automatique avec une nouvelle clé
                await self.draw(chat_id, lang, fresh=True)
            return
        self._warned_key = False
        if self.testing:
            return
        if self._loop_opened is not None:      # l'essai précédent a-t-il ouvert un trade ?
            self._loop_failures = self._loop_failures + 1 if int(self.sess["opened"]) == self._loop_opened else 0
            self._loop_opened = None
        if self._loop_failures >= 3:
            c["enabled"] = False
            self._loop_failures = 0
            store.save()
            await self._notify(
                self.bot, chat_id,
                tr(lang, "🛑 3 ordres refusés de suite : auto-trading arrêté. Change de paire ou de durée.",
                   "🛑 3 orders refused in a row: auto-trading stopped. Change the pair or duration."),
            )
            return
        self.in_flight = True
        card = None
        try:
            if c["engine"] == "real":
                card = await self._real_card(chat_id, lang)
            else:
                pair = random.choice(OTC_PAIRS) if c["pair"] == "ALL" else c["pair"]
                card = analyzer.analyze(pair, c["tf"], lang)
                card.engine = "random"
        finally:
            if card is None:
                self.in_flight = False
        if card:
            self._loop_opened = int(self.sess["opened"])
            self.spawn(self.bot, chat_id, lang, card, reserved=True)

    async def _real_card(self, chat_id: int, lang: str) -> SignalCard | None:
        """Analyse chaque bougie une seule fois, juste après sa fermeture."""
        tf, step = self.cfg["tf"], TIMEFRAMES[self.cfg["tf"]]
        now = time.time()
        bar = int(now // step) * step - step           # dernière bougie fermée
        late = max(2.0, step * 0.12)                   # au-delà, le signal est périmé
        if bar == self._bar or now - (bar + step) > late:
            return None
        self._bar = bar
        pairs = random.sample(OTC_PAIRS, len(OTC_PAIRS)) if self.cfg["pair"] == "ALL" else [self.cfg["pair"]]
        seen, problem = "", ""
        for pair in pairs:
            if time.time() - (bar + step) > late:
                break
            try:
                data = await self.look(pair, tf)
            except POError as exc:
                problem = str(exc)
                continue
            seen = data["state"]
            if data["side"] and data["t"] == bar and time.time() - (bar + step) <= late:
                self.market = seen
                return SignalCard(pair, tf, "BUY" if data["side"] == 1 else "SELL", 0.0, seen, "", "real")
        line = f"⚠️ {problem}" if problem and not seen else self.last_line
        if (seen and seen != self.market) or line != self.last_line:
            self.market, self.last_line = seen or self.market, line
            await self.draw(chat_id, lang)
        return None

    async def run_loop(self) -> None:
        while True:
            nap = 5.0
            if self.cfg["enabled"] and self.cfg["engine"] == "real":
                step = TIMEFRAMES[self.cfg["tf"]]
                nap = min(5.0, step - time.time() % step + 0.4)     # se réveille à la fermeture de la bougie
            await asyncio.sleep(nap)
            try:
                await self.loop_step()
            except Exception:
                log.exception("Erreur dans la boucle automatique")

    # ---------- exécution ----------
    def spawn(self, bot: Bot, chat_id: int, lang: str, card: SignalCard, reserved: bool = False) -> None:
        t_signal = time.perf_counter()
        task = asyncio.create_task(self._handle_signal(bot, chat_id, lang, card, t_signal, reserved))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _notify(self, bot: Bot, chat_id: int, text: str) -> None:
        """Alerte importante : l'écran Auto est renvoyé en nouveau message, avec le texte dedans."""
        self.last_line = text
        await self.draw(chat_id, access.get_lang(chat_id), fresh=True)

    async def _handle_signal(
        self, bot: Bot, chat_id: int, lang: str, card: SignalCard, t_signal: float, reserved: bool = False
    ) -> None:
        # reserved=True : le créneau (in_flight) a déjà été pris par submit_signal (mini-app).
        running = False
        try:
            if not self.cfg["enabled"] and not reserved:
                return
            if self.in_flight and not reserved:
                await self._notify(
                    bot, chat_id,
                    tr(lang, "⏭️ Auto-trade : un trade est déjà en cours, ce signal est ignoré.",
                       "⏭️ Auto-trade: a trade is already running, this signal is skipped."),
                )
                return
            if self.session_finished():
                await self._finish_session(bot, chat_id, lang)
                return
            asset = PO_ASSETS.get(card.pair)
            if not asset:
                await self._notify(bot, chat_id, f"⚠️ Auto-trade : {card.pair} " + tr(lang, "n'a pas de code Pocket Option.", "has no Pocket Option code."))
                return

            self.in_flight = True   # réservation immédiate (aucun await entre le test et ici)
            running = True
            await self._trade(bot, chat_id, lang, card, asset, t_signal)
        except Exception:
            log.exception("Erreur inattendue pendant l'auto-trade")
            await self._notify(bot, chat_id, tr(lang, "⚠️ Auto-trade : erreur interne, voir les logs Render.", "⚠️ Auto-trade: internal error, see Render logs."))
        finally:
            if running or reserved:
                self.in_flight = False
                self.current = ""

    async def _trade(self, bot: Bot, chat_id: int, lang: str, card: SignalCard, asset: str, t_signal: float) -> None:
        c = self.cfg
        if not self.po.is_demo and not ALLOW_REAL_ACCOUNT:
            c["enabled"] = False
            store.save()
            await self._notify(
                bot, chat_id,
                tr(lang, "🛑 Compte RÉEL détecté : auto-trading désactivé (ALLOW_REAL_ACCOUNT=1 pour l'autoriser).",
                   "🛑 REAL account detected: auto-trading turned off (set ALLOW_REAL_ACCOUNT=1 to allow it)."),
            )
            return
        try:
            await self.po.wait_ready(5)
        except POError as exc:
            self.last_line = f"⚠️ {exc}"
            await self.draw(chat_id, lang)
            return

        stake = self.current_stake()
        action = "call" if card.action == "BUY" else "put"
        duration = TIMEFRAMES[card.tf]
        try:
            order = await self.po.open_order(asset, stake, action, duration)
        except POError as exc:
            self.last_line = f"⚠️ {tr(lang, 'Ordre non ouvert', 'Order not opened')} : {exc}"
            await self.draw(chat_id, lang)
            return

        s = self.sess
        s["opened"] += 1
        n = int(s["opened"])
        total_ms = (time.perf_counter() - t_signal) * 1000
        s["lat_sum"] = float(s.get("lat_sum", 0.0)) + order.latency_ms
        s["lat_n"] = int(s.get("lat_n", 0)) + 1
        self.last_latency_ms = round(order.latency_ms)
        log.info("Auto-trade %s %s %s : latence PO %.0f ms, signal->ordre %.0f ms", card.pair, card.action, card.tf, order.latency_ms, total_ms)
        store.save()
        self.current = f"{card.action} {card.pair} {money(stake)}, {card.tf}"
        await self.draw(chat_id, lang)

        try:
            res = await self.po.wait_result(order.id, duration + RESULT_GRACE_S)
        except POError:
            res = None

        if res is None or res.outcome == "unknown":
            s["unknown"] += 1
            head = tr(lang, "⚠️ RÉSULTAT INTROUVABLE : vérifie ce trade sur Pocket Option",
                      "⚠️ RESULT NOT FOUND: check this trade on Pocket Option")
        elif res.outcome == "win":
            s["wins"] += 1
            s["loss_streak"] = 0
            s["pnl"] = round(float(s["pnl"]) + res.net, 2)
            head = f"✅ {tr(lang, 'GAIN', 'WIN')} {money(res.net, True)}"
        elif res.outcome == "loss":
            s["losses"] += 1
            s["loss_streak"] = int(s["loss_streak"]) + 1 if c["martingale"] else 0
            s["pnl"] = round(float(s["pnl"]) + res.net, 2)
            head = f"❌ {tr(lang, 'PERTE', 'LOSS')} {money(res.net, True)}"
        else:
            s["ties"] += 1
            head = f"➖ {tr(lang, 'ÉGALITÉ (mise remboursée)', 'TIE (stake refunded)')}"
        mark = {"win": "W", "loss": "L", "tie": "T"}.get(res.outcome if res else "", "?")
        s["marks"] = s.get("marks", "") + mark
        net = res.net if res and mark != "?" else 0.0
        c["run_pnl"] = round(float(c["run_pnl"]) + net, 2)
        c["total_pnl"] = round(float(c["total_pnl"]) + net, 2)
        c["total_trades"] = int(c["total_trades"]) + 1
        if card.engine and mark in "WL":
            row = c["stats"][card.engine]
            row[mark == "L"] += 1
            row[2] = round(row[2] + net, 2)
        store.save()
        self.history.appendleft({
            "ts": int(time.time()), "n": n, "pair": card.pair, "tf": card.tf, "dir": card.action,
            "stake": stake, "outcome": res.outcome if res else "unknown",
            "net": round(res.net, 2) if res else 0.0,
            "latency_ms": round(order.latency_ms), "total_ms": round(total_ms),
        })

        self.current = ""
        self.last_line = head
        if self.session_finished():
            await self._finish_session(bot, chat_id, lang)
        else:
            await self.draw(chat_id, lang)

    async def _finish_session(self, bot: Bot, chat_id: int, lang: str, loss: bool = False) -> None:
        c, s = self.cfg, self.sess
        c["sessions"] = int(c["sessions"]) + 1
        result = money(s["pnl"], True)
        if c["enabled"] and c["continuous"] and self.po.is_demo and not loss and not self.loss_limit_hit():
            self.last_line = tr(lang, f"🏁 Session {c['sessions']} terminée : {result}. La suivante a démarré.",
                                f"🏁 Session {c['sessions']} finished: {result}. Next one started.")
            self.new_session()
            self._loop_opened = None
            await self.draw(chat_id, lang)
            return
        c["enabled"] = False
        store.save()
        if loss or self.loss_limit_hit():
            text = tr(lang, f"🛑 Perte maximale atteinte ({money(c['run_pnl'], True)}). Auto-trading arrêté.",
                      f"🛑 Max loss reached ({money(c['run_pnl'], True)}). Auto-trading stopped.")
        else:
            text = tr(lang, f"🏁 Session terminée : {result} après {s['opened']} trades.",
                      f"🏁 Session finished: {result} after {s['opened']} trades.")
        await self._notify(bot, chat_id, text)


# ───────────────────────────── Serveur Web ─────────────────────────────
async def index(request: web.Request):
    html_file = Path(__file__).parent / "webapp" / "index.html"
    if html_file.exists():
        return web.FileResponse(html_file, headers={"Cache-Control": "no-cache"})
    return web.Response(text="B2K Bot Active", content_type="text/plain")


async def health(request: web.Request):
    return web.Response(text="OK", status=200)


# ───────────────────────────── API du mini-app (admin uniquement) ─────────────────────────────
def verify_init_data(init_data: str, bot_token: str, max_age_s: int = 86400) -> dict | None:
    """Valide la signature Telegram (initData du mini-app). Retourne l'utilisateur ou None."""
    if not init_data or not bot_token:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except ValueError:
        return None
    their_hash = pairs.pop("hash", "")
    if not their_hash:
        return None
    check = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    ours = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(ours, their_hash):
        return None
    try:
        if time.time() - int(pairs.get("auth_date", "0")) > max_age_s:
            return None
        user = json.loads(pairs.get("user", "{}"))
    except ValueError:
        return None
    return user if isinstance(user, dict) and user.get("id") else None


async def api_market(request: web.Request):
    """Vraies bougies et analyse, pour tous ceux qui ouvrent le mini-app depuis Telegram."""
    if verify_init_data(request.headers.get("X-Telegram-Init-Data", ""), BOT_TOKEN) is None:
        return web.json_response({"ok": False, "reason": "auth"}, status=401)
    pair, tf = request.query.get("pair", ""), request.query.get("tf", "")
    if pair not in OTC_PAIRS or tf not in TIMEFRAMES:
        return web.json_response({"ok": False, "reason": "bad_request"}, status=400)
    at: AutoTrader = request.app["autotrader"]
    if at.visitors >= 3 or at.testing:        # la connexion sert d'abord à l'auto-trading
        return web.json_response({"ok": False, "reason": "busy"}, status=503)
    at.visitors += 1
    try:
        data = await at.look(pair, tf)
    except POError as exc:
        return web.json_response({"ok": False, "reason": str(exc)}, status=503)
    finally:
        at.visitors -= 1
    return web.json_response({"ok": True, **data, "label": MARKET[data["state"]][0]})


async def api_auto_test(request: web.Request):
    user, err = _auth(request)
    if err:
        return err
    at: AutoTrader = request.app["autotrader"]
    if at.testing:
        return web.json_response({"ok": False, "error": "Un test est déjà en cours."}, status=409)
    try:
        r = await at.past_test()
    except POError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=503)
    return web.json_response({"ok": True, **r, "text": VERDICT[r["verdict"]][0]})


def _auth(request: web.Request):
    """(user, None) si c'est l'admin, sinon (None, réponse d'erreur)."""
    user = verify_init_data(request.headers.get("X-Telegram-Init-Data", ""), BOT_TOKEN)
    if user is None:
        return None, web.json_response({"ok": False, "error": "Ouvre le mini-app depuis Telegram."}, status=401)
    if not access.is_admin(user["id"]):
        return None, web.json_response({"ok": False, "error": "Réservé à l'admin."}, status=403)
    return user, None


async def _json_body(request: web.Request) -> dict | None:
    try:
        data = await request.json()
    except Exception:
        return None
    return data if isinstance(data, dict) else None


async def api_auto_state(request: web.Request):
    user, err = _auth(request)
    if err:
        return err
    return web.json_response(request.app["autotrader"].snapshot())


async def api_auto_config(request: web.Request):
    user, err = _auth(request)
    if err:
        return err
    data = await _json_body(request)
    if data is None:
        return web.json_response({"ok": False, "error": "JSON invalide"}, status=400)
    at: AutoTrader = request.app["autotrader"]
    problem = at.apply_config(data)
    await at.draw(int(user["id"]), access.get_lang(user["id"]))
    if problem:
        return web.json_response({"ok": False, "error": problem}, status=400)
    return web.json_response(at.snapshot())


async def api_auto_toggle(request: web.Request):
    user, err = _auth(request)
    if err:
        return err
    data = await _json_body(request)
    if data is None or not isinstance(data.get("on"), bool):
        return web.json_response({"ok": False, "error": "Champ 'on' (true/false) requis"}, status=400)
    at: AutoTrader = request.app["autotrader"]
    at.cfg["chat_id"] = int(user["id"])
    problem = at.set_enabled(data["on"], access.get_lang(user["id"]))
    if problem:
        return web.json_response({"ok": False, "error": problem}, status=409)
    await at.draw(int(user["id"]), access.get_lang(user["id"]))
    return web.json_response(at.snapshot())


async def api_auto_reset(request: web.Request):
    user, err = _auth(request)
    if err:
        return err
    at: AutoTrader = request.app["autotrader"]
    at.reset_stats()
    await at.draw(int(user["id"]), access.get_lang(user["id"]))
    return web.json_response(at.snapshot())


async def api_auto_ssid(request: web.Request):
    user, err = _auth(request)
    if err:
        return err
    data = await _json_body(request)
    raw = str(data.get("ssid", "")).strip() if data else ""
    problem = validate_ssid(raw)
    if problem:
        return web.json_response({"ok": False, "error": problem}, status=400)
    if not PocketOptionWS(ssid=raw).is_demo and not ALLOW_REAL_ACCOUNT:
        return web.json_response(
            {"ok": False, "error": "Compte RÉEL refusé (ALLOW_REAL_ACCOUNT=1 pour l'autoriser). Utilise le compte démo."},
            status=400,
        )
    at: AutoTrader = request.app["autotrader"]
    at.balance = None
    at.po.set_ssid(raw)
    store.dirty = True      # la boucle de sauvegarde copie la clé dans Telegram
    return web.json_response({"ok": True})


async def api_auto_trade(request: web.Request):
    user, err = _auth(request)
    if err:
        return err
    data = await _json_body(request)
    if data is None:
        return web.json_response({"ok": False, "reason": "bad_request"}, status=400)
    at: AutoTrader = request.app["autotrader"]
    ok, reason = await at.submit_signal(
        int(user["id"]), access.get_lang(user["id"]),
        str(data.get("pair", "")), str(data.get("tf", "")), str(data.get("dir", "")).upper(),
    )
    return web.json_response({"ok": ok, "reason": reason}, status=400 if reason == "bad_request" else 200)


# ───────────────────────────── Claviers ─────────────────────────────
def lang_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🇫🇷 Francais", callback_data="lang:fr"),
                InlineKeyboardButton(text="🇬🇧 English", callback_data="lang:en"),
            ]
        ]
    )


def home_kb(lang: str, is_admin: bool = False) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=tr(lang, "⚡ Obtenir un signal", "⚡ Get signal"), callback_data="go:market")]]
    if is_admin:
        rows.append([InlineKeyboardButton(text="🤖 Auto-Trading", callback_data="at:menu")])
    if WEBAPP_URL.startswith("https://"):
        rows.append([InlineKeyboardButton(text="📱 Mini-App", web_app=WebAppInfo(url=WEBAPP_URL))])
    rows += [
        [InlineKeyboardButton(text="🆘 Support", callback_data="go:support"),
         InlineKeyboardButton(text="❓ FAQ", callback_data="go:faq")],
        [InlineKeyboardButton(text=tr(lang, "🔗 Lien partenaire", "🔗 Partner link"), url=PARTNER_LINK),
         InlineKeyboardButton(text="🌐 FR / EN", callback_data="go:lang")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def market_kb(lang: str) -> InlineKeyboardMarkup:
    back_txt = "⬅️ Back" if lang == "en" else "⬅️ Retour"
    otc_txt = "📊 OTC Pairs" if lang == "en" else "📊 Paires OTC"
    mkt_txt = "📈 Markets" if lang == "en" else "📈 Marches"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=otc_txt, callback_data="cat:OTC"),
                InlineKeyboardButton(text=mkt_txt, callback_data="cat:MKT"),
            ],
            [InlineKeyboardButton(text=back_txt, callback_data="go:home")],
        ]
    )


def pairs_kb(cat: str, lang: str) -> InlineKeyboardMarkup:
    plist = OTC_PAIRS if cat == "OTC" else MARKET_PICKS
    rows: list[list[InlineKeyboardButton]] = []
    for i in range(0, len(plist), 2):
        r = [InlineKeyboardButton(text=f"▪️ {plist[i]}", callback_data=f"pair:{plist[i]}")]
        if i + 1 < len(plist):
            r.append(InlineKeyboardButton(text=f"▪️ {plist[i + 1]}", callback_data=f"pair:{plist[i + 1]}"))
        rows.append(r)
    back_txt = "⬅️ Markets" if lang == "en" else "⬅️ Marches"
    rows.append([InlineKeyboardButton(text=back_txt, callback_data="go:market")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def tf_kb(pair: str, lang: str) -> InlineKeyboardMarkup:
    b = [InlineKeyboardButton(text=f"⏱ {t}", callback_data=f"gen:{pair}:{t}") for t in TIMEFRAMES]
    back = InlineKeyboardButton(text=tr(lang, "⬅️ Paires", "⬅️ Pairs"), callback_data="go:market")
    return InlineKeyboardMarkup(inline_keyboard=[b[:3], b[3:], [back]])


def result_kb(pair: str, tf: str, lang: str) -> InlineKeyboardMarkup:
    b = lambda text, data: InlineKeyboardButton(text=text, callback_data=data)
    return InlineKeyboardMarkup(inline_keyboard=[
        [b(tr(lang, "🔁 Nouveau signal", "🔁 Another signal"), f"gen:{pair}:{tf}")],
        [b(tr(lang, "💱 Autre paire", "💱 Other pair"), "go:market"), b("🏠 Menu", "go:home")],
    ])


def back_home_kb(lang: str) -> InlineKeyboardMarkup:
    home_txt = "⬅️ Menu" if lang == "en" else "⬅️ Menu"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="👑 Admin", url=ADMIN_URL)],
            [InlineKeyboardButton(text=home_txt, callback_data="go:home")],
        ]
    )


def start_welcome_text(lang: str) -> str:
    if lang == "en":
        return (
            "✨ B2K Signal Engine\n\n"
            "• TEST signals, for practising on a demo account\n\n"
            "⚠️ Every signal carries risk and is not 100% guaranteed."
        )
    return (
        "✨ B2K Signal Engine\n\n"
        "• Signaux de TEST, pour s'entraîner en démo\n\n"
        "⚠️ Tout signal comporte des risques et n'est pas garanti a 100%."
    )


# ───────────────────────────── Bot Telegram ─────────────────────────────
async def run_bot(autotrader: AutoTrader):
    if not BOT_TOKEN:
        log.error("BOT_TOKEN manquant dans Environment.")
        await asyncio.Event().wait()  # le serveur web reste actif

    bot = Bot(token=BOT_TOKEN)
    autotrader.bot = bot
    dp = Dispatcher()
    backup = Backup()

    # ---------- reprise après un redémarrage ----------
    saved = await backup.load(bot)
    if saved:
        autotrader.po.set_ssid(saved)
        if autotrader.cfg["enabled"] and autotrader.cfg.get("chat_id"):
            lang0 = access.get_lang(ADMIN_ID)
            autotrader.last_line = tr(lang0, "♻️ Le serveur a redémarré, je reprends.", "♻️ Server restarted, resuming.")
            await autotrader.draw(autotrader.cfg["chat_id"], lang0, fresh=True)

    async def backup_loop() -> None:
        while True:
            await asyncio.sleep(30)
            if store.dirty:
                await backup.save(bot, autotrader.po.ssid)

    async def set_commands() -> None:
        base = [
            BotCommand(command="start", description="Menu / Langue"),
            BotCommand(command="signal", description="Obtenir un signal"),
            BotCommand(command="support", description="Support"),
        ]
        try:
            await bot.set_my_commands(base)
            await bot.set_my_commands(
                [base[0], BotCommand(command="auto", description="Auto-Trading"), base[1],
                 BotCommand(command="clean", description="Effacer les anciens messages"), base[2]],
                scope=BotCommandScopeChat(chat_id=ADMIN_ID),
            )
        except Exception as exc:
            log.info("Commandes du menu non enregistrées : %s", exc)

    # ---------- les messages envoyés au bot sont effacés une fois traités ----------
    async def tidy(handler, event: Message, data):
        try:
            return await handler(event, data)
        finally:
            if event.chat.type == "private":
                try:
                    await event.delete()
                except Exception:
                    pass

    dp.message.outer_middleware(tidy)

    # ---------- écrans ----------
    async def show_lang(cid: int) -> None:
        await cleaner.show(bot, cid, "🌐 Choisis ta langue / Choose your language", lang_kb())

    async def show_home(cid: int, uid: int) -> None:
        lang = access.get_lang(uid)
        await cleaner.show(bot, cid, start_welcome_text(lang), home_kb(lang, access.is_admin(uid)))

    async def show_market(cid: int, lang: str) -> None:
        await cleaner.show(bot, cid, tr(lang, "📊 Choisis le marché", "📊 Choose a market"), market_kb(lang), slot="signal")

    async def show_support(cid: int, lang: str) -> None:
        text = tr(lang, f"🆘 Support\n\nÉcris directement à @{ADMIN_USERNAME}.", f"🆘 Support\n\nMessage @{ADMIN_USERNAME} directly.")
        await cleaner.show(bot, cid, text, back_home_kb(lang))

    async def show_auto(cid: int, uid: int, fresh: bool = False) -> None:
        lang = access.get_lang(uid)
        await cleaner.show(bot, cid, autotrader.menu_text(lang), autotrader.kb(lang), slot="auto", view="auto", fresh=fresh)

    def user_id(message: Message) -> int:
        return message.from_user.id if message.from_user else 0

    # ---------- commandes ----------
    @dp.message(CommandStart())
    async def on_start(message: Message):
        await cleaner.sweep(bot, message.chat.id, message.message_id)
        await show_lang(message.chat.id)

    @dp.message(Command("clean"))
    async def on_clean(message: Message):
        await cleaner.sweep(bot, message.chat.id, message.message_id)
        await show_home(message.chat.id, user_id(message))

    @dp.message(Command("signal"))
    async def on_signal(message: Message):
        await show_market(message.chat.id, access.get_lang(user_id(message)))

    @dp.message(Command("support"))
    async def on_support(message: Message):
        await show_support(message.chat.id, access.get_lang(user_id(message)))

    @dp.message(Command("auto"))
    async def on_auto(message: Message):
        if access.is_admin(user_id(message)):
            await show_auto(message.chat.id, ADMIN_ID, fresh=True)

    # Valeurs exactes : /stake 2, /maxtrades 10, /mult 2, /loss 20
    @dp.message(Command("stake", "maxtrades", "mult", "loss"))
    async def on_value(message: Message):
        if not access.is_admin(user_id(message)):
            return
        name, _, raw = (message.text or "").lstrip("/").partition(" ")
        setters = {"stake": autotrader.set_base_stake, "maxtrades": lambda v: autotrader.set_max_trades(int(v)),
                   "mult": autotrader.set_mult, "loss": autotrader.set_loss_limit}
        try:
            setters[name.split("@")[0]](float(raw.replace(",", ".")))
        except (ValueError, OverflowError, KeyError):
            autotrader.last_line = f"⚠️ Exemple : /{name} 2"
        await show_auto(message.chat.id, ADMIN_ID)

    # ---------- connexion du compte ----------
    async def connect_po(message: Message, raw: str) -> None:
        """Reçoit la clé copiée depuis Safari, se connecte et dit clairement si ça marche."""
        cid = message.chat.id
        if not access.is_admin(user_id(message)):
            await cleaner.show(bot, cid, "🔒 Réservé à l'admin.\n\nN'envoie jamais cette clé à quelqu'un : elle ouvre ton compte.", back_home_kb("fr"))
            return
        lang = access.get_lang(ADMIN_ID)
        raw = raw.strip()
        problem = validate_ssid(raw)
        if not problem and not PocketOptionWS(ssid=raw).is_demo and not ALLOW_REAL_ACCOUNT:
            problem = tr(lang, "Compte RÉEL refusé. Passe sur le compte démo et copie la clé à nouveau.",
                         "REAL account refused. Switch to the demo account and copy the key again.")
        if problem:
            autotrader.last_line = f"❌ {problem}"
            await show_auto(cid, ADMIN_ID)
            return
        autotrader.balance = None
        autotrader.last_line = ""
        autotrader.po.set_ssid(raw)
        await cleaner.show(bot, cid, tr(lang, "⏳ Connexion à Pocket Option...", "⏳ Connecting to Pocket Option..."), slot="auto")
        try:
            await autotrader.po.wait_ready(25)
            await asyncio.sleep(1)                       # laisse arriver le solde
            await backup.save(bot, autotrader.po.ssid)   # la clé survivra au prochain redémarrage
        except POError:
            pass                                         # l'écran Auto affiche l'état exact
        await show_auto(cid, ADMIN_ID, fresh=True)

    @dp.message(Command("ssid"))
    async def on_ssid(message: Message):
        parts = (message.text or "").split(None, 1)
        if len(parts) == 2:
            await connect_po(message, parts[1])

    @dp.message(F.text.startswith('42["auth"'))     # la clé collée seule
    async def on_key(message: Message):
        await connect_po(message, message.text)

    # ---------- visuels personnalisés ----------
    @dp.message(F.photo)
    async def on_photo(message: Message):
        uid = user_id(message)
        slot = access.awaiting_photo.pop(uid, None)
        if not slot or not access.is_admin(uid):
            return
        largest = message.photo[-1]
        buf = io.BytesIO()
        await bot.download(largest.file_id, destination=buf)
        (ASSETS_DIR / f"{slot}.jpg").write_bytes(buf.getvalue())
        store.data["photo_file_ids"][slot] = largest.file_id
        store.save()
        cleaner.file_ids.pop(slot, None)
        await show_home(message.chat.id, uid)

    @dp.message(F.text)
    async def on_text(message: Message):
        uid = user_id(message)
        slot = parse_photo_cmd(message.text or "")
        if slot and access.is_admin(uid):
            access.awaiting_photo[uid] = slot
            await cleaner.show(bot, message.chat.id, f"📷 Envoie la photo pour '{slot}'.", back_home_kb("fr"))

    # ---------- boutons ----------
    async def adopt(callback: CallbackQuery) -> tuple[int, int, str]:
        """Après un redémarrage, l'écran affiché est celui sur lequel on vient d'appuyer."""
        uid, cid, mid = callback.from_user.id, callback.message.chat.id, callback.message.message_id
        cur = cleaner.screen.get(cid)
        if not cur or cur[0] != mid:
            cleaner.screen[cid] = (mid, "")
            if cur:
                try:
                    await bot.delete_message(cid, cur[0])
                except Exception:
                    pass
        return uid, cid, access.get_lang(uid)

    @dp.callback_query(F.data.startswith("lang:"))
    async def cb_lang(callback: CallbackQuery):
        await callback.answer()
        uid, cid, _ = await adopt(callback)
        access.set_lang(uid, "en" if callback.data == "lang:en" else "fr")
        await show_home(cid, uid)

    @dp.callback_query(F.data.startswith("go:"))
    async def cb_go(callback: CallbackQuery):
        await callback.answer()
        uid, cid, lang = await adopt(callback)
        dest = callback.data.split(":", 1)[1]
        if dest == "lang":
            await show_lang(cid)
        elif dest == "market":
            await show_market(cid, lang)
        elif dest == "support":
            await show_support(cid, lang)
        elif dest == "faq":
            await cleaner.show(bot, cid, tr(
                lang,
                "❓ FAQ\n\n• 🧠 Signal analysé : calculé sur les vrais prix, avec la tendance, le RSI, le MACD et la volatilité. Méthode en test.\n• 🎲 Signal au hasard : utilisé quand les vrais prix sont indisponibles.\n"
                "• Ne mise pas d'argent réel dessus : rien ne prouve encore que la méthode gagne.\n"
                "• Entraîne-toi sur un compte démo.",
                "❓ FAQ\n\n• 🧠 Analysed signal: computed on real prices from trend, RSI, MACD and volatility. Under test.\n• 🎲 Random signal: used when real prices are unavailable.\n"
                "• Do not stake real money on them: nothing proves yet that the method wins.\n"
                "• Practise on a demo account."), back_home_kb(lang))
        else:
            await show_home(cid, uid)

    @dp.callback_query(F.data.startswith("cat:"))
    async def cb_cat(callback: CallbackQuery):
        await callback.answer()
        _, cid, lang = await adopt(callback)
        await cleaner.show(bot, cid, tr(lang, "💱 Choisis une paire", "💱 Choose a pair"),
                           pairs_kb(callback.data.split(":", 1)[1], lang), slot="signal")

    @dp.callback_query(F.data.startswith("pair:"))
    async def cb_pair(callback: CallbackQuery):
        await callback.answer()
        _, cid, lang = await adopt(callback)
        pair = callback.data.split(":", 1)[1]
        if pair in ALL_PAIRS:
            await cleaner.show(bot, cid, tr(lang, f"{pair}\n\n⏱ Choisis la durée", f"{pair}\n\n⏱ Choose the duration"),
                               tf_kb(pair, lang), slot="signal")

    @dp.callback_query(F.data.startswith("gen:"))
    async def cb_gen(callback: CallbackQuery):
        await callback.answer()
        _, cid, lang = await adopt(callback)
        _, pair, tf = callback.data.split(":", 2)
        if pair not in ALL_PAIRS or tf not in TIMEFRAMES:
            return
        real = None
        if autotrader.po.authenticated:
            await cleaner.show(bot, cid, tr(lang, f"🧠 Analyse de {pair} {tf}...", f"🧠 Analysing {pair} {tf}..."), slot="signal")
            try:
                real = await autotrader.look(pair, tf)
            except POError as exc:
                log.info("Vrais prix indisponibles pour %s : %s", pair, exc)
        if real:
            side = real["side"]
            head = "🟢 BUY" if side == 1 else "🔴 SELL" if side == -1 else tr(lang, "⏸ PAS DE SIGNAL", "⏸ NO SIGNAL")
            text = (
                f"{head}\n\n{pair}\n⏱ {tf}\n{MARKET[real['state']][lang == 'en']}\n"
                f"{tr(lang, 'Prix', 'Price')} {real['price']:g} | RSI {real['rsi']:.0f}\n\n"
                + tr(lang, "🧠 Calculé sur les vrais prix Pocket Option. Méthode en test : entraîne-toi en démo.",
                     "🧠 Computed on real Pocket Option prices. Method under test: practise on demo.")
            )
            slot = {1: "buy", -1: "sell"}.get(side, "signal")
        else:
            await cleaner.show(bot, cid, tr(lang, f"🎲 Tirage {pair} {tf}...", f"🎲 Drawing {pair} {tf}..."), slot="signal")
            await asyncio.sleep(0.9)
            buy = analyzer.analyze(pair, tf, lang).action == "BUY"
            text = (
                f"{'🟢 BUY' if buy else '🔴 SELL'}\n\n{pair}\n⏱ {tf}\n\n"
                + tr(lang, "🎲 Signal de TEST : sens aléatoire, prix simulés. Ne mise pas d'argent réel dessus.",
                     "🎲 TEST signal: random direction, simulated prices. Do not stake real money on it.")
            )
            slot = "buy" if buy else "sell"
        await cleaner.show(bot, cid, text, result_kb(pair, tf, lang), slot=slot)

    @dp.callback_query(F.data.startswith("at:"))
    async def cb_auto(callback: CallbackQuery):
        lang = access.get_lang(callback.from_user.id)
        if not access.is_admin(callback.from_user.id):
            await callback.answer(tr(lang, "Réservé à l'admin.", "Admin only."), show_alert=True)
            return
        _, action, arg = (callback.data + "::").split(":")[:3]
        if action == "noop":
            await callback.answer()
            return
        c, note = autotrader.cfg, ""
        try:
            if action == "toggle":
                c["chat_id"] = callback.message.chat.id
                note = autotrader.set_enabled(not c["enabled"], lang) or ""
            elif action == "max":
                autotrader.set_max_trades(autotrader.max_trades() + int(arg))
            elif action == "stake":
                autotrader.set_base_stake(float(c["base_stake"]) + float(arg))
            elif action == "loss":
                autotrader.set_loss_limit(float(c["loss_limit"]) + float(arg))
            elif action == "mult":
                autotrader.set_mult(float(c["mult"]) + float(arg))
            elif action in ("pair", "tf"):
                autotrader.next_choice(action)
            elif action == "engine":
                autotrader.set_engine("random" if c["engine"] == "real" else "real")
            elif action == "test":
                if autotrader.testing or not autotrader.po.authenticated:
                    await callback.answer(tr(lang, "Un test est déjà en cours ou le compte n'est pas connecté.", "A test is running or the account is not connected."), show_alert=True)
                    return
                await callback.answer()
                await adopt(callback)
                cid = callback.message.chat.id
                await cleaner.show(bot, cid, tr(lang, "🧪 Test sur les vraies bougies passées. Environ une minute...", "🧪 Testing on past real candles. About a minute..."), slot="auto", view="test")
                try:
                    result = autotrader.test_text(await autotrader.past_test(), lang)
                except POError as exc:
                    result = f"⚠️ {exc}"
                back = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Auto-Trading", callback_data="at:menu")]])
                if cleaner.view.get(cid) == "test":       # sinon l'admin est déjà passé à autre chose
                    await cleaner.show(bot, cid, result, back, slot="auto", view="test")
                else:
                    autotrader.last_line = result.splitlines()[3]
                return
            elif action == "mg":
                autotrader.set_martingale(not c["martingale"])
            elif action == "cont":
                c["continuous"] = not c["continuous"]
                store.save()
            elif action == "reset":
                autotrader.reset_stats()
        except ValueError:
            pass
        await callback.answer(note, show_alert=bool(note))
        await adopt(callback)
        await show_auto(callback.message.chat.id, ADMIN_ID)

    helpers = [asyncio.create_task(backup_loop()), asyncio.create_task(set_commands())]
    try:
        while True:
            try:
                await dp.start_polling(bot, drop_pending_updates=True, close_bot_session=False)
                break  # arrêt propre (SIGTERM / SIGINT)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Telegram déconnecté, nouvel essai dans 4 s : %s", exc)
                await asyncio.sleep(4)
    finally:
        for t in helpers:
            t.cancel()
        if store.dirty:
            await backup.save(bot, autotrader.po.ssid)
        await bot.session.close()


async def keep_alive() -> None:
    """Render gratuit s'endort après 15 min sans visite : le bot se rend visite toutes les 10 min."""
    if not (KEEP_ALIVE and PUBLIC_URL):
        await asyncio.Event().wait()
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
        while True:
            await asyncio.sleep(600)
            try:
                async with session.get(f"{PUBLIC_URL}/health") as resp:
                    await resp.read()
            except Exception as exc:
                log.info("Visite de maintien impossible : %s", exc)


async def run_mt5() -> None:
    """Le second bot. S'il plante, il est relancé et le bot Pocket Option continue."""
    while True:
        try:
            await mt5_bot.run()
        except Exception:
            log.exception("Bot MT5 arrêté, relance dans 30 s")
        await asyncio.sleep(30)


async def main():
    po = PocketOptionWS()
    autotrader = AutoTrader(po)
    app = web.Application()
    app["autotrader"] = autotrader
    app.router.add_get("/", index)
    app.router.add_get("/webapp", index)
    app.router.add_get("/health", health)
    app.router.add_get("/api/auto/state", api_auto_state)
    app.router.add_post("/api/auto/config", api_auto_config)
    app.router.add_post("/api/auto/toggle", api_auto_toggle)
    app.router.add_post("/api/auto/reset", api_auto_reset)
    app.router.add_post("/api/auto/ssid", api_auto_ssid)
    app.router.add_post("/api/auto/trade", api_auto_trade)
    app.router.add_post("/api/auto/test", api_auto_test)
    app.router.add_get("/api/market", api_market)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    log.info("Serveur web démarré sur le port %s", PORT)
    tasks = [
        asyncio.create_task(analyzer.run(), name="analyzer"),
        asyncio.create_task(run_bot(autotrader), name="telegram"),
        asyncio.create_task(po.run_forever(), name="pocketoption"),
        asyncio.create_task(autotrader.run_loop(), name="autoloop"),
        asyncio.create_task(keep_alive(), name="keepalive"),
        asyncio.create_task(run_mt5(), name="mt5"),
    ]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in done:
            if not t.cancelled() and t.exception():
                raise t.exception()
    finally:
        po.stop()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
