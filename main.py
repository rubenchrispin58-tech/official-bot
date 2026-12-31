import asyncio
import datetime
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

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
    WebAppInfo,
)
from PIL import Image, ImageDraw

from po_client import POError, PocketOptionWS, validate_ssid

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
log = logging.getLogger("b2k_stable_bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if "REMPLACE" in BOT_TOKEN.upper():   # valeur provisoire : le serveur web tourne, le bot attend le vrai token
    BOT_TOKEN = ""
PORT = int(os.getenv("PORT", "10000"))
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip()

ADMIN_USERNAME = "b2k_ruben"
ADMIN_URL = f"https://t.me/{ADMIN_USERNAME}"
PROMO_CODE = "FRIENDXYZLOERADB"
PARTNER_LINK = "https://pocket-friends.co/r/xyzloeradb"

FREE_TRIALS_LIMIT = 5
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
TIMEFRAMES = {"S5": 5, "S15": 15, "S30": 30, "M1": 60}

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
AUTO_MAX_LOSS = _env_float("AUTO_MAX_LOSS", 10.0)              # perte maximale par session, en $
RESULT_GRACE_S = 40                                            # attente du résultat après l'expiration


# ───────────────────────────── Sauvegarde Persistante ─────────────────────────────
def default_session() -> dict:
    return {
        "opened": 0, "wins": 0, "losses": 0, "ties": 0, "unknown": 0,
        "pnl": 0.0, "loss_streak": 0, "lat_sum": 0.0, "lat_n": 0,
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
        "session": default_session(),
    }


class PersistentState:
    def __init__(self, path: Path):
        self.path = path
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
        try:
            self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:
            log.warning("Erreur sauvegarde %s : %s", self.path, exc)


store = PersistentState(STATE_FILE)


# ───────────────────────────── Visuels /set_photo_* ─────────────────────────────
def build_default_banner(kind: str) -> bytes:
    w, h = 900, 300
    if kind == "buy":
        bg, accent = (12, 42, 31), (34, 197, 94)
    elif kind == "sell":
        bg, accent = (48, 16, 24), (239, 68, 68)
    else:
        bg, accent = (15, 23, 42), (59, 130, 246)
    img = Image.new("RGB", (w, h), bg)
    draw = ImageDraw.Draw(img)
    draw.rectangle([14, 14, w - 14, h - 14], outline=accent, width=5)
    draw.rectangle([46, 68, w - 46, h - 68], fill=(24, 34, 52), outline=accent, width=2)
    draw.rectangle([100, 135, w - 100, 175], fill=(40, 52, 74))
    draw.rectangle([100, 135, 100 + int((w - 200) * 0.75), 175], fill=accent)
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


# ───────────────────────────── Auto-Suppression Sécurisée ─────────────────────────────
class ChatCleaner:
    def __init__(self):
        self.last_bot_msg: dict[int, int] = {}

    async def purge_previous(self, bot: Bot, chat_id: int):
        prev_id = self.last_bot_msg.pop(chat_id, None)
        if prev_id:
            try:
                await bot.delete_message(chat_id=chat_id, message_id=prev_id)
            except Exception:
                pass

    async def send_clean(
        self,
        bot: Bot,
        chat_id: int,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> Message | None:
        await self.purge_previous(bot, chat_id)
        try:
            msg = await bot.send_message(
                chat_id=chat_id,
                text=text,
                reply_markup=reply_markup,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
            self.last_bot_msg[chat_id] = msg.message_id
            return msg
        except Exception as exc:
            log.warning("Erreur envoi message chat %s : %s", chat_id, exc)
            return None

    async def send_photo_clean(
        self,
        bot: Bot,
        chat_id: int,
        photo: BufferedInputFile,
        caption: str,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> Message | None:
        await self.purge_previous(bot, chat_id)
        try:
            msg = await bot.send_photo(
                chat_id=chat_id,
                photo=photo,
                caption=caption,
                reply_markup=reply_markup,
            )
            self.last_bot_msg[chat_id] = msg.message_id
            return msg
        except Exception as exc:
            log.warning("Erreur envoi photo chat %s : %s", chat_id, exc)
            return None

    async def edit_clean(
        self,
        bot: Bot,
        chat_id: int,
        message_id: int,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> Message | None:
        try:
            msg = await bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                reply_markup=reply_markup,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
            self.last_bot_msg[chat_id] = msg.message_id
            return msg
        except Exception:
            return await self.send_clean(bot, chat_id, text, reply_markup=reply_markup)


cleaner = ChatCleaner()


# ───────────────────────────── Accès & Vérification 10$ ─────────────────────────────
class AccessManager:
    def __init__(self):
        self.awaiting_photo: dict[int, str] = {}
        self.awaiting_verify: set[int] = set()

    def has_saved_lang(self, uid: int) -> bool:
        return str(uid) in store.data["lang"]

    def get_lang(self, uid: int) -> str:
        return store.data["lang"].get(str(uid), "fr")

    def set_lang(self, uid: int, lang: str):
        store.data["lang"][str(uid)] = lang
        store.save()

    def is_admin(self, username: str | None) -> bool:
        return bool(username and username.lstrip("@").lower() == ADMIN_USERNAME.lower())

    def add_user(self, target_id: int):
        auth = set(store.data["authorized_ids"])
        auth.add(target_id)
        store.data["authorized_ids"] = sorted(auth)
        store.data["pending_claims"].pop(str(target_id), None)
        store.save()

    def del_user(self, target_id: int):
        auth = set(store.data["authorized_ids"])
        auth.discard(target_id)
        store.data["authorized_ids"] = sorted(auth)
        store.save()

    def submit_claim(self, uid: int, ref_code: str):
        store.data["pending_claims"][str(uid)] = {
            "ref_id": ref_code.strip(),
            "declared_10": True,
            "ts": int(time.time()),
        }
        store.save()

    def can_generate(self, uid: int, username: str | None) -> bool:
        if self.is_admin(username) or uid in set(store.data["authorized_ids"]):
            return True
        used = int(store.data["used_trials"].get(str(uid), 0))
        return used < FREE_TRIALS_LIMIT

    def consume_trial(self, uid: int, username: str | None):
        if not self.is_admin(username) and uid not in set(store.data["authorized_ids"]):
            k = str(uid)
            store.data["used_trials"][k] = int(store.data["used_trials"].get(k, 0)) + 1
            store.save()

    def status_text(self, uid: int, username: str | None, lang: str) -> str:
        if self.is_admin(username):
            return "Illimite (Admin)" if lang == "fr" else "Unlimited (Admin)"
        if uid in set(store.data["authorized_ids"]):
            return "Actif (10$ verifie)" if lang == "fr" else "Active ($10 verified)"
        if str(uid) in store.data["pending_claims"]:
            return "En attente de validation admin" if lang == "fr" else "Pending admin check"
        left = max(0, FREE_TRIALS_LIMIT - int(store.data["used_trials"].get(str(uid), 0)))
        if lang == "en":
            return f"{left} free trial(s) left out of {FREE_TRIALS_LIMIT}"
        return f"{left} essai(s) gratuit(s) restant(s) sur {FREE_TRIALS_LIMIT}"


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
            tf_mult = {"S5": 0.65, "S15": 1.0, "S30": 1.35, "M1": 1.75}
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
        return float(self.sess["pnl"]) <= -AUTO_MAX_LOSS

    def next_choice(self, key: str) -> None:
        """Passe à la paire OTC ou à la durée suivante (boutons du menu)."""
        options = OTC_PAIRS if key == "pair" else list(TIMEFRAMES)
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

    def set_enabled(self, on: bool, lang: str) -> str | None:
        """Active / désactive. Retourne un message d'erreur si c'est refusé."""
        if on:
            if self.po.status == "no_ssid":
                return tr(lang, "PO_SSID manquant dans les variables Render.", "PO_SSID is missing in Render variables.")
            if not self.po.is_demo and not ALLOW_REAL_ACCOUNT:
                return tr(
                    lang,
                    "Compte RÉEL détecté : auto-trading bloqué (ALLOW_REAL_ACCOUNT=1 pour l'autoriser).",
                    "REAL account detected: auto-trading blocked (set ALLOW_REAL_ACCOUNT=1 to allow it).",
                )
            if self.session_finished() or self.loss_limit_hit():
                self.new_session()
            self._loop_failures, self._loop_opened = 0, None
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

    def set_martingale(self, on: bool) -> None:
        self.cfg["martingale"] = bool(on)
        self.sess["loss_streak"] = 0
        store.save()

    # ---------- affichage ----------
    def po_status_text(self, lang: str) -> str:
        demo = "DEMO" if self.po.is_demo else tr(lang, "RÉEL", "REAL")
        return {
            "ready": f"✅ {tr(lang, 'connecté', 'connected')} ({demo})",
            "connecting": f"⏳ {tr(lang, 'connexion...', 'connecting...')}",
            "authenticating": f"⏳ {tr(lang, 'authentification...', 'authenticating...')}",
            "auth_refused": f"❌ {tr(lang, 'SSID refusé ou expiré', 'SSID refused or expired')}",
            "disconnected": f"🔌 {tr(lang, 'déconnecté (reconnexion auto)', 'disconnected (auto-reconnect)')}",
            "no_ssid": f"⚠️ {tr(lang, 'PO_SSID manquant', 'PO_SSID missing')}",
        }.get(self.po.status, self.po.status)

    def menu_text(self, lang: str) -> str:
        c, s = self.cfg, self.sess
        state = "🟢 ON" if c["enabled"] else "🔴 OFF"
        mg = f"ON x{c['mult']:g}" if c["martingale"] else "OFF"
        counts = tr(
            lang,
            f"{s['wins']}G · {s['losses']}P · {s['ties']}É",
            f"{s['wins']}W · {s['losses']}L · {s['ties']}T",
        )
        lines = [
            tr(lang, "🤖 Auto-Trading Pocket Option", "🤖 Pocket Option Auto-Trading"),
            "",
            f"• {tr(lang, 'État', 'Status')} : {state}",
            f"• {tr(lang, 'Compte PO', 'PO account')} : {self.po_status_text(lang)}",
            f"• Session : {s['opened']}/{c['max_trades']} trades ({counts}) | P&L {money(s['pnl'], True)}",
            f"• {tr(lang, 'Mise de base', 'Base stake')} : {money(c['base_stake'])}",
            f"• Martingale : {mg}",
            f"• {tr(lang, 'Boucle auto', 'Auto loop')} : {c['pair']} {c['tf']} | {tr(lang, 'arrêt à', 'stops at')} -{money(AUTO_MAX_LOSS)}",
            f"• {tr(lang, 'Prochaine mise', 'Next stake')} : {money(self.current_stake())}",
            "",
            tr(
                lang,
                "Un seul trade à la fois • signaux ADMIN uniquement • signaux ALÉATOIRES pour l'instant (mode test).",
                "One trade at a time • ADMIN signals only • signals are RANDOM for now (test mode).",
            ),
            tr(
                lang,
                "Valeurs exactes : /stake 2 · /maxtrades 10 · /mult 2",
                "Exact values: /stake 2 · /maxtrades 10 · /mult 2",
            ),
        ]
        if s.get("lat_n"):
            avg = float(s["lat_sum"]) / int(s["lat_n"])
            lines.insert(9, f"• {tr(lang, 'Latence moy. ordre', 'Avg order latency')} : {avg:.0f} ms ({s['lat_n']})")
        if self.po.status in ("no_ssid", "auth_refused"):
            lines += [
                "",
                tr(
                    lang,
                    "🔑 Pas encore connecté : colle ici la clé copiée depuis Safari (elle sera effacée).",
                    "🔑 Connect your demo account: send /ssid then the Pocket Option auth message (it will be deleted).",
                ),
            ]
        return "\n".join(lines)

    def kb(self, lang: str) -> InlineKeyboardMarkup:
        c = self.cfg
        on = bool(c["enabled"])
        rows: list[list[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton(
                    text=tr(lang, "🔴 Désactiver", "🔴 Turn OFF") if on else tr(lang, "🟢 Activer", "🟢 Turn ON"),
                    callback_data="at:toggle",
                )
            ],
            [
                InlineKeyboardButton(text="➖", callback_data="at:max:-1"),
                InlineKeyboardButton(text=f"{c['max_trades']} trades", callback_data="at:noop"),
                InlineKeyboardButton(text="➕", callback_data="at:max:+1"),
            ],
            [
                InlineKeyboardButton(text="➖", callback_data="at:stake:-1"),
                InlineKeyboardButton(text=f"{tr(lang, 'Mise', 'Stake')} {money(c['base_stake'])}", callback_data="at:noop"),
                InlineKeyboardButton(text="➕", callback_data="at:stake:+1"),
            ],
            [
                InlineKeyboardButton(text=f"💱 {c['pair']}", callback_data="at:pair"),
                InlineKeyboardButton(text=f"⏱️ {c['tf']}", callback_data="at:tf"),
            ],
            [InlineKeyboardButton(text=f"♟️ Martingale : {'ON' if c['martingale'] else 'OFF'}", callback_data="at:mg")],
        ]
        if c["martingale"]:
            rows.append(
                [
                    InlineKeyboardButton(text="➖", callback_data="at:mult:-0.5"),
                    InlineKeyboardButton(text=f"x{c['mult']:g}", callback_data="at:noop"),
                    InlineKeyboardButton(text="➕", callback_data="at:mult:+0.5"),
                ]
            )
        rows.append(
            [
                InlineKeyboardButton(text=tr(lang, "🔄 Nouvelle session", "🔄 New session"), callback_data="at:reset"),
                InlineKeyboardButton(text=tr(lang, "♻️ Rafraîchir", "♻️ Refresh"), callback_data="at:menu"),
            ]
        )
        rows.append([InlineKeyboardButton(text="⬅️ Menu", callback_data="go:home")])
        return InlineKeyboardMarkup(inline_keyboard=rows)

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
            "next_stake": self.current_stake(),
            "max_stake_cap": AUTO_MAX_STAKE,
            "in_flight": self.in_flight,
            "session": {
                "opened": int(s["opened"]), "wins": int(s["wins"]), "losses": int(s["losses"]),
                "ties": int(s["ties"]), "unknown": int(s.get("unknown", 0)),
                "pnl": round(float(s["pnl"]), 2), "loss_streak": int(s["loss_streak"]),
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
        if not self.cfg["enabled"]:
            return False, "auto_off"
        if self.bot is None:
            return False, "bot_not_ready"
        if self.in_flight:
            return False, "in_flight"
        if self.session_finished():
            await self._finish_session(self.bot, chat_id, lang)
            return False, "session_finished"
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
            await self._notify(
                self.bot, chat_id,
                tr(lang, f"🛑 Perte maximale de la session atteinte ({money(AUTO_MAX_LOSS)}).",
                   f"🛑 Session loss limit reached ({money(AUTO_MAX_LOSS)})."),
            )
            await self._finish_session(self.bot, chat_id, lang)
            return
        if not self.po.authenticated:
            return
        if self._loop_opened is not None:
            self._loop_failures = self._loop_failures + 1 if int(self.sess["opened"]) == self._loop_opened else 0
        if self._loop_failures >= 3:
            c["enabled"] = False
            self._loop_failures, self._loop_opened = 0, None
            store.save()
            await self._notify(
                self.bot, chat_id,
                tr(lang, "🛑 3 ordres refusés de suite : auto-trading arrêté. Change de paire ou de durée.",
                   "🛑 3 orders refused in a row: auto-trading stopped. Change the pair or duration."),
            )
            return
        self._loop_opened = int(self.sess["opened"])
        self.in_flight = True
        self.spawn(self.bot, chat_id, lang, analyzer.analyze(c["pair"], c["tf"], lang), reserved=True)

    async def run_loop(self) -> None:
        while True:
            await asyncio.sleep(5)
            try:
                await self.loop_step()
            except Exception:
                log.exception("Erreur dans la boucle automatique")

    # ---------- exécution ----------
    def wants_signal(self, uname: str | None) -> bool:
        return bool(self.cfg["enabled"]) and access.is_admin(uname)

    def spawn(self, bot: Bot, chat_id: int, lang: str, card: SignalCard, reserved: bool = False) -> None:
        t_signal = time.perf_counter()
        task = asyncio.create_task(self._handle_signal(bot, chat_id, lang, card, t_signal, reserved))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _notify(self, bot: Bot, chat_id: int, text: str) -> None:
        # send_message direct (pas le "cleaner") : les notifications de trade ne doivent jamais être effacées.
        try:
            await bot.send_message(chat_id, text, link_preview_options=LinkPreviewOptions(is_disabled=True))
        except Exception as exc:
            log.warning("Notification Telegram impossible : %s", exc)

    async def _handle_signal(
        self, bot: Bot, chat_id: int, lang: str, card: SignalCard, t_signal: float, reserved: bool = False
    ) -> None:
        # reserved=True : le créneau (in_flight) a déjà été pris par submit_signal (mini-app).
        running = False
        try:
            if not self.cfg["enabled"]:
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
            await self._notify(bot, chat_id, f"⚠️ Auto-trade : {exc}. " + tr(lang, "Trade ignoré.", "Trade skipped."))
            return

        stake = self.current_stake()
        action = "call" if card.action == "BUY" else "put"
        duration = TIMEFRAMES[card.tf]
        try:
            order = await self.po.open_order(asset, stake, action, duration)
        except POError as exc:
            await self._notify(
                bot, chat_id,
                f"❌ {tr(lang, 'Ordre non ouvert', 'Order not opened')} ({card.pair} {card.tf}) : {exc}\n"
                + tr(lang, "(non compté dans la session)", "(not counted in the session)"),
            )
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
        demo = "DEMO" if self.po.is_demo else tr(lang, "RÉEL", "REAL")
        await self._notify(
            bot, chat_id,
            f"🚀 {tr(lang, 'Trade ouvert', 'Trade opened')} ({n}/{c['max_trades']})\n"
            f"• {tr(lang, 'Paire', 'Pair')} : {card.pair}\n"
            f"• {tr(lang, 'Sens', 'Side')} : {card.action} ({action})\n"
            f"• {tr(lang, 'Mise', 'Stake')} : {money(stake)}\n"
            f"• {tr(lang, 'Durée', 'Duration')} : {duration}s ({card.tf})\n"
            f"• {tr(lang, 'Compte', 'Account')} : {demo}\n"
            f"• ⏱️ {tr(lang, 'Latence PO (envoi → confirmation)', 'PO latency (send → ack)')} : {order.latency_ms:.0f} ms\n"
            f"• ⏱️ {tr(lang, 'Signal → ordre confirmé', 'Signal → order confirmed')} : {total_ms:.0f} ms",
        )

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
        store.save()
        self.history.appendleft({
            "ts": int(time.time()), "n": n, "pair": card.pair, "tf": card.tf, "dir": card.action,
            "stake": stake, "outcome": res.outcome if res else "unknown",
            "net": round(res.net, 2) if res else 0.0,
            "latency_ms": round(order.latency_ms), "total_ms": round(total_ms),
        })

        finished = self.session_finished()
        lines = [
            head,
            f"• Trade {n}/{c['max_trades']} : {card.pair} {card.action} {card.tf}",
            tr(lang,
               f"• Bilan : {s['wins']} gain(s) / {s['losses']} perte(s) / {s['ties']} égalité(s) | P&L {money(s['pnl'], True)}",
               f"• Summary: {s['wins']} win(s) / {s['losses']} loss(es) / {s['ties']} tie(s) | P&L {money(s['pnl'], True)}"),
        ]
        if not finished and c["enabled"]:
            lines.append(f"• {tr(lang, 'Prochaine mise', 'Next stake')} : {money(self.current_stake())}")
        await self._notify(bot, chat_id, "\n".join(lines))

        if finished:
            await self._finish_session(bot, chat_id, lang)

    async def _finish_session(self, bot: Bot, chat_id: int, lang: str) -> None:
        c, s = self.cfg, self.sess
        c["enabled"] = False
        store.save()
        extra = f" • ⚠️ {s['unknown']} ?" if s["unknown"] else ""
        await self._notify(
            bot, chat_id,
            f"🏁 {tr(lang, 'Session terminée', 'Session finished')} : {s['opened']}/{c['max_trades']} trades\n"
            + tr(lang,
                 f"• Gains : {s['wins']} • Pertes : {s['losses']} • Égalités : {s['ties']}{extra}\n",
                 f"• Wins: {s['wins']} • Losses: {s['losses']} • Ties: {s['ties']}{extra}\n")
            + f"• P&L : {money(s['pnl'], True)}\n"
            + tr(lang, "🔴 Auto-Trading désactivé automatiquement.", "🔴 Auto-Trading turned off automatically."),
        )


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


def _auth(request: web.Request):
    """(user, None) si c'est l'admin, sinon (None, réponse d'erreur)."""
    user = verify_init_data(request.headers.get("X-Telegram-Init-Data", ""), BOT_TOKEN)
    if user is None:
        return None, web.json_response({"ok": False, "error": "Ouvre le mini-app depuis Telegram."}, status=401)
    if not access.is_admin(user.get("username")):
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
    return web.json_response(at.snapshot())


async def api_auto_reset(request: web.Request):
    user, err = _auth(request)
    if err:
        return err
    at: AutoTrader = request.app["autotrader"]
    at.new_session()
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
    request.app["autotrader"].po.set_ssid(raw)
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
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="⚡ Get signal", callback_data="go:market")],
    ]
    if is_admin:
        rows.append([InlineKeyboardButton(text="🤖 Auto-Trading", callback_data="at:menu")])
    if WEBAPP_URL.startswith("https://"):
        rows.append([InlineKeyboardButton(text="📱 Mini-App", web_app=WebAppInfo(url=WEBAPP_URL))])
    if lang == "en":
        rows.extend([
            [
                InlineKeyboardButton(text="💎 Account", callback_data="go:account"),
                InlineKeyboardButton(text="✅ Verify $10", callback_data="go:verify10"),
            ],
            [
                InlineKeyboardButton(text="🔗 Link & Promo", url=PARTNER_LINK),
                InlineKeyboardButton(text="👑 Admin", url=ADMIN_URL),
            ],
            [
                InlineKeyboardButton(text="❓ FAQ", callback_data="go:faq"),
                InlineKeyboardButton(text="🆘 Support", callback_data="go:support"),
            ],
            [InlineKeyboardButton(text="🌐 FR / EN", callback_data="go:lang")],
        ])
    else:
        rows.extend([
            [
                InlineKeyboardButton(text="💎 Mon compte", callback_data="go:account"),
                InlineKeyboardButton(text="✅ Verifier 10$", callback_data="go:verify10"),
            ],
            [
                InlineKeyboardButton(text="🔗 Lien & Promo", url=PARTNER_LINK),
                InlineKeyboardButton(text="👑 Admin", url=ADMIN_URL),
            ],
            [
                InlineKeyboardButton(text="❓ FAQ", callback_data="go:faq"),
                InlineKeyboardButton(text="🆘 Support", callback_data="go:support"),
            ],
            [InlineKeyboardButton(text="🌐 FR / EN", callback_data="go:lang")],
        ])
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
    back_txt = "⬅️ Pairs" if lang == "en" else "⬅️ Paires"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="⏱️ S5", callback_data=f"gen:{pair}:S5"),
                InlineKeyboardButton(text="⏱️ S15", callback_data=f"gen:{pair}:S15"),
            ],
            [
                InlineKeyboardButton(text="⏱️ S30", callback_data=f"gen:{pair}:S30"),
                InlineKeyboardButton(text="⏱️ M1", callback_data=f"gen:{pair}:M1"),
            ],
            [InlineKeyboardButton(text=back_txt, callback_data="go:market")],
        ]
    )


