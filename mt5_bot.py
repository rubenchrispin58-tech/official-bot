"""
B2K X MT5 : signaux et auto-trading simulé, lancé par main.py dans le même service.

Analyse plusieurs marchés sur de vrais prix (Twelve Data), envoie des signaux avec
entrée, Stop Loss et Take Profit, et les joue sur un COMPTE SIMULÉ interne.
Il ne passe aucun ordre sur MT5. Stratégies, risque et tests : mt5_engine.py.
"""
import asyncio
import json
import logging
import os
import time
from collections import deque
from datetime import datetime, timezone
from typing import Optional

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

import mt5_chart
import mt5_engine as engine
from mt5_engine import MARKETS, MODES, TF_SECONDS, VOTERS, Account, Bar, Config, Indicators
from ui import ChatCleaner

log = logging.getLogger("mt5")


# ───────────────────────────── Configuration ─────────────────────────────
def env_num(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        log.warning("%s invalide, valeur par défaut utilisée : %s", name, default)
        return default


def env_key(name: str) -> str:
    """Une valeur provisoire (REMPLACE...) compte comme vide."""
    value = os.getenv(name, "").strip()
    return "" if "REMPLACE" in value.upper() else value


BOT_TOKEN = env_key("MT5_BOT_TOKEN")
if BOT_TOKEN and BOT_TOKEN == env_key("BOT_TOKEN"):
    log.error("MT5_BOT_TOKEN est le même que BOT_TOKEN : il faut un token différent pour chaque bot.")
    BOT_TOKEN = ""
CHAT_ID = int(os.getenv("ADMIN_ID", "").strip() or 8557941525)
TWELVE_KEY = env_key("TWELVE_DATA_API_KEY")
GEMINI_KEY = env_key("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.6-flash").strip()
CAPITAL = env_num("START_CAPITAL", 30)

TIMEFRAMES = {"5min": "M5", "15min": "M15", "1h": "H1"}
MANAGE_EVERY = 240          # suivi d'une position ouverte, en secondes
DAY_LIMIT = 800             # plan gratuit Twelve Data : 800 demandes par jour, 8 par minute
SCAN_LIMIT = 620            # au-delà, on garde le reste pour la position ouverte et les boutons
SAVE_HEADER = "💾 Sauvegarde du bot. Ne supprime pas et ne détache pas ce message.\n"

bot: Optional[Bot] = None
if BOT_TOKEN:
    try:
        bot = Bot(token=BOT_TOKEN)
    except Exception as exc:
        log.error("MT5_BOT_TOKEN invalide : %s", exc)
dp = Dispatcher()

gemini = None
if GEMINI_KEY:
    try:
        from google import genai

        gemini = genai.Client(api_key=GEMINI_KEY)
    except Exception as exc:
        log.warning("Gemini non initialisé : %s", exc)


async def _banner(_bot, slot: str) -> BufferedInputFile:
    return BufferedInputFile(mt5_chart.banner(slot), filename=f"{slot}.png")


screen = ChatCleaner(_banner)


# ───────────────────────────── Réglages et état ─────────────────────────────
def default_settings() -> dict:
    return {
        "tf": "15min", "mode": "tous", "voters": list(VOTERS), "need": 6,
        "markets": ["XAU/USD", "BTC/USD", "EUR/USD"],
        "auto": False, "alerts": True,
        "risk": 1.0, "rr": 1.5, "sl": 1.5, "max_day": 3,
    }


class State:
    loaded = False                   # on n'écrase jamais une sauvegarde sans l'avoir lue
    cfg = default_settings()
    acc = Account.new(CAPITAL)
    signals: list = []               # derniers signaux : {m, s, e, sl, tp, t, tf, r}  r = "" | W | L
    tally = [0, 0]                   # signaux gagnés, perdus
    save_id: Optional[int] = None
    dirty = False
    done: dict = {}                  # marché -> dernière bougie analysée
    retry: dict = {}                 # marché -> (prochain essai, nombre d'essais)
    next_manage = 0.0
    error = ""


S = State()
lock = asyncio.Lock()                # une seule opération à la fois sur le compte


def risk_config(symbol: str) -> Config:
    m, c = MARKETS[symbol], S.cfg
    return Config(risk_pct=c["risk"], max_trades_day=c["max_day"], atr_sl_mult=c["sl"], risk_reward=c["rr"],
                  max_daily_loss_pct=max(3.0, 3 * c["risk"]), spread=m.spread, all_week=m.all_week)


def need() -> int:
    return min(S.cfg["need"], len(S.cfg["voters"]))


async def load_state() -> None:
    if S.loaded or not bot:
        return
    pinned = (await bot.get_chat(CHAT_ID)).pinned_message
    text = (getattr(pinned, "text", None) or "") if pinned else ""
    author = getattr(pinned, "from_user", None)
    if text.startswith(SAVE_HEADER) and author and author.id == bot.id:
        data = json.loads(text[len(SAVE_HEADER):])
        S.acc = Account.from_dict(data["acc"])
        S.save_id = pinned.message_id
        screen.keep = {pinned.message_id}
        if "cfg" in data:
            S.cfg = {**default_settings(), **data["cfg"]}
            S.signals, S.tally = data.get("signals", []), data.get("tally", [0, 0])
            if data.get("screen"):
                screen.screen[CHAT_ID] = tuple(data["screen"])
        else:                        # sauvegarde de l'ancienne version
            S.cfg["auto"] = bool(data.get("running"))
            if data.get("tf") in TIMEFRAMES:
                S.cfg["tf"] = data["tf"]
        log.info("Sauvegarde relue : solde %.2f", S.acc.balance)
    S.loaded = True


async def save_state() -> None:
    if not bot or not S.loaded:
        return
    data = {"acc": S.acc.to_dict(), "cfg": S.cfg, "signals": S.signals, "tally": S.tally,
            "screen": screen.screen.get(CHAT_ID)}
    text = SAVE_HEADER + json.dumps(data, separators=(",", ":"))
    S.dirty = False
    if S.save_id:
        try:
            await bot.edit_message_text(text, chat_id=CHAT_ID, message_id=S.save_id)
            return
        except Exception as exc:
            if "not modified" in str(exc):
                return
            log.info("Sauvegarde recréée : %s", exc)
    try:
        msg = await bot.send_message(CHAT_ID, text, disable_notification=True)
        S.save_id = msg.message_id
        screen.keep = {msg.message_id}
        await bot.pin_chat_message(CHAT_ID, msg.message_id, disable_notification=True)
    except Exception as exc:
        S.dirty = True
        log.warning("Sauvegarde impossible : %s", exc)


# ───────────────────────────── Prix (Twelve Data) ─────────────────────────────
class Feed:
    """Respecte les limites du plan gratuit : 8 demandes par minute, 800 par jour."""

    def __init__(self):
        self.recent: deque = deque()
        self.day, self.used = "", 0
        self.gate = asyncio.Lock()
        self.cache: dict = {}

    def count(self) -> int:
        today = engine.day_key(int(time.time()))
        if today != self.day:
            self.day, self.used = today, 0
        return self.used

    async def slot(self) -> None:
        async with self.gate:
            if self.count() >= DAY_LIMIT:
                raise RuntimeError("Limite gratuite de Twelve Data atteinte pour aujourd'hui.")
            while True:
                now = time.time()
                while self.recent and now - self.recent[0] > 61:
                    self.recent.popleft()
                if len(self.recent) < 8:
                    break
                await asyncio.sleep(61.5 - (now - self.recent[0]))
            self.recent.append(time.time())
            self.used += 1

    async def get(self, path: str, params: dict) -> dict:
        if not TWELVE_KEY:
            raise RuntimeError("Clé Twelve Data manquante : remplace TWELVE_DATA_API_KEY dans Render.")
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
            async with session.get(f"https://api.twelvedata.com/{path}", params={**params, "apikey": TWELVE_KEY}) as resp:
                data = await resp.json(content_type=None)
        if not isinstance(data, dict) or data.get("status") == "error" or data.get("code", 200) != 200:
            code = data.get("code") if isinstance(data, dict) else None
            raise RuntimeError({
                401: "Clé Twelve Data refusée : vérifie TWELVE_DATA_API_KEY dans Render.",
                429: "Trop de demandes à Twelve Data. Réessaie dans une minute.",
            }.get(code, f"Twelve Data ne répond pas correctement (code {code})."))
        return data

    async def bars(self, symbol: str, tf: str, size: int) -> list:
        """Bougies de la plus ancienne à la plus récente ; la dernière peut être en formation."""
        key = (symbol, tf, size)
        hit = self.cache.get(key)
        if hit and time.time() - hit[0] < 20:
            return hit[1]
        if TWELVE_KEY:
            await self.slot()
        data = await self.get("time_series", {
            "symbol": symbol, "interval": tf, "outputsize": str(min(max(size, 1), 5000)),
            "order": "ASC", "timezone": "UTC"})
        out = []
        for v in data.get("values") or []:
            t = datetime.strptime(v["datetime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            out.append(Bar(int(t.timestamp()), *(float(v[k]) for k in ("open", "high", "low", "close"))))
        if not out:
            raise RuntimeError(f"Aucun prix reçu pour {symbol}.")
        self.cache = {k: v for k, v in self.cache.items() if time.time() - v[0] < 20}
        self.cache[key] = (time.time(), out)
        return out


feed = Feed()


def closed_only(bars: list, tf: str, now: float) -> list:
    return [b for b in bars if b.t + TF_SECONDS[tf] <= now]


async def check_keys() -> None:
    """Au démarrage, écrit dans les logs si chaque clé marche."""
    try:
        usage = await feed.get("api_usage", {})
        feed.count()
        feed.used = int(usage.get("daily_usage") or 0)
        log.info("Clé Twelve Data OK (%s demandes utilisées aujourd'hui)", feed.used)
    except Exception as exc:
        log.warning("Clé Twelve Data : %s", exc)
    if not gemini:
        log.warning("Clé Gemini manquante")
        return
    try:
        await asyncio.to_thread(gemini.models.get, model=GEMINI_MODEL)
        log.info("Clé Gemini OK")
    except Exception as exc:
        log.warning("Clé Gemini refusée : %s", type(exc).__name__)


# ───────────────────────────── Textes ─────────────────────────────
def money(x: float) -> str:
    return f"{x:+.2f} $"


def px(symbol: str, x: float) -> str:
    return f"{x:.{MARKETS[symbol].digits}f}"


def side_txt(side: int) -> str:
    return "🟢 ACHAT" if side == 1 else "🔴 VENTE"


def name(symbol: str) -> str:
    return f"{MARKETS[symbol].icon} {symbol}"


def mode_txt() -> str:
    c = S.cfg
    return f"{MODES[c['mode']]} ({need()}/{len(c['voters'])})" if c["mode"] == "tous" else MODES[c["mode"]]


def home_text() -> str:
    a, c = S.acc, S.cfg
    lines = [
        "B2K X MT5", "",
        f"💰 Solde simulé : {a.balance:.2f} $ ({money(a.balance - a.start)})",
        f"🤖 Auto-trading : {'🟢 actif' if c['auto'] else '⏹ arrêté'}",
        f"🔔 Alertes : {'🟢 actives' if c['alerts'] else '⏹ coupées'}",
        "",
        f"💱 {', '.join(c['markets']) or 'aucun marché choisi'}",
        f"⏱ {TIMEFRAMES[c['tf']]}",
        f"🧠 {mode_txt()}",
    ]
    if a.pos:
        p = a.pos
        lines += ["", f"📌 {side_txt(p.side)} {p.market} à {px(p.market, p.entry)}",
                  f"SL {px(p.market, p.sl)}  |  TP {px(p.market, p.tp)}"]
    problem = "Clé Twelve Data manquante : remplace TWELVE_DATA_API_KEY dans Render." if not TWELVE_KEY else S.error
    if not problem and feed.count() >= SCAN_LIMIT:
        problem = "Quota gratuit de prix presque épuisé : les alertes reprennent à 19h (minuit UTC)."
    if problem:
        lines += ["", f"⚠️ {problem}"]
    return "\n".join(lines)


def results_text() -> str:
    a, (w, l) = S.acc, S.tally
    lines = ["📈 Résultats du compte simulé", ""]
    if a.trades:
        lines += [
            f"Trades : {a.trades}, dont {a.wins} gagnés ({a.wins / a.trades * 100:.0f} %)",
            f"Gain net : {money(a.balance - a.start)}",
            f"Pire baisse : {a.max_dd:.1f} %", "",
        ]
        for row in reversed(a.history[-5:]):
            ts, side, _, pnl = row[:4]
            when = datetime.fromtimestamp(ts, timezone.utc).strftime("%d/%m")
            lines.append(f"{'✅' if pnl > 0 else '❌'} {when} {row[4] if len(row) > 4 else 'XAU/USD'} {money(pnl)}")
    else:
        lines.append("Aucun trade terminé pour l'instant.")
    lines += ["", f"🔔 Signaux envoyés : {w} gagnés, {l} perdus"]
    for g in reversed(S.signals[-5:]):
        mark = {"W": "✅", "L": "❌"}.get(g["r"], "⏳")
        lines.append(f"{mark} {side_txt(g['s'])} {g['m']} à {px(g['m'], g['e'])}")
    if a.trades + w + l < 30:
        lines += ["", "Moins de 30 résultats : trop tôt pour juger."]
    return "\n".join(lines)


HELP = (
    "❓ Comment ça marche\n\n"
    "⚡ Signal : analyse un marché tout de suite, avec le graphique.\n"
    "🔔 Alertes : le bot t'écrit quand un signal apparaît.\n"
    "🤖 Auto : il joue les signaux sur un compte SIMULÉ. Il ne touche pas à ton MT5.\n"
    "🧪 Comparer : rejoue les 4 stratégies sur les prix passés.\n\n"
    "Pour suivre un signal, recopie l'entrée, le SL et le TP dans MT5, en démo d'abord. "
    "Vérifie la mise : avec 30 $, même 0,01 lot peut risquer une grosse part du solde.\n\n"
    "📷 Envoie une capture de graphique pour avoir l'avis de l'IA.\n\n"
    "Aucune stratégie ne gagne à tous les coups."
)


# ───────────────────────────── Claviers ─────────────────────────────
def b(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def kb(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[list(r) for r in rows if r])


HOME = b("🏠 Menu", "go:home")


def tick_mark(on: bool, text: str) -> str:
    return ("✅ " if on else "") + text


def pairs_of(items: list) -> list:
    return [items[i:i + 2] for i in range(0, len(items), 2)]


def home_kb() -> InlineKeyboardMarkup:
    c = S.cfg
    return kb(
        [b("⚡ Obtenir un signal", "go:signal")],
        [b("⏹ Arrêter l'auto" if c["auto"] else "🤖 Lancer l'auto", "do:auto"),
         b("🔕 Couper les alertes" if c["alerts"] else "🔔 Activer les alertes", "do:alerts")],
        [b("✋ Fermer la position", "do:close")] if S.acc.pos else [],
        [b("📈 Résultats", "go:stats"), b("🧪 Comparer", "go:test")],
        [b("⚙️ Réglages", "go:set"), b("❓ Aide", "go:help")],
    )


def signal_kb() -> InlineKeyboardMarkup:
    return kb(*pairs_of([b(name(m), f"sig:{m}") for m in MARKETS]), tf_row("tfs"), [HOME])


def tf_row(prefix: str, extra: str = "") -> list:
    return [b(tick_mark(S.cfg["tf"] == code, label), f"{prefix}:{code}{extra}") for code, label in TIMEFRAMES.items()]


def analysis_kb(symbol: str) -> InlineKeyboardMarkup:
    return kb(tf_row("tfa", f":{symbol}"), [b("🔁 Actualiser", f"sig:{symbol}"), b("💱 Autre marché", "go:signal")], [HOME])


def settings_kb() -> InlineKeyboardMarkup:
    c = S.cfg
    step = lambda label, key: [b("➖", f"set:{key}:-"), b(label, "noop"), b("➕", f"set:{key}:+")]
    return kb(
        *pairs_of([b(tick_mark(m in c["markets"], name(m)), f"mk:{m}") for m in MARKETS]),
        tf_row("tf"),
        [b(f"🧠 {mode_txt()}", "go:mode")],
        step(f"Risque {c['risk']:g} %", "risk"),
        step(f"Gain visé x{c['rr']:g}", "rr"),
        step(f"Stop {c['sl']:g} x ATR", "sl"),
        step(f"{c['max_day']} trades par jour", "max_day"),
        [b("🧹 Remettre le compte à zéro", "go:reset")],
        [HOME],
    )


def mode_kb() -> InlineKeyboardMarkup:
    c = S.cfg
    rows = [[b(tick_mark(c["mode"] == k, v), f"mode:{k}")] for k, v in MODES.items()]
    if c["mode"] == "tous":
        rows += pairs_of([b(("🟢 " if k in c["voters"] else "⚪ ") + v, f"vote:{k}") for k, v in VOTERS.items()])
        rows.append([b("➖", "set:need:-"), b(f"Accord : {need()} sur {len(c['voters'])}", "noop"), b("➕", "set:need:+")])
    return kb(*rows, [b("⬅️ Réglages", "go:set"), HOME])


MODE_TEXT = (
    "🧠 Stratégie\n\n"
    "Tous les indicateurs : chacun vote achat, vente ou neutre. Le signal part quand assez de votes sont d'accord.\n"
    "MACD : croisement dans le sens de la tendance.\n"
    "RSI : reprise dans le sens de la tendance.\n"
    "Cassure : sortie des 20 dernières bougies.\n\n"
    "Plus l'accord demandé est haut, moins il y a de signaux. Utilise 🧪 Comparer avant de changer."
)
LIMITS = {   # réglage -> (min, max, pas)
    "risk": (0.5, 3.0, 0.5), "rr": (1.0, 3.0, 0.5), "sl": (1.0, 3.0, 0.5), "max_day": (1, 10, 1), "need": (3, 8, 1),
}


# ───────────────────────────── Analyse ─────────────────────────────
class View:
    """Lecture d'un marché à un instant donné."""

    def __init__(self, symbol: str, tf: str, raw: list, now: float):
        bars = closed_only(raw, tf, now)
        if len(bars) < 215:
            raise RuntimeError(f"Pas assez de bougies pour {symbol}.")
        self.symbol, self.tf, self.bars = symbol, tf, bars
        self.ind, self.i = Indicators(bars), len(bars) - 1
        c = S.cfg
        self.side = self.ind.signal(self.i, c["mode"], c["voters"], need())
        self.votes = self.ind.votes(self.i)
        self.bid = raw[-1].c
        self.last_t = bars[-1].t
        self.late = self.last_t < int(now // TF_SECONDS[tf]) * TF_SECONDS[tf] - TF_SECONDS[tf]
        cfg = risk_config(symbol)
        self.dist = self.ind.atr[self.i] * cfg.atr_sl_mult
        self.small = self.dist < cfg.spread * cfg.min_sl_spreads
        self.entry = self.bid + (cfg.spread if self.side == 1 else 0)
        self.sl = self.entry - self.side * self.dist
        self.tp = self.entry + self.side * self.dist * cfg.risk_reward

    @property
    def valid(self) -> bool:
        return bool(self.side) and not self.small and not self.late

    def image(self) -> bytes:
        return mt5_chart.chart(self.ind, f"{self.symbol}  {TIMEFRAMES[self.tf]}", MARKETS[self.symbol].digits,
                               self.side if self.valid else 0, self.entry, self.sl, self.tp)

    def text(self, note: str = "") -> str:
        c, m = S.cfg, MARKETS[self.symbol]
        buy, sell = self.ind.tally(self.i, c["voters"])
        lines = [f"{name(self.symbol)}  {TIMEFRAMES[self.tf]}", ""]
        if self.valid:
            lines += [
                side_txt(self.side), "",
                f"🎯 Entrée : {px(self.symbol, self.entry)}",
                f"🛑 Stop Loss : {px(self.symbol, self.sl)}",
                f"✅ Take Profit : {px(self.symbol, self.tp)}", "",
                f"0,01 lot standard : risque {self.dist * m.lot_units:.2f} $, gain {self.dist * c['rr'] * m.lot_units:.2f} $",
            ]
        elif self.late:
            lines.append("💤 Marché fermé, ou prix en retard. Pas de signal.")
        elif self.side:
            lines.append("⏸ Signal ignoré : le mouvement est trop petit, le spread mangerait le gain.")
        elif c["mode"] == "tous" and max(buy, sell) >= need() and min(buy, sell) <= 1:
            lines.append(f"⏳ Accord {'achat' if buy > sell else 'vente'} déjà commencé. N'entre pas en retard, attends le prochain.")
        else:
            lines.append("⏸ Pas d'entrée maintenant.")
        icon = {1: "🟢", -1: "🔴", 0: "⚪"}
        lines += ["", f"Votes : {buy} achat, {sell} vente"]
        shown = [f"{icon[self.votes[k]]} {v}" for k, v in VOTERS.items() if k in c["voters"]]
        lines += ["   ".join(shown[i:i + 2]) for i in range(0, len(shown), 2)]
        lines += ["", f"Prix {px(self.symbol, self.bid)}, RSI {self.ind.rsi[self.i]:.0f}, ADX {self.ind.adx[self.i]:.0f}"]
        if note:
            lines += ["", note]
        return "\n".join(lines)


async def look(symbol: str, tf: str) -> View:
    raw = await feed.bars(symbol, tf, 400)
    return await asyncio.to_thread(View, symbol, tf, raw, time.time())


# ───────────────────────────── Trading simulé et alertes ─────────────────────────────
def settle_signals(symbol: str, tf: str, bars: list) -> None:
    """Regarde si les signaux envoyés ont touché leur TP ou leur SL depuis."""
    spread = MARKETS[symbol].spread
    for g in S.signals:
        if g["r"] or g["m"] != symbol or g["tf"] != tf:
            continue
        ghost = engine.Position(g["s"], g["e"], g["sl"], g["tp"], 1, 1, g["t"], g["t"], tf, "")
        for bar in bars:
            if bar.t < g["t"]:
                continue
            out = engine.exit_price(ghost, bar, spread)
            if out is not None:
                g["r"] = "W" if g["s"] * (out - g["e"]) > 0 else "L"
                S.tally[g["r"] == "L"] += 1
                S.dirty = True
                break


async def finish_trade(price: float, ts: int, reason: str) -> None:
    p = S.acc.pos
    pnl, r = S.acc.close(price, ts)
    text = (
        f"{'✅ GAGNÉ' if pnl > 0 else '❌ PERDU'} {money(pnl)}\n\n"
        f"{name(p.market)}, {side_txt(p.side)}\n{reason} à {px(p.market, price)}\n\n"
        f"💰 Solde simulé : {S.acc.balance:.2f} $"
    )
    await screen.show(bot, CHAT_ID, text, kb([b("📈 Résultats", "go:stats"), HOME]), slot="auto", view="alert", fresh=True)
    await save_state()


async def manage_position(now: float) -> Optional[float]:
    """Rejoue chaque minute fermée depuis la dernière vérification. Retourne le dernier prix."""
    p = S.acc.pos
    raw = await feed.bars(p.market, "1min", int((now - p.managed) // 60) + 3)
    for bar in closed_only(raw, "1min", now):
        if bar.t <= p.managed:
            continue
        out = engine.exit_price(p, bar, MARKETS[p.market].spread)
        if out is not None:
            await finish_trade(out, bar.t + 59, "Take Profit" if p.side * (out - p.entry) > 0 else "Stop Loss")
            return None
        p.managed = bar.t
    S.dirty = True
    return raw[-1].c


async def scan(symbol: str, now: float) -> bool:
    """Analyse la dernière bougie fermée. Retourne False si elle n'est pas encore disponible."""
    v = await look(symbol, S.cfg["tf"])
    if v.late:
        return False
    settle_signals(symbol, v.tf, v.bars)
    if not v.valid:
        return True
    ts = int(now)
    S.signals = (S.signals + [{
        "m": symbol, "s": v.side, "e": round(v.entry, 6), "sl": round(v.sl, 6), "tp": round(v.tp, 6),
        "t": v.last_t + TF_SECONDS[v.tf], "tf": v.tf, "r": ""}])[-12:]
    note = ""
    if S.cfg["auto"]:
        cfg = risk_config(symbol)
        reason = S.acc.blocked(ts, cfg)
        if reason:
            note = f"🤖 Pas joué : {reason}."
        elif S.acc.open(v.side, v.bid, v.ind.atr[v.i], ts, v.tf, S.cfg["mode"], cfg, symbol):
            note = f"🤖 Joué sur le compte simulé, risque {S.acc.pos.risk:.2f} $."
            S.next_manage = now + MANAGE_EVERY
    if S.cfg["alerts"] or note.startswith("🤖 Joué"):
        image = await asyncio.to_thread(v.image)
        await screen.show(bot, CHAT_ID, "🔔 NOUVEAU SIGNAL\n\n" + v.text(note), analysis_kb(symbol),
                          view="alert", fresh=True, image=image)
    await save_state()
    return True


async def tick(now: float) -> None:
    """Appelé toutes les 15 s ; ne demande des prix que lorsque c'est utile."""
    if S.acc.pos and now >= S.next_manage:           # suivi même quand l'auto est arrêté
        S.next_manage = now + MANAGE_EVERY
        await manage_position(now)
    c = S.cfg
    if not (c["auto"] or c["alerts"]) or feed.count() >= SCAN_LIMIT:
        return
    step = TF_SECONDS[c["tf"]]
    bar = int(now // step) * step - step
    if now < bar + step + 10:
        return
    for symbol in list(c["markets"]):
        when, tries = S.retry.get(symbol, (0.0, 0))
        if S.done.get(symbol) == bar or now < when:
            continue
        if not engine.in_session(int(now), risk_config(symbol)):
            S.done[symbol] = bar
            continue
        S.retry[symbol] = (now + 30, tries + 1)
        ok = await scan(symbol, now)
        if ok or tries >= 2:                         # après 3 essais on attend la bougie suivante
            S.done[symbol] = bar
            S.retry.pop(symbol, None)


async def trading_loop() -> None:
    while True:
        try:
            async with lock:
                await load_state()
                if S.loaded and TWELVE_KEY:
                    await tick(time.time())
                    S.error = ""
                if S.dirty:
                    await save_state()
        except Exception as exc:
            log.warning("Boucle de trading : %s", exc)
            S.error = str(exc)[:160]
        await asyncio.sleep(15)


# ───────────────────────────── Comparaison des stratégies ─────────────────────────────
async def compare(symbol: str) -> str:
    c, tf = S.cfg, S.cfg["tf"]
    bars = closed_only(await feed.bars(symbol, tf, 5000), tf, time.time())
    if len(bars) < 400:
        raise RuntimeError("Pas assez d'historique.")

    def run() -> list:
        ind, cfg = Indicators(bars), risk_config(symbol)
        return [engine.backtest(bars, tf, m, cfg, 1000.0, c["voters"], need(), ind) for m in MODES]

    rows = await asyncio.to_thread(run)
    day = lambda ts: datetime.fromtimestamp(ts, timezone.utc).strftime("%d/%m/%y")
    lines = [f"🧪 {name(symbol)} {TIMEFRAMES[tf]}", f"Du {day(bars[0].t)} au {day(bars[-1].t)}, spread compris"]
    solid = []
    for r in rows:
        good = r["trades"] >= 30 and r["half1"] > 0 and r["half2"] > 0
        if good:
            solid.append(r)
        icon = "⚪" if r["trades"] < 30 else "🟢" if good else "🟡" if r["net"] > 0 else "🔴"
        lines += ["", f"{icon} {MODES[r['mode']]}"]
        lines.append(f"{r['trades']} trades, {r['winrate']:.0f} % gagnés, {r['net'] / 10:+.1f} %, pire baisse {r['max_dd']:.0f} %"
                     if r["trades"] else "Aucun trade")
    lines.append("")
    if solid:
        best = max(solid, key=lambda r: r["net"])
        lines.append(f"La plus régulière ici : {MODES[best['mode']]}. Le passé ne garantit pas la suite.")
    else:
        lines.append("Aucune n'est gagnante sur les deux moitiés de la période. Ne mise pas d'argent réel.")
    lines.append(f"\n🟢 gagnante sur les deux moitiés, 🟡 sur le total, 🔴 perdante, ⚪ moins de 30 trades. Gain visé x{c['rr']:g}.")
    return "\n".join(lines)


# ───────────────────────────── Avis de l'IA sur une capture ─────────────────────────────
VISION_PROMPT = (
    "Voici une capture d'un graphique de trading. Réponds en français, en texte simple, 700 caractères maximum :\n"
    "Tendance :\nZones visibles (supports, résistances) :\nLecture : achat, vente ou attendre\n"
    "Ce qui invaliderait cette lecture :\nConfiance : faible, moyenne ou haute\n"
    "N'écris que des prix lisibles sur l'image. Si le graphique est illisible, dis-le."
)


async def read_chart(image: bytes) -> str:
    if not gemini:
        return "⚠️ Clé Gemini manquante : remplace GEMINI_API_KEY dans Render."
    from google.genai import types

    part = types.Part.from_bytes(data=image, mime_type="image/jpeg")
    resp = await asyncio.to_thread(gemini.models.generate_content, model=GEMINI_MODEL, contents=[VISION_PROMPT, part])
    return (resp.text or "").strip()[:850] or "L'IA n'a pas pu lire l'image."


# ───────────────────────────── Telegram ─────────────────────────────
async def show_home(fresh: bool = False) -> None:
    await screen.show(bot, CHAT_ID, home_text(), home_kb(), slot="menu", fresh=fresh)


async def show_page(page: str) -> None:
    if page == "signal":
        await screen.show(bot, CHAT_ID, "⚡ Choisis un marché", signal_kb(), slot="signal")
    elif page == "stats":
        await screen.show(bot, CHAT_ID, results_text(), kb([HOME]), slot="stats")
    elif page == "test":
        rows = pairs_of([b(name(m), f"test:{m}") for m in MARKETS])
        await screen.show(bot, CHAT_ID, "🧪 Comparer les 4 stratégies sur les prix passés\n\nChoisis un marché et une unité de temps.",
                          kb(*rows, tf_row("tft"), [HOME]), slot="test")
    elif page == "set":
        await screen.show(bot, CHAT_ID, "⚙️ Réglages\n\nMarchés surveillés, unité de temps, stratégie et risque. "
                          "Le bot suit les marchés cochés pour les alertes et l'auto.", settings_kb(), slot="set")
    elif page == "mode":
        await screen.show(bot, CHAT_ID, MODE_TEXT, mode_kb(), slot="set")
    elif page == "help":
        await screen.show(bot, CHAT_ID, HELP, kb([HOME]), slot="menu")
    elif page == "reset":
        await screen.show(bot, CHAT_ID, f"🧹 Remettre le solde à {CAPITAL:.0f} $ et effacer les résultats ?",
                          kb([b("Oui, tout effacer", "do:reset"), b("Non", "go:set")]), slot="set")
    else:
        await show_home()


async def show_analysis(symbol: str) -> None:
    await screen.show(bot, CHAT_ID, f"🔎 Analyse de {symbol}...", slot="signal")
    try:
        v = await look(symbol, S.cfg["tf"])
        image = await asyncio.to_thread(v.image)
        await screen.show(bot, CHAT_ID, v.text(), analysis_kb(symbol), image=image)
    except Exception as exc:
        log.warning("Analyse %s : %s", symbol, exc)
        await screen.show(bot, CHAT_ID, f"⚠️ {exc}"[:500], analysis_kb(symbol), slot="signal")


def set_tf(code: str) -> None:
    if code in TIMEFRAMES and code != S.cfg["tf"]:
        S.cfg["tf"] = code
        S.done, S.retry, S.dirty = {}, {}, True


async def guard_message(handler, event: Message, data):
    """Bot privé ; chaque message reçu est effacé une fois traité."""
    if event.chat.id != CHAT_ID:
        await event.answer("🔒 Ce bot est privé.")
        return
    try:
        if not S.loaded:
            async with lock:
                await load_state()
        await handler(event, data)
    finally:
        try:
            await event.delete()
        except Exception:
            pass


async def guard_button(handler, event: CallbackQuery, data):
    if not event.message or event.message.chat.id != CHAT_ID:
        await event.answer("Bot privé")
        return
    if not S.loaded:
        async with lock:
            await load_state()
    mid, cur = event.message.message_id, screen.screen.get(CHAT_ID)
    if not cur or cur[0] != mid:       # après un redémarrage, l'écran est celui sur lequel on appuie
        screen.screen[CHAT_ID] = (mid, "")
        if cur:
            try:
                await bot.delete_message(CHAT_ID, cur[0])
            except Exception:
                pass
    await handler(event, data)


dp.message.outer_middleware(guard_message)
dp.callback_query.outer_middleware(guard_button)


@dp.message(CommandStart())
@dp.message(Command("clean"))
async def on_start(message: Message):
    await screen.sweep(bot, CHAT_ID, message.message_id)
    await show_home()


@dp.message(Command("signal"))
async def on_signal(message: Message):
    await show_page("signal")


@dp.message(Command("reglages"))
async def on_settings(message: Message):
    await show_page("set")


@dp.message(Command("resultats"))
async def on_results(message: Message):
    await show_page("stats")


@dp.message(F.photo)
async def on_photo(message: Message):
    await screen.show(bot, CHAT_ID, "🔎 L'IA regarde ton graphique...", slot="signal")
    try:
        buf = await bot.download(message.photo[-1])
        text = await read_chart(buf.read())
    except Exception as exc:
        log.warning("Lecture de capture : %s", type(exc).__name__)
        text = "⚠️ L'IA n'a pas répondu. Réessaie dans une minute."
    await screen.show(bot, CHAT_ID, f"📷 Avis de l'IA\n\n{text}\n\nSimple avis visuel, pas un signal du bot.", kb([HOME]), slot="signal")


@dp.callback_query(F.data.startswith("noop"))
async def on_noop(cb: CallbackQuery):
    await cb.answer()


@dp.callback_query(F.data.startswith("go:"))
async def on_go(cb: CallbackQuery):
    await cb.answer()
    await show_page(cb.data.split(":", 1)[1])


@dp.callback_query(F.data.startswith("sig:"))
async def on_sig(cb: CallbackQuery):
    await cb.answer()
    symbol = cb.data.split(":", 1)[1]
    if symbol in MARKETS:
        await show_analysis(symbol)


@dp.callback_query(F.data.startswith("tf"))
async def on_tf(cb: CallbackQuery):
    """tf : réglages, tfs : choix du marché, tft : comparaison, tfa : analyse en cours."""
    await cb.answer()
    kind, code, symbol = (cb.data + "::").split(":")[:3]
    set_tf(code)
    if kind == "tfa" and symbol in MARKETS:
        await show_analysis(symbol)
    else:
        await show_page({"tfs": "signal", "tft": "test"}.get(kind, "set"))


@dp.callback_query(F.data.startswith("mk:"))
async def on_market(cb: CallbackQuery):
    symbol, chosen = cb.data.split(":", 1)[1], S.cfg["markets"]
    if symbol in chosen and len(chosen) == 1:
        return await cb.answer("Garde au moins un marché.", show_alert=True)
    await cb.answer()
    S.cfg["markets"] = [m for m in MARKETS if (m in chosen) != (m == symbol)]
    S.dirty = True
    await show_page("set")


@dp.callback_query(F.data.startswith("mode:"))
async def on_mode(cb: CallbackQuery):
    await cb.answer()
    mode = cb.data.split(":", 1)[1]
    if mode in MODES:
        S.cfg["mode"], S.dirty = mode, True
    await show_page("mode")


@dp.callback_query(F.data.startswith("vote:"))
async def on_vote(cb: CallbackQuery):
    key, chosen = cb.data.split(":", 1)[1], S.cfg["voters"]
    if key in chosen and len(chosen) <= 3:
        return await cb.answer("Garde au moins 3 indicateurs.", show_alert=True)
    await cb.answer()
    S.cfg["voters"] = [k for k in VOTERS if (k in chosen) != (k == key)]
    S.cfg["need"], S.dirty = need(), True
    await show_page("mode")


@dp.callback_query(F.data.startswith("set:"))
async def on_set(cb: CallbackQuery):
    await cb.answer()
    _, key, sign = cb.data.split(":")
    if key in LIMITS:
        lo, hi, step = LIMITS[key]
        if key == "need":
            hi = len(S.cfg["voters"])
        S.cfg[key] = max(lo, min(hi, S.cfg[key] + (step if sign == "+" else -step)))
        S.dirty = True
    await show_page("mode" if key == "need" else "set")


@dp.callback_query(F.data.startswith("test:"))
async def on_test(cb: CallbackQuery):
    await cb.answer()
    symbol = cb.data.split(":", 1)[1]
    if symbol not in MARKETS:
        return
    await screen.show(bot, CHAT_ID, f"🧪 Test de {symbol} sur les prix passés...", slot="test")
    try:
        text = await compare(symbol)
    except Exception as exc:
        log.warning("Comparaison %s : %s", symbol, exc)
        text = f"⚠️ {exc}"[:500]
    await screen.show(bot, CHAT_ID, text, kb([b("💱 Autre marché", "go:test"), b("🧠 Stratégie", "go:mode")], [HOME]), slot="test")


@dp.callback_query(F.data.startswith("do:"))
async def on_action(cb: CallbackQuery):
    action, note = cb.data.split(":", 1)[1], None
    if action == "auto":
        S.cfg["auto"] = not S.cfg["auto"]
        note = "Auto lancé sur le compte simulé." if S.cfg["auto"] else "Auto arrêté."
    elif action == "alerts":
        S.cfg["alerts"] = not S.cfg["alerts"]
    await cb.answer(note)
    S.dirty = True
    if action == "reset":
        async with lock:
            S.acc, S.signals, S.tally = Account.new(CAPITAL), [], [0, 0]
    elif action == "close":
        try:
            async with lock:
                if S.acc.pos:
                    price = await manage_position(time.time())
                    p = S.acc.pos
                    if p and price is not None:
                        await finish_trade(price + (0 if p.side == 1 else MARKETS[p.market].spread), int(time.time()), "Fermée à la main")
            return
        except Exception as exc:
            S.error = str(exc)[:160]
    await show_home()


# ───────────────────────────── Lancement (appelé par main.py) ─────────────────────────────
async def set_commands() -> None:
    try:
        await bot.set_my_commands([
            BotCommand(command="start", description="Menu"),
            BotCommand(command="signal", description="Obtenir un signal"),
            BotCommand(command="resultats", description="Résultats"),
            BotCommand(command="reglages", description="Réglages"),
            BotCommand(command="clean", description="Effacer les anciens messages"),
        ])
    except Exception as exc:
        log.info("Commandes non enregistrées : %s", exc)


async def run() -> None:
    """Tourne à côté du bot Pocket Option, dans le même service. Une panne ici ne l'arrête pas."""
    if not bot:
        log.warning("Bot MT5 en attente : mets MT5_BOT_TOKEN dans Render.")
        await asyncio.Event().wait()
    tasks = [asyncio.create_task(f()) for f in (check_keys, set_commands, trading_loop)]
    try:
        while True:
            try:
                # Les signaux d'arrêt sont gérés par le bot Pocket Option, pour tout le service.
                await dp.start_polling(bot, handle_signals=False, close_bot_session=False)
            except Exception as exc:
                log.warning("Telegram (bot MT5) déconnecté, nouvel essai dans 10 s : %s", exc)
            await asyncio.sleep(10)
    finally:
        for t in tasks:
            t.cancel()
        if S.dirty:
            await save_state()
        await bot.session.close()
