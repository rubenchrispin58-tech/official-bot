"""
B2K X MT5 - bot Telegram, lance par main.py
-------------------------------------------
Trade tout seul sur un COMPTE SIMULE interne, avec les vrais prix (Twelve Data) :
il ouvre, surveille et ferme les positions sans intervention.
Il ne touche a aucun argent reel et ne passe aucun ordre sur MT5.
La strategie, le risque et le backtest sont dans mt5_engine.py.
"""

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Optional

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import mt5_engine as engine
from mt5_engine import Account, Bar, Config, Indicators, MODES, TF_SECONDS

log = logging.getLogger("autotrader")


# ───────────────────────────── Configuration ─────────────────────────────
def env_num(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        log.warning("%s invalide, valeur par defaut utilisee : %s", name, default)
        return default


def env_key(name: str) -> str:
    """Une valeur provisoire (REMPLACE...) compte comme vide."""
    value = os.getenv(name, "").strip()
    return "" if "REMPLACE" in value.upper() else value


BOT_TOKEN = env_key("MT5_BOT_TOKEN")
if BOT_TOKEN and BOT_TOKEN == env_key("BOT_TOKEN"):
    log.error("MT5_BOT_TOKEN est le meme que BOT_TOKEN : il faut un token different pour chaque bot.")
    BOT_TOKEN = ""
ALLOWED_CHAT_ID = os.getenv("ALLOWED_CHAT_ID", "").strip() or os.getenv("ADMIN_ID", "").strip() or "8557941525"
TWELVE_DATA_API_KEY = env_key("TWELVE_DATA_API_KEY")
GEMINI_API_KEY = env_key("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.6-flash").strip()

SYMBOL = os.getenv("SIGNAL_SYMBOL", "XAU/USD").strip()
CAPITAL = env_num("START_CAPITAL", 30)
CFG = Config(
    risk_pct=env_num("RISK_PCT", 1.0),
    max_daily_loss_pct=env_num("MAX_DAILY_LOSS_PCT", 3.0),
    max_trades_day=int(env_num("MAX_TRADES_DAY", 3)),
    spread=env_num("SPREAD", 0.30),
)

TIMEFRAMES = [("M1", "1min"), ("M5", "5min"), ("M15", "15min"), ("H1", "1h")]
TF_LABEL = {code: label for label, code in TIMEFRAMES}
AUTO_TFS = {"5min", "15min", "1h"}      # M1 : trop de requetes, et le spread mange le gain
MANAGE_EVERY = 180                      # suivi d'une position ouverte (reste sous 800 requetes/jour)
SAVE_HEADER = "💾 Sauvegarde du bot. Ne supprime pas et ne détache pas ce message.\n"

bot: Optional[Bot] = None
if BOT_TOKEN:
    try:
        bot = Bot(token=BOT_TOKEN)
    except Exception as exc:
        log.error("MT5_BOT_TOKEN invalide : %s", exc)
dp = Dispatcher()

gemini = None
if GEMINI_API_KEY:
    try:
        from google import genai

        gemini = genai.Client(api_key=GEMINI_API_KEY)
    except Exception as exc:
        log.warning("Gemini non initialise : %s", exc)


# ───────────────────────────── Etat ─────────────────────────────
class State:
    chat_id: Optional[int] = int(ALLOWED_CHAT_ID) if ALLOWED_CHAT_ID.lstrip("-").isdigit() else None
    loaded = False          # la sauvegarde a ete relue (on n'ecrase jamais sans l'avoir lue)
    running = False
    tf = "15min"
    mode = "strict"
    acc = Account.new(CAPITAL)
    save_msg_id: Optional[int] = None
    done_bar = 0            # derniere bougie deja analysee
    tries = 0
    next_try = 0.0
    last_info = "Pas encore d'analyse."
    last_error = ""


S = State()
lock = asyncio.Lock()       # une seule operation a la fois sur le compte


async def load_state() -> None:
    """Relit la sauvegarde dans le message epingle du chat."""
    if S.loaded or not bot or S.chat_id is None:
        return
    chat = await bot.get_chat(S.chat_id)
    pinned = chat.pinned_message
    text = (getattr(pinned, "text", None) or "") if pinned else ""
    author = getattr(pinned, "from_user", None)
    if text.startswith(SAVE_HEADER) and author and author.id == bot.id:
        data = json.loads(text[len(SAVE_HEADER):])
        S.acc = Account.from_dict(data["acc"])
        S.running, S.tf, S.mode = data["running"], data["tf"], data["mode"]
        S.save_msg_id = pinned.message_id
        log.info("Sauvegarde relue : solde %.2f", S.acc.balance)
    S.loaded = True


async def save_state() -> None:
    """Envoie puis epingle la nouvelle sauvegarde, et supprime l'ancienne ensuite."""
    if not bot or S.chat_id is None or not S.loaded:
        return
    data = {"running": S.running, "tf": S.tf, "mode": S.mode, "acc": S.acc.to_dict()}
    try:
        msg = await bot.send_message(
            S.chat_id, SAVE_HEADER + json.dumps(data, separators=(",", ":")), disable_notification=True
        )
        await bot.pin_chat_message(S.chat_id, msg.message_id, disable_notification=True)
        old, S.save_msg_id = S.save_msg_id, msg.message_id
        if old:
            await bot.delete_message(S.chat_id, old)
    except Exception as exc:
        log.warning("Sauvegarde incomplete : %s", exc)


async def notify(text: str) -> None:
    if bot and S.chat_id is not None:
        try:
            await bot.send_message(S.chat_id, text)
        except Exception as exc:
            log.warning("Message Telegram non envoye : %s", exc)


# ───────────────────────────── Prix ─────────────────────────────
async def fetch_bars(tf: str, size: int) -> list:
    """Bougies de la plus ancienne a la plus recente, la derniere pouvant etre en formation."""
    if not TWELVE_DATA_API_KEY:
        raise RuntimeError("TWELVE_DATA_API_KEY manquante dans Render.")
    params = {
        "symbol": SYMBOL, "interval": tf, "outputsize": str(min(max(size, 1), 5000)),
        "order": "ASC", "timezone": "UTC", "apikey": TWELVE_DATA_API_KEY,
    }
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
        async with session.get("https://api.twelvedata.com/time_series", params=params) as resp:
            data = await resp.json(content_type=None)
    if not isinstance(data, dict) or data.get("status") == "error" or not data.get("values"):
        msg = data.get("message") if isinstance(data, dict) else None
        raise RuntimeError(f"Twelve Data : {msg or 'aucune donnée reçue'}")
    bars = []
    for v in data["values"]:
        t = datetime.strptime(v["datetime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        bars.append(Bar(int(t.timestamp()), *(float(v[k]) for k in ("open", "high", "low", "close"))))
    return bars


def closed_only(bars: list, tf: str, now: float) -> list:
    return [b for b in bars if b.t + TF_SECONDS[tf] <= now]


# ───────────────────────────── Textes ─────────────────────────────
def money(x: float) -> str:
    return f"{x:+.2f} $"


def side_txt(side: int) -> str:
    return "🟢 ACHAT" if side == 1 else "🔴 VENTE"


def status_text() -> str:
    acc = S.acc
    lines = [
        "🤖 B2K Autotrader · COMPTE SIMULÉ",
        f"{SYMBOL} · {TF_LABEL.get(S.tf, S.tf)} · mode {MODES.get(S.mode, S.mode)}",
        f"Auto : {'🟢 ACTIF' if S.running else '🔴 EN PAUSE'}",
        "",
        f"Solde : {acc.balance:.2f} $ (départ {acc.start:.2f} $, {money(acc.balance - acc.start)})",
    ]
    if acc.pos:
        p = acc.pos
        lines.append(f"Position : {side_txt(p.side)} à {p.entry:.2f} · SL {p.sl:.2f} · TP {p.tp:.2f}")
    else:
        lines.append("Position : aucune")
    lines += ["", S.last_info]
    if S.last_error:
        lines.append(f"⚠️ {S.last_error}")
    return "\n".join(lines)


def results_text() -> str:
    acc = S.acc
    if not acc.trades:
        return "📊 Aucun trade terminé pour l'instant."
    lines = [
        "📊 Résultats du compte simulé",
        f"Trades : {acc.trades} ({acc.wins} gagnés, {acc.losses} perdus)",
        f"Réussite : {acc.wins / acc.trades * 100:.0f} %",
        f"Gain net : {money(acc.balance - acc.start)}",
        f"Moyenne par trade : {acc.sum_r / acc.trades:+.2f} fois le risque",
        f"Pire baisse : {acc.max_dd:.1f} %",
        "",
        "Derniers trades :",
    ]
    for ts, side, r, pnl in reversed(acc.history[-8:]):
        d = datetime.fromtimestamp(ts, timezone.utc).strftime("%d/%m %H:%M")
        lines.append(f"{'✅' if pnl > 0 else '❌'} {d} {'achat' if side == 1 else 'vente'} {money(pnl)} ({r:+.1f}R)")
    if acc.trades < 30:
        lines += ["", f"Encore {30 - acc.trades} trades avant de pouvoir juger la stratégie."]
    return "\n".join(lines)


def backtest_text(tf: str, results: list) -> str:
    d = lambda ts: datetime.fromtimestamp(ts, timezone.utc).strftime("%d/%m/%Y")
    lines = [
        f"🧪 Backtest {SYMBOL} {TF_LABEL[tf]}",
        f"Du {d(results[0]['from'])} au {d(results[0]['to'])}, capital {CAPITAL:.0f} $, "
        f"risque {CFG.risk_pct:g} %, spread {CFG.spread:.2f} $",
    ]
    for r in results:
        lines += ["", f"— Mode {MODES[r['mode']]} —"]
        if not r["trades"]:
            lines.append("Aucun trade.")
            continue
        verdict = (
            "⚪ Trop peu de trades pour conclure" if r["trades"] < 30
            else "🟢 Gagnant sur cette période" if r["net"] > 0
            else "🔴 Perdant sur cette période"
        )
        lines += [
            f"{r['trades']} trades · {r['winrate']:.0f} % gagnés",
            f"Net {money(r['net'])} · {money(r['per_day'])} par jour",
            f"Pire baisse {r['max_dd']:.1f} % · moyenne {r['avg_r']:+.2f}R",
            verdict,
        ]
    lines += ["", "Un bon passé ne garantit pas la suite."]
    return "\n".join(lines)


def keyboard() -> InlineKeyboardMarkup:
    b = lambda text, data: InlineKeyboardButton(text=text, callback_data=data)
    rows = [
        [b(("✅ " if c == S.tf else "") + l, f"tf:{c}") for l, c in TIMEFRAMES],
        [b(("✅ " if m == S.mode else "") + l, f"mode:{m}") for m, l in MODES.items()],
        [b("⏸️ Pause" if S.running else "▶️ Lancer l'auto", "do:toggle"), b("🔍 Vérifier", "do:check")],
        [b("📊 Résultats", "do:results"), b("🧪 Backtest", "do:backtest")],
    ]
    if S.acc.pos:
        rows.append([b("✋ Fermer la position", "do:close")])
    rows.append([b("🔄 Actualiser", "do:status")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ───────────────────────────── Trading automatique ─────────────────────────────
async def finish_trade(price: float, ts: int, reason: str) -> None:
    pnl, r = S.acc.close(price, ts)
    await notify(
        f"{'✅' if pnl > 0 else '❌'} Position fermée ({reason}) à {price:.2f}\n"
        f"Résultat : {money(pnl)} ({r:+.1f}R)\nSolde simulé : {S.acc.balance:.2f} $"
    )
    await save_state()


async def manage_position(now: float) -> Optional[float]:
    """Rejoue chaque minute fermee depuis la derniere verification. Renvoie le dernier prix."""
    p = S.acc.pos
    minutes = int((now - p.managed) // 60) + 3
    bars = await fetch_bars("1min", minutes)
    for b in closed_only(bars, "1min", now):
        if b.t <= p.managed:
            continue
        px = engine.exit_price(p, b, CFG.spread)
        if px is not None:
            win = p.side * (px - p.entry) > 0
            await finish_trade(px, b.t + 59, "Take Profit" if win else "Stop Loss")
            return None
        p.managed = b.t
    return bars[-1].c


async def analyze(now: float, trade: bool) -> str:
    """Analyse la derniere bougie fermee. Ouvre une position si trade=True et signal valide.
    Renvoie "retard" si la bougie attendue n'est pas encore disponible, sinon "ok"."""
    tf, step = S.tf, TF_SECONDS[S.tf]
    raw = await fetch_bars(tf, 400)
    bars = closed_only(raw, tf, now)
    if len(bars) < 210:
        raise RuntimeError("Pas assez de bougies pour calculer la tendance.")
    ind, i = Indicators(bars), len(bars) - 1
    last, trend, side = bars[i], ind.trend(i), ind.signal(i, S.mode)
    hour = datetime.fromtimestamp(last.t + step, timezone.utc).strftime("%d/%m %H:%M")
    S.last_info = (
        f"Analyse {TF_LABEL[tf]} de {hour} UTC\n"
        f"Prix {last.c:.2f} · RSI {ind.rsi[i]:.0f} · tendance "
        f"{'haussière 📈' if trend == 1 else 'baissière 📉' if trend == -1 else 'neutre ➖'}\n"
        f"Signal : {side_txt(side) if side else 'aucun'}"
    )
    expected = int(now // step) * step - step
    if last.t < expected:
        if not trade:
            S.last_info += "\n(marché fermé ou prix en retard)"
        return "retard"
    if not trade or not side:
        return "ok"
    reason = S.acc.blocked(int(now), CFG)
    if reason:
        S.last_info += f"\nPas de trade : {reason}"
        return "ok"
    pos = S.acc.open(side, raw[-1].c, ind.atr[i], int(now), tf, S.mode, CFG)
    if not pos:
        S.last_info += "\nPas de trade : mouvement trop petit par rapport au spread"
        return "ok"
    dist = abs(pos.entry - pos.sl)
    text = (
        f"🤖 Position simulée ouverte · {SYMBOL} {TF_LABEL[tf]}\n{side_txt(side)} à {pos.entry:.2f}\n"
        f"Stop Loss : {pos.sl:.2f}\nTake Profit : {pos.tp:.2f}\n"
        f"Risque : {pos.risk:.2f} $ · gain visé : {pos.risk * CFG.risk_reward:.2f} $\n\n"
        f"ℹ️ Pour 1 once (0,01 lot sur un compte standard), ce même trade risquerait {dist:.2f} $."
    )
    await notify(text)
    await save_state()
    return "ok"


async def tick(now: float) -> None:
    """Appele toutes les 15 s ; ne consomme une requete que lorsque c'est utile."""
    if S.acc.pos:                                   # suivi meme en pause
        if now >= S.next_try:
            S.next_try = now + MANAGE_EVERY
            await manage_position(now)
        return
    if not S.running or S.tf not in AUTO_TFS:
        return
    step = TF_SECONDS[S.tf]
    expected = int(now // step) * step - step
    if expected == S.done_bar or now < expected + step + 10 or now < S.next_try:
        return
    if S.acc.blocked(int(now), CFG):
        S.done_bar = expected
        return
    S.next_try = now + 30
    S.tries += 1
    outcome = await analyze(now, trade=True)
    if outcome == "ok" or S.tries >= 3:             # apres 3 essais on attend la bougie suivante
        S.done_bar, S.tries, S.next_try = expected, 0, 0.0


async def trading_loop() -> None:
    while True:
        try:
            async with lock:
                await load_state()
                if S.loaded:
                    await tick(time.time())
                    S.last_error = ""
        except Exception as exc:
            log.warning("Boucle de trading : %s", exc)
            S.last_error = str(exc)[:200]
        await asyncio.sleep(15)


# ───────────────────────────── Gemini (lecture de capture) ─────────────────────────────
VISION_PROMPT = (
    "Voici une capture d'un graphique de trading. Reponds en francais, en texte simple, avec ces lignes :\n"
    "Tendance :\nZones visibles (supports, resistances) :\nLecture : achat, vente ou attendre\n"
    "Ce qui invaliderait cette lecture :\nConfiance : faible, moyenne ou haute\n"
    "N'ecris que des prix lisibles sur l'image. Si le graphique est illisible, dis-le."
)


async def read_chart(image: bytes) -> str:
    if not gemini:
        return "⚠️ GEMINI_API_KEY manquante dans Render."
    from google.genai import types

    part = types.Part.from_bytes(data=image, mime_type="image/jpeg")
    resp = await asyncio.to_thread(
        gemini.models.generate_content, model=GEMINI_MODEL, contents=[VISION_PROMPT, part]
    )
    return (resp.text or "").strip()[:3000] or "Gemini n'a pas pu lire l'image."


# ───────────────────────────── Telegram ─────────────────────────────
async def allowed(chat_id: int) -> bool:
    if S.chat_id is None:
        S.chat_id = chat_id
    if chat_id != S.chat_id:
        return False
    if not S.loaded:
        async with lock:
            await load_state()
    return True


async def refresh(message: Message) -> None:
    try:
        await message.edit_text(status_text(), reply_markup=keyboard())
    except TelegramBadRequest as exc:
        if "not modified" not in str(exc):
            raise


@dp.message(CommandStart())
@dp.message(Command("status"))
async def cmd_start(message: Message):
    if await allowed(message.chat.id):
        await message.answer(status_text(), reply_markup=keyboard())
    else:
        await message.answer("🔒 Ce bot est privé.")


@dp.message(F.pinned_message)
async def hide_pin_notice(message: Message):
    try:
        await message.delete()
    except Exception:
        pass


@dp.message(F.photo)
async def on_photo(message: Message):
    if not await allowed(message.chat.id):
        return
    await message.answer("🔎 Lecture de l'image...")
    try:
        buf = await bot.download(message.photo[-1])
        text = await read_chart(buf.read())
    except Exception as exc:
        text = f"⚠️ Lecture impossible : {exc}"[:500]
    await message.answer(f"📷 Avis de l'IA sur ta capture\n\n{text}\n\nSimple avis visuel : le bot ne trade pas dessus.")


@dp.callback_query(F.data.startswith("tf:"))
async def on_tf(cb: CallbackQuery):
    if not await allowed(cb.message.chat.id):
        return await cb.answer("Bot privé")
    code = cb.data.split(":", 1)[1]
    if code not in TF_SECONDS:
        return await cb.answer("Unité inconnue")
    note = None
    async with lock:
        if code != S.tf:
            S.tf, S.done_bar, S.tries, S.last_info = code, 0, 0, "En attente de la prochaine bougie."
            if code not in AUTO_TFS and S.running:
                S.running = False
                note = "M1 : vérification et backtest seulement. Auto mis en pause."
            await save_state()
    await cb.answer(note, show_alert=bool(note))
    await refresh(cb.message)


@dp.callback_query(F.data.startswith("mode:"))
async def on_mode(cb: CallbackQuery):
    if not await allowed(cb.message.chat.id):
        return await cb.answer("Bot privé")
    mode = cb.data.split(":", 1)[1]
    async with lock:
        if mode in MODES and mode != S.mode:
            S.mode = mode
            await save_state()
    await cb.answer()
    await refresh(cb.message)


@dp.callback_query(F.data.startswith("do:"))
async def on_action(cb: CallbackQuery):
    if not await allowed(cb.message.chat.id):
        return await cb.answer("Bot privé")
    action = cb.data.split(":", 1)[1]

    if action == "toggle" and not S.running and S.tf not in AUTO_TFS:
        return await cb.answer("L'auto marche en M5, M15 ou H1. En M1, le spread mange le gain.", show_alert=True)
    await cb.answer()
    try:
        if action == "toggle":
            async with lock:
                S.running = not S.running
                S.done_bar, S.tries = 0, 0
                await save_state()
        elif action == "results":
            return await cb.message.answer(results_text())
        elif action == "check":
            async with lock:
                await analyze(time.time(), trade=False)
        elif action == "close":
            async with lock:
                if S.acc.pos:
                    price = await manage_position(time.time())
                    if S.acc.pos and price is not None:
                        px = price if S.acc.pos.side == 1 else price + CFG.spread
                        await finish_trade(px, int(time.time()), "fermée à la main")
        elif action == "backtest":
            tf = S.tf
            await cb.message.answer("🧪 Backtest en cours...")
            bars = closed_only(await fetch_bars(tf, 5000), tf, time.time())
            if len(bars) < 300:
                raise RuntimeError("Pas assez d'historique.")
            results = await asyncio.to_thread(
                lambda: [engine.backtest(bars, tf, m, CFG, CAPITAL) for m in MODES]
            )
            return await cb.message.answer(backtest_text(tf, results))
    except Exception as exc:
        log.warning("Action %s : %s", action, exc)
        return await cb.message.answer(f"⚠️ {exc}"[:500])
    await refresh(cb.message)


# ───────────────────────────── Lancement (appele par main.py) ─────────────────────────────
async def run() -> None:
    """Tourne a cote du bot Pocket Option, dans le meme service. Une panne ici ne l'arrete pas."""
    if not bot:
        log.warning("Bot MT5 en attente : mets MT5_BOT_TOKEN dans Render.")
        await asyncio.Event().wait()
    loop_task = asyncio.create_task(trading_loop())
    try:
        while True:
            try:
                # Les signaux d'arret sont geres par le bot Pocket Option, pour tout le service.
                await dp.start_polling(bot, handle_signals=False, close_bot_session=False)
            except Exception as exc:
                log.warning("Telegram (bot MT5) deconnecte, nouvel essai dans 10 s : %s", exc)
            await asyncio.sleep(10)
    finally:
        loop_task.cancel()
        await bot.session.close()