def result_kb(pair: str, tf: str, lang: str) -> InlineKeyboardMarkup:
    again_txt = "🔁 Another signal" if lang == "en" else "🔁 Nouveau signal"
    sig_txt = "⚡ Get signal" if lang == "en" else "⚡ Get signal"
    home_txt = "🏠 Menu" if lang == "en" else "🏠 Menu"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=again_txt, callback_data=f"gen:{pair}:{tf}")],
            [
                InlineKeyboardButton(text=sig_txt, callback_data="go:market"),
                InlineKeyboardButton(text="👑 Admin", url=ADMIN_URL),
            ],
            [InlineKeyboardButton(text=home_txt, callback_data="go:home")],
        ]
    )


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
            "• 5 free trials included\n\n"
            "⚠️ Every signal carries risk and is not 100% guaranteed."
        )
    return (
        "✨ B2K Signal Engine\n\n"
        "• 5 essais gratuits inclus\n\n"
        "⚠️ Tout signal comporte des risques et n'est pas garanti a 100%."
    )


def locked_signup_text(lang: str) -> str:
    if lang == "en":
        return (
            "🔒 Free trials finished (5/5 used)\n\n"
            f"• Link: {PARTNER_LINK}\n"
            f"• Promo code: {PROMO_CODE}\n"
            "• Deposit $10 on the account created via the partner link, then use 'Verify $10'."
        )
    return (
        "🔒 Essais gratuits termines (5/5 utilises)\n\n"
        f"• Lien : {PARTNER_LINK}\n"
        f"• Code promo : {PROMO_CODE}\n"
        "• Inclus 10$ sur le compte inscrit avec le lien partenaire, puis utilise 'Verifier 10$'."
    )


# ───────────────────────────── Bot Telegram ─────────────────────────────
async def run_bot(autotrader: AutoTrader):
    if not BOT_TOKEN:
        log.error("BOT_TOKEN manquant dans Environment.")
        await asyncio.Event().wait()  # le serveur web reste actif

    bot = Bot(token=BOT_TOKEN)
    autotrader.bot = bot
    dp = Dispatcher()

    # Bot privé : les signaux étant aléatoires, seul l'admin peut l'utiliser.
    async def admin_only(handler, event, data):
        user = event.from_user
        if access.is_admin(user.username if user else None):
            return await handler(event, data)
        await event.answer("🔒 Bot privé.")

    dp.message.outer_middleware(admin_only)
    dp.callback_query.outer_middleware(admin_only)

    @dp.message(CommandStart())
    async def on_start(message: Message):
        uid = message.from_user.id if message.from_user else 0
        access.awaiting_verify.discard(uid)
        if access.has_saved_lang(uid):
            lang = access.get_lang(uid)
            photo = await get_slot_photo(bot, "menu")
            await cleaner.send_photo_clean(bot, message.chat.id, photo, start_welcome_text(lang), reply_markup=home_kb(lang, access.is_admin(message.from_user.username if message.from_user else None)))
            return
        await cleaner.send_clean(
            bot,
            message.chat.id,
            "🌐 Choisis une langue / Choose a language :",
            reply_markup=lang_kb(),
        )

    @dp.message(Command("add"))
    async def on_add(message: Message):
        uname = message.from_user.username if message.from_user else None
        if not access.is_admin(uname):
            return
        parts = (message.text or "").split()
        if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
            await cleaner.send_clean(bot, message.chat.id, "Usage : /add <ID>")
            return
        target_id = int(parts[1])
        access.add_user(target_id)
        await cleaner.send_clean(bot, message.chat.id, f"✅ ID {target_id} ajoute.")

    @dp.message(Command("del"))
    async def on_del(message: Message):
        uname = message.from_user.username if message.from_user else None
        if not access.is_admin(uname):
            return
        parts = (message.text or "").split()
        if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
            await cleaner.send_clean(bot, message.chat.id, "Usage : /del <ID>")
            return
        target_id = int(parts[1])
        access.del_user(target_id)
        await cleaner.send_clean(bot, message.chat.id, f"🗑️ ID {target_id} retire.")

    async def send_auto_menu(chat_id: int, lang: str, edit_id: int | None = None) -> None:
        text, kb = autotrader.menu_text(lang), autotrader.kb(lang)
        if edit_id is not None:
            await cleaner.edit_clean(bot, chat_id, edit_id, text, reply_markup=kb)
        else:
            await cleaner.send_clean(bot, chat_id, text, reply_markup=kb)

    def first_number(message: Message) -> float | None:
        parts = (message.text or "").split()
        if len(parts) < 2:
            return None
        try:
            return float(parts[1].replace(",", "."))
        except ValueError:
            return None

    # NB : ces commandes doivent rester AVANT le handler F.text, sinon on_text les intercepte.
    @dp.message(Command("auto"))
    async def on_auto(message: Message):
        uid = message.from_user.id if message.from_user else 0
        uname = message.from_user.username if message.from_user else None
        if not access.is_admin(uname):
            return
        await send_auto_menu(message.chat.id, access.get_lang(uid))

    @dp.message(Command("stake"))
    async def on_stake(message: Message):
        uid = message.from_user.id if message.from_user else 0
        uname = message.from_user.username if message.from_user else None
        if not access.is_admin(uname):
            return
        val = first_number(message)
        if val is None:
            await cleaner.send_clean(bot, message.chat.id, "Usage : /stake <montant>  (min 1)")
            return
        autotrader.set_base_stake(val)
        await send_auto_menu(message.chat.id, access.get_lang(uid))

    @dp.message(Command("maxtrades"))
    async def on_maxtrades(message: Message):
        uid = message.from_user.id if message.from_user else 0
        uname = message.from_user.username if message.from_user else None
        if not access.is_admin(uname):
            return
        val = first_number(message)
        if val is None:
            await cleaner.send_clean(bot, message.chat.id, "Usage : /maxtrades <nombre>")
            return
        autotrader.set_max_trades(int(val))
        await send_auto_menu(message.chat.id, access.get_lang(uid))

    @dp.message(Command("mult"))
    async def on_mult(message: Message):
        uid = message.from_user.id if message.from_user else 0
        uname = message.from_user.username if message.from_user else None
        if not access.is_admin(uname):
            return
        val = first_number(message)
        if val is None:
            await cleaner.send_clean(bot, message.chat.id, "Usage : /mult <multiplicateur>  (ex: 2)")
            return
        autotrader.set_mult(val)
        await send_auto_menu(message.chat.id, access.get_lang(uid))

    async def connect_po(message: Message, raw: str) -> None:
        """Reçoit la clé copiée depuis Safari, se connecte et dit clairement si ça marche."""
        cid = message.chat.id
        lang = access.get_lang(message.from_user.id)
        try:
            await message.delete()   # le message contient ton identifiant de session : on l'efface
        except Exception:
            pass
        raw = raw.strip()
        err = validate_ssid(raw)
        if err:
            await cleaner.send_clean(bot, cid, f"❌ {err}")
            return
        if not PocketOptionWS(ssid=raw).is_demo and not ALLOW_REAL_ACCOUNT:
            await cleaner.send_clean(
                bot, cid,
                tr(lang, "❌ Compte RÉEL refusé. Passe sur le compte démo et copie la clé à nouveau.",
                   "❌ REAL account refused. Switch to the demo account and copy the key again."),
            )
            return
        await cleaner.send_clean(bot, cid, tr(lang, "⏳ Connexion à Pocket Option...", "⏳ Connecting to Pocket Option..."))
        autotrader.po.set_ssid(raw)
        try:
            await autotrader.po.wait_ready(25)
        except POError:
            reason = (
                tr(lang, "clé refusée ou expirée. Recharge la page Pocket Option et copie-la à nouveau.",
                   "key refused or expired. Reload the Pocket Option page and copy it again.")
                if autotrader.po.status == "auth_refused"
                else tr(lang, "Pocket Option ne répond pas au serveur.", "Pocket Option is not answering the server.")
            )
            await cleaner.send_clean(bot, cid, f"❌ {tr(lang, 'Bot non connecté', 'Bot not connected')} : {reason}")
            return
        await bot.send_message(cid, tr(lang, "✅ BOT CONNECTÉ à ton compte démo Pocket Option.",
                                       "✅ BOT CONNECTED to your Pocket Option demo account."))
        await send_auto_menu(cid, lang)

    @dp.message(Command("ssid"))
    async def on_ssid(message: Message):
        parts = (message.text or "").split(None, 1)
        if len(parts) < 2:
            await cleaner.send_clean(bot, message.chat.id, "Colle ici la clé copiée depuis Safari.")
            return
        await connect_po(message, parts[1])

    # La clé collée seule, sans /ssid devant.
    @dp.message(F.text.startswith('42["auth"'))
    async def on_key(message: Message):
        await connect_po(message, message.text)

    @dp.message(F.photo)
    async def on_photo(message: Message):
        uid = message.from_user.id if message.from_user else 0
        uname = message.from_user.username if message.from_user else None
        slot = access.awaiting_photo.pop(uid, None)
        if not slot:
            return
        if not access.is_admin(uname):
            await cleaner.send_clean(bot, message.chat.id, "Commande reservee a l'admin.")
            return
        largest = message.photo[-1]
        store.data["photo_file_ids"][slot] = largest.file_id
        buf = io.BytesIO()
        await bot.download(largest.file_id, destination=buf)
        (ASSETS_DIR / f"{slot}.jpg").write_bytes(buf.getvalue())
        store.save()
        await cleaner.send_clean(bot, message.chat.id, f"✅ Photo '{slot}' enregistree.")

    @dp.message(F.text)
    async def on_text(message: Message):
        uid = message.from_user.id if message.from_user else 0
        uname = message.from_user.username if message.from_user else None
        lang = access.get_lang(uid)
        txt = (message.text or "").strip()

        slot = parse_photo_cmd(txt)
        if slot:
            if not access.is_admin(uname):
                return
            access.awaiting_photo[uid] = slot
            await cleaner.send_clean(bot, message.chat.id, f"📷 Envoie la photo pour '{slot}' maintenant.")
            return

        if uid in access.awaiting_verify:
            access.awaiting_verify.discard(uid)
            access.submit_claim(uid, txt)
            try:
                await bot.send_message(
                    chat_id=uid,
                    text=(
                        f"📩 Demande enregistree pour ID {uid} (ref: {txt}) — 10$ declares via lien partenaire.\n"
                        f"Valide avec : /add {uid}"
                    ),
                )
            except Exception:
                pass
            msg_ok = (
                "✅ Demande envoyee. L'admin verifiera ton compte inscrit via le lien partenaire et les 10$."
                if lang == "fr"
                else "✅ Request sent. Admin will check your partner-link account and the $10 deposit."
            )
            await cleaner.send_clean(bot, message.chat.id, msg_ok, reply_markup=back_home_kb(lang))

    @dp.callback_query(F.data.startswith("lang:"))
    async def cb_lang(callback: CallbackQuery):
        uid = callback.from_user.id
        cid = callback.message.chat.id
        lang = callback.data.split(":", 1)[1]
        access.set_lang(uid, lang)
        await callback.answer()
        photo = await get_slot_photo(bot, "menu")
        await cleaner.send_photo_clean(bot, cid, photo, start_welcome_text(lang), reply_markup=home_kb(lang, access.is_admin(callback.from_user.username)))

    @dp.callback_query(F.data.startswith("go:"))
    async def cb_go(callback: CallbackQuery):
        uid = callback.from_user.id
        uname = callback.from_user.username
        cid = callback.message.chat.id
        lang = access.get_lang(uid)
        dest = callback.data.split(":", 1)[1]
        await callback.answer()

        if dest == "lang":
            await cleaner.send_clean(bot, cid, "🌐 Choisis une langue / Choose a language :", reply_markup=lang_kb())
        elif dest == "home":
            photo = await get_slot_photo(bot, "menu")
            await cleaner.send_photo_clean(bot, cid, photo, start_welcome_text(lang), reply_markup=home_kb(lang, access.is_admin(uname)))
        elif dest == "verify10":
            access.awaiting_verify.add(uid)
            vtxt = (
                f"✅ Verification 10$ & lien partenaire\n\n"
                f"1. Inscris-toi via le lien : {PARTNER_LINK}\n"
                f"2. Code promo : {PROMO_CODE}\n"
                f"3. Assure-toi d'avoir 10$ sur le compte.\n"
                f"Envoie maintenant ton ID/email de compte pour validation."
                if lang == "fr"
                else f"✅ $10 & Partner Link Check\n\n"
                f"1. Register via link: {PARTNER_LINK}\n"
                f"2. Promo code: {PROMO_CODE}\n"
                f"3. Make sure $10 is in the account.\n"
                f"Send your account ID or email now for verification."
            )
            await cleaner.send_clean(bot, cid, vtxt, reply_markup=back_home_kb(lang))
        elif dest == "market":
            if not access.can_generate(uid, uname):
                await cleaner.send_clean(bot, cid, locked_signup_text(lang), reply_markup=back_home_kb(lang))
                return
            prompt = "📊 Choose a market:" if lang == "en" else "📊 Choisis le marche :"
            await cleaner.send_clean(bot, cid, prompt, reply_markup=market_kb(lang))
        elif dest == "account":
            st = access.status_text(uid, uname, lang)
            if lang == "en":
                txt = f"💎 Account\n• ID: {uid}\n• Status: {st}\n• Promo: {PROMO_CODE}\n• Link: {PARTNER_LINK}"
            else:
                txt = f"💎 Mon compte\n• ID : {uid}\n• Statut : {st}\n• Promo : {PROMO_CODE}\n• Lien : {PARTNER_LINK}"
            await cleaner.send_clean(bot, cid, txt, reply_markup=back_home_kb(lang))
        elif dest == "activate":
            await cleaner.send_clean(bot, cid, locked_signup_text(lang), reply_markup=back_home_kb(lang))
        elif dest == "faq":
            utc_now = datetime.datetime.now(datetime.timezone.utc).strftime("%H:%M:%S")
            if lang == "en":
                txt = (
                    "❓ FAQ & Market Guide\n\n"
                    "• Engine mix: 80% technical analysis + 20% random component aligned with market trend.\n"
                    f"• Server time (UTC): {utc_now}\n"
                    "• Risk guide: keep position sizes controlled, avoid chasing losses, and remember no signal is 100% guaranteed."
                )
            else:
                txt = (
                    "❓ FAQ & Guide Marche\n\n"
                    "• Logique : 80% d'analyse technique + 20% de composante aleatoire selon la tendance du marche.\n"
                    f"• Heure de reference (UTC) : {utc_now}\n"
                    "• Repere : garde des mises raisonnables, ne force pas apres une perte, et garde a l'esprit qu'aucun signal n'est garanti a 100%."
                )
            await cleaner.send_clean(bot, cid, txt, reply_markup=back_home_kb(lang))
        elif dest == "support":
            txt = (
                f"🆘 Support\n• Contact direct : @{ADMIN_USERNAME}\n• Lien : {ADMIN_URL}"
                if lang == "fr"
                else f"🆘 Support\n• Direct contact: @{ADMIN_USERNAME}\n• Link: {ADMIN_URL}"
            )
            await cleaner.send_clean(bot, cid, txt, reply_markup=back_home_kb(lang))

    @dp.callback_query(F.data.startswith("cat:"))
    async def cb_cat(callback: CallbackQuery):
        uid = callback.from_user.id
        cid = callback.message.chat.id
        lang = access.get_lang(uid)
        cat = callback.data.split(":", 1)[1]
        await callback.answer()
        label = (
            "OTC Pairs" if (cat == "OTC" and lang == "en")
            else ("Paires OTC" if cat == "OTC" else ("Markets" if lang == "en" else "Marches"))
        )
        txt = f"Select pair ({label}):" if lang == "en" else f"Choisis une paire ({label}) :"
        await cleaner.send_clean(bot, cid, txt, reply_markup=pairs_kb(cat, lang))

    @dp.callback_query(F.data.startswith("pair:"))
    async def cb_pair(callback: CallbackQuery):
        uid = callback.from_user.id
        cid = callback.message.chat.id
        lang = access.get_lang(uid)
        pair = callback.data.split(":", 1)[1]
        await callback.answer()
        txt = f"Pair: {pair}\nChoose timeframe:" if lang == "en" else f"Paire : {pair}\nChoisis le timeframe :"
        await cleaner.send_clean(bot, cid, txt, reply_markup=tf_kb(pair, lang))

    @dp.callback_query(F.data.startswith("gen:"))
    async def cb_gen(callback: CallbackQuery):
        uid = callback.from_user.id
        uname = callback.from_user.username
        cid = callback.message.chat.id
        lang = access.get_lang(uid)

        if not access.can_generate(uid, uname):
            await callback.answer()
            await cleaner.send_clean(bot, cid, locked_signup_text(lang), reply_markup=back_home_kb(lang))
            return

        _, pair, tf = callback.data.split(":", 2)
        access.consume_trial(uid, uname)
        await callback.answer()

        wait_txt = "⏳ Wait for the signal, bro • • •" if lang == "en" else "⏳ Attends le signal, frere • • •"
        msg = await cleaner.send_clean(bot, cid, wait_txt)
        if not msg:
            return
        await asyncio.sleep(0.7)

        scan_txt = f"🔍 Analyzing {pair} [{tf}] • • •" if lang == "en" else f"🔍 Analyse de {pair} [{tf}] • • •"
        msg = await cleaner.edit_clean(bot, cid, msg.message_id, scan_txt)
        if not msg:
            return
        await asyncio.sleep(0.7)

        card = analyzer.analyze(pair, tf, lang)
        badge = "🟢 BUY" if card.action == "BUY" else "🔴 SELL"
        slot = "buy" if card.action == "BUY" else "sell"
        photo = await get_slot_photo(bot, slot)

        if lang == "en":
            final_txt = (
                f"{badge}\n\n"
                f"• Pair: {card.pair}\n"
                f"• Timeframe: {card.tf}\n"
                f"• Probability: {card.prob_pct}%\n"
                f"• Trend: {card.trend_label}\n\n"
                f"⚠️ {card.uncertainty}"
            )
        else:
            final_txt = (
                f"{badge}\n\n"
                f"• Paire : {card.pair}\n"
                f"• Timeframe : {card.tf}\n"
                f"• Probabilite : {card.prob_pct}%\n"
                f"• Tendance : {card.trend_label}\n\n"
                f"⚠️ {card.uncertainty}"
            )

        await cleaner.send_photo_clean(bot, cid, photo, final_txt, reply_markup=result_kb(pair, tf, lang))

        # Auto-trading : le signal de l'admin part directement sur Pocket Option (sans confirmation).
        if autotrader.wants_signal(uname):
            autotrader.spawn(bot, cid, lang, card)

    @dp.callback_query(F.data.startswith("at:"))
    async def cb_auto(callback: CallbackQuery):
        uid = callback.from_user.id
        uname = callback.from_user.username
        lang = access.get_lang(uid)
        if not access.is_admin(uname):
            await callback.answer(tr(lang, "Réservé à l'admin.", "Admin only."), show_alert=True)
            return
        cid = callback.message.chat.id
        parts = callback.data.split(":")
        action = parts[1] if len(parts) > 1 else "menu"
        arg = parts[2] if len(parts) > 2 else ""
        note = ""
        try:
            if action == "toggle":
                autotrader.cfg["chat_id"] = cid
                note = autotrader.set_enabled(not autotrader.cfg["enabled"], lang) or ""
            elif action == "max":
                autotrader.set_max_trades(autotrader.max_trades() + int(arg))
            elif action == "stake":
                autotrader.set_base_stake(float(autotrader.cfg["base_stake"]) + float(arg))
            elif action == "mult":
                autotrader.set_mult(float(autotrader.cfg["mult"]) + float(arg))
            elif action in ("pair", "tf"):
                autotrader.next_choice(action)
            elif action == "mg":
                autotrader.set_martingale(not autotrader.cfg["martingale"])
            elif action == "reset":
                autotrader.new_session()
                note = tr(lang, "Session remise à zéro.", "Session reset.")
        except ValueError:
            note = tr(lang, "Valeur invalide.", "Invalid value.")
        await callback.answer(note, show_alert=bool(note) and action == "toggle")
        if action == "noop":
            return
        await send_auto_menu(cid, lang, callback.message.message_id)

    while True:
        try:
            await dp.start_polling(bot, drop_pending_updates=True)
            break  # arrêt propre (SIGTERM / SIGINT)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            err_msg = str(exc)
            if "Request timeout" in err_msg or "Timeout" in err_msg:
                log.warning("Timeout reseau temporaire, reprise dans 2s...")
                await asyncio.sleep(2)
            else:
                log.warning("Reconnexion polling dans 4s : %s", exc)
                await asyncio.sleep(4)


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
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    log.info("Serveur web démarré sur le port %s", PORT)
    tasks = [
        asyncio.create_task(analyzer.run(), name="analyzer"),
        asyncio.create_task(run_bot(autotrader), name="telegram"),
        asyncio.create_task(po.run_forever(), name="pocketoption"),
        asyncio.create_task(autotrader.run_loop(), name="autoloop"),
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
