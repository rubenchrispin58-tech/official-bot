"""Client WebSocket Pocket Option (Engine.IO v4 / Socket.IO v4).

Séquence de connexion :
    serveur -> 0{"sid":...}          (ouverture Engine.IO)
    client  -> 40                    (connexion au namespace Socket.IO "/")
    serveur -> 40{"sid":...}
    client  -> 42["auth",{...}]      (ton PO_SSID)
    serveur -> 42["successauth"] ... (ou 42["NotAuthorized"])

Ensuite : "2" (ping serveur) -> on répond "3", et on envoie 42["ps"] toutes les 20 s.
Les événements binaires Socket.IO ("451-[...]" suivi d'une trame binaire) sont reconstitués.

Le SSID n'est jamais écrit dans les logs.
"""
import asyncio
import inspect
import json
import logging
import os
import random
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlparse

import websockets

log = logging.getLogger("po_ws")

PO_WS_URL = os.getenv(
    "PO_WS_URL", "wss://demo-api-eu.po.market/socket.io/?EIO=4&transport=websocket"
).strip()
PO_ORIGIN = "https://pocketoption.com"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

PING_INTERVAL_S = 20          # 42["ps"]
HISTORY_TIMEOUT_S = 10        # délai max pour une page de bougies
AUTH_TIMEOUT_S = 20           # délai max pour que l'authentification soit confirmée
OPEN_ORDER_TIMEOUT_S = 12     # délai max pour la réponse à openOrder
BACKOFF_MIN_S = 3             # reconnexion : 3, 6, 12, 24, 48, 60, 60...
BACKOFF_MAX_S = 60
AUTH_BACKOFF_MIN_S = 30       # session refusée / blocage HTTP : 30, 60, 120, 240, 300...
AUTH_BACKOFF_MAX_S = 300
MAX_MESSAGE_BYTES = 16 * 1024 * 1024
PO_DEBUG = os.getenv("PO_DEBUG", "").strip() == "1"   # PO_DEBUG=1 : log des noms d'événements

# Événements qui prouvent que la session est authentifiée.
AUTH_OK_EVENTS = {
    "successauth",
    "successupdateBalance",
    "updateBalance",
    "updateOpenedDeals",
    "updateClosedDeals",
    "successupdatePending",
}
NOISY_EVENTS = {"updateStream", "updateHistoryNew", "updateCharts", "updateAssets"}


class POError(Exception):
    """Erreur Pocket Option (message affichable)."""


class POAuthError(POError):
    """Session refusée / non confirmée."""


@dataclass
class OpenedOrder:
    id: str
    request_id: int
    asset: str
    amount: float
    action: str
    duration: int
    raw: dict = field(default_factory=dict)
    latency_ms: float = 0.0   # envoi de openOrder -> confirmation Pocket Option


@dataclass
class OrderResult:
    id: str
    profit: float   # tel que rapporté par Pocket Option
    net: float      # gain net (>0), perte (<0) ou 0
    outcome: str    # "win" | "loss" | "tie" | "unknown"
    raw: dict = field(default_factory=dict)


def _num(x: Any) -> float | None:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def rows_to_candles(rows: list, period: int) -> list:
    """Accepte des bougies {time, open, high, low, close} ou des prix {time, price} / [time, price]."""
    out: dict[int, list] = {}
    for r in rows:
        if isinstance(r, dict):
            t, ohlc = _num(r.get("time")), [_num(r.get(k)) for k in ("open", "high", "low", "close")]
            if None in ohlc:
                ohlc = [_num(r.get("price"))] * 4
        elif isinstance(r, (list, tuple)) and len(r) >= 2:
            t, ohlc = _num(r[0]), [_num(r[1])] * 4
        else:
            continue
        if t is None or None in ohlc:
            continue
        if t > 1e11:            # millisecondes
            t /= 1000
        key = int(t // period * period)
        cur = out.get(key)
        if cur is None:
            out[key] = ohlc
        else:
            cur[1], cur[2], cur[3] = max(cur[1], ohlc[1]), min(cur[2], ohlc[2]), ohlc[3]
    return [(t, *v) for t, v in sorted(out.items())]


def parse_deal(d: dict) -> OrderResult | None:
    """Transforme un 'deal' fermé en OrderResult (None si inexploitable)."""
    oid = d.get("id")
    profit = _num(d.get("profit"))
    if oid is None or profit is None:
        return None
    amount = _num(d.get("amount"))
    if profit > 0:
        outcome = "win"
    elif profit < 0:
        outcome = "loss"
    else:
        # profit == 0 : égalité (remboursé) ou perte rapportée à 0 -> on départage avec les prix
        op, cp = _num(d.get("openPrice")), _num(d.get("closePrice"))
        if op is not None and cp is not None:
            outcome = "tie" if op == cp else "loss"
        else:
            outcome = "unknown"
    net = profit
    if profit == 0 and outcome == "loss" and amount:
        net = -amount
    return OrderResult(str(oid), profit, net, outcome, d)


def validate_ssid(raw: str) -> str | None:
    """None si le SSID a un format exploitable, sinon un message d'erreur."""
    raw = (raw or "").strip()
    if not raw:
        return "SSID vide."
    if raw.startswith("42["):
        try:
            arr = json.loads(raw[2:])
        except ValueError:
            return "Format invalide : copie le message d'auth en entier, avec des guillemets droits."
        ok = (
            isinstance(arr, list) and len(arr) > 1 and arr[0] == "auth"
            and isinstance(arr[1], dict) and arr[1].get("session")
        )
        return None if ok else 'Format invalide : le message doit ressembler à 42["auth",{"session":"...",...}].'
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
        except ValueError:
            return "Format invalide : JSON illisible."
        return None if isinstance(obj, dict) and obj.get("session") else 'Format invalide : champ "session" manquant.'
    return None if len(raw) >= 16 else "Format invalide : SSID trop court."


def _connect_kwargs() -> dict:
    """Arguments de websockets.connect compatibles avec les versions 12 -> 15+."""
    try:
        params = inspect.signature(websockets.connect).parameters
    except (TypeError, ValueError):
        params = {}
    kw: dict[str, Any] = {
        "ping_interval": None,  # les pings sont gérés par Engine.IO ("2"/"3") et 42["ps"]
        "max_size": MAX_MESSAGE_BYTES,
        "open_timeout": 15,
        "close_timeout": 5,
        "origin": PO_ORIGIN,
    }
    if "user_agent_header" in params:
        kw["user_agent_header"] = USER_AGENT
    return kw


def _looks_blocked(exc: BaseException) -> bool:
    text = f"{type(exc).__name__} {exc}"
    return any(code in text for code in ("401", "403", "429"))


class PocketOptionWS:
    def __init__(self, ssid: str | None = None, url: str | None = None):
        self.ssid = (ssid or os.getenv("PO_SSID", "")).strip()
        self.url = (url or PO_WS_URL).strip()
        self.is_demo: int = self._detect_demo()

        self._ws = None
        self._state = "idle"  # idle | connecting | authenticating | ready | auth_refused | disconnected
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()      # réveille la boucle (nouveau SSID / arrêt)
        self._ssid_gen = 0
        self._bg_tasks: set[asyncio.Task] = set()
        self._authenticated = asyncio.Event()
        self._auth_signal = asyncio.Event()   # posé quand l'auth est confirmée OU refusée
        self._auth_refused = False

        self._backoff = BACKOFF_MIN_S
        self._auth_backoff = 0

        self._binary: dict | None = None
        self._pending_open: dict[int, asyncio.Future] = {}
        self._result_waiters: dict[str, asyncio.Future] = {}
        self._early_results: dict[str, OrderResult] = {}
        self._hist_lock = asyncio.Lock()
        self._hist_waiters: dict[int, asyncio.Future] = {}
        self._hist_index = int(time.time()) * 100      # numéro de demande, unique
        self._hist_next = 0.0
        self._chart_ws = None                          # connexion sur laquelle un symbole a été choisi
        self._listeners: list[Callable[[str, Any], None]] = []
        self._seen_events: deque[str] = deque(maxlen=12)

    # ------------------------------------------------------------------ infos
    @property
    def authenticated(self) -> bool:
        return self._ws is not None and self._authenticated.is_set()

    @property
    def status(self) -> str:
        if not self.ssid:
            return "no_ssid"
        return self._state

    def add_listener(self, callback: Callable[[str, Any], None]) -> None:
        """callback(event_name, payload) : appelé pour chaque événement (prix, etc.)."""
        self._listeners.append(callback)

    async def wait_ready(self, timeout: float) -> None:
        try:
            await asyncio.wait_for(self._authenticated.wait(), timeout)
        except asyncio.TimeoutError:
            raise POError(f"Pocket Option non connecté (statut : {self.status})") from None

    # ------------------------------------------------------------------ auth
    def _auth_object(self) -> dict:
        raw = self.ssid
        try:
            if raw.startswith("42["):
                arr = json.loads(raw[2:])
                if isinstance(arr, list) and len(arr) > 1 and isinstance(arr[1], dict):
                    return arr[1]
            elif raw.startswith("{"):
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    return obj
        except ValueError:
            pass
        return {}

    def _detect_demo(self) -> int:
        obj = self._auth_object()
        try:
            return 1 if int(obj.get("isDemo", 1)) else 0
        except (TypeError, ValueError):
            return 1

    def _build_auth_payload(self) -> str:
        raw = self.ssid
        if raw.startswith("42["):
            return raw
        if raw.startswith("{"):
            return f'42["auth",{raw}]'
        return "42" + json.dumps(
            ["auth", {"session": raw, "isDemo": 1, "platform": 2}], separators=(",", ":")
        )

    # ------------------------------------------------------------------ envoi
    async def _send(self, payload: str) -> None:
        ws = self._ws
        if ws is None:
            raise POError("Pocket Option non connecté")
        try:
            await ws.send(payload)
        except Exception as exc:
            raise POError(f"Envoi impossible : {exc}") from exc

    def _new_request_id(self) -> int:
        while True:
            rid = random.randint(10**6, 2**31 - 1)
            if rid not in self._pending_open:
                return rid

    async def open_order(self, asset: str, amount: float, action: str, duration: int) -> OpenedOrder:
        """Ouvre un ordre (action = "call" ou "put", duration en secondes)."""
        if action not in ("call", "put"):
            raise ValueError("action doit être 'call' ou 'put'")
        if not self.authenticated:
            raise POError(f"Pocket Option non connecté (statut : {self.status})")

        rid = self._new_request_id()
        amount = round(float(amount), 2)
        payload = {
            "asset": asset,
            "amount": amount,
            "action": action,
            "isDemo": self.is_demo,
            "requestId": rid,
            "optionType": 100,
            "time": int(duration),
        }
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending_open[rid] = fut
        t0 = time.perf_counter()
        try:
            await self._send('42["openOrder",' + json.dumps(payload, separators=(",", ":")) + "]")
            try:
                data = await asyncio.wait_for(fut, OPEN_ORDER_TIMEOUT_S)
            except asyncio.TimeoutError:
                raise POError(
                    "Pas de réponse de Pocket Option à l'ouverture (vérifie sur la plateforme si l'ordre existe)"
                ) from None
        finally:
            self._pending_open.pop(rid, None)

        oid = data.get("id")
        if oid is None:
            raise POError("Réponse d'ouverture sans identifiant d'ordre")
        latency_ms = (time.perf_counter() - t0) * 1000
        return OpenedOrder(str(oid), rid, asset, amount, action, int(duration), data, latency_ms)

    async def wait_result(self, order_id: str, timeout: float) -> OrderResult:
        early = self._early_results.pop(order_id, None)
        if early:
            return early
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._result_waiters[order_id] = fut
        try:
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            raise POError("Résultat du trade non reçu") from None
        finally:
            self._result_waiters.pop(order_id, None)

    # ------------------------------------------------------------------ vraies bougies
    async def candles(self, asset: str, period: int, count: int, max_pages: int = 8) -> list:
        """Bougies FERMÉES (t, open, high, low, close), de la plus ancienne à la plus récente.

        Pocket Option répond à loadHistoryPeriod avec les bougies d'une fenêtre de temps ;
        on remonte page par page. Les demandes sont espacées, sinon le serveur n'y répond plus.
        """
        async with self._hist_lock:
            if not self.authenticated:
                raise POError("Pocket Option non connecté")
            if self._chart_ws is not self._ws:        # sans symbole choisi, aucune réponse
                await self._send("42" + json.dumps(["changeSymbol", {"asset": asset, "period": period}], separators=(",", ":")))
                self._chart_ws = self._ws
                await asyncio.sleep(0.6)
            now = time.time()
            end, found = int(now), {}
            for _ in range(max_pages):
                rows = await self._history_page(asset, period, end)
                before = len(found)
                for row in rows:
                    found[row[0]] = row
                if len(found) == before or len(found) >= count + 1:
                    break
                end = min(found)
        closed = [found[t] for t in sorted(found) if t + period <= now]
        if not closed:
            raise POError("Aucun prix reçu pour cette paire (marché fermé ?)")
        return closed[-count:]

    async def _history_page(self, asset: str, period: int, end: int) -> list:
        await asyncio.sleep(max(0.0, self._hist_next - time.monotonic()))
        self._hist_index += 1
        index = self._hist_index
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._hist_waiters[index] = fut
        body = {"asset": asset, "index": index, "time": end, "offset": period * 150, "period": period}
        try:
            await self._send("42" + json.dumps(["loadHistoryPeriod", body], separators=(",", ":")))
            data = await asyncio.wait_for(fut, HISTORY_TIMEOUT_S)
        except asyncio.TimeoutError:
            raise POError("Pocket Option n'a pas envoyé les prix") from None
        finally:
            self._hist_waiters.pop(index, None)
            self._hist_next = time.monotonic() + 0.25
        return rows_to_candles(data, period)

    def _on_history(self, payload: Any) -> None:
        if not isinstance(payload, dict):
            return
        fut = self._hist_waiters.get(payload.get("index"))
        if fut is not None and not fut.done():
            fut.set_result(payload.get("data") or [])

    # ------------------------------------------------------------------ réception
    async def _handle_frame(self, ws, msg: str | bytes) -> None:
        if isinstance(msg, (bytes, bytearray)):
            self._handle_binary(bytes(msg))
            return
        if not msg:
            return
        if msg == "2":                       # ping Engine.IO -> pong
            await ws.send("3")
            return
        if msg[0] == "0":                    # ouverture Engine.IO
            log.info("Handshake Engine.IO reçu -> connexion au namespace Socket.IO")
            await ws.send("40")
        elif msg.startswith("40"):           # namespace connecté -> authentification
            log.info("Namespace Socket.IO connecté -> envoi de l'authentification")
            self._state = "authenticating"
            await ws.send(self._build_auth_payload())
        elif msg.startswith("41"):
            raise ConnectionError("Namespace Socket.IO fermé par le serveur")
        elif msg.startswith("44"):
            raise POAuthError(f"Connexion Socket.IO refusée : {msg[:120]}")
        elif msg.startswith("42"):
            self._handle_event_text(msg[2:])
        elif msg.startswith("45"):
            self._handle_binary_header(msg)
        elif msg[0] == "1":
            raise ConnectionError("Engine.IO : fermeture demandée par le serveur")
        # "3" (pong) et le reste : ignorés

    def _handle_event_text(self, body: str) -> None:
        body = body.lstrip("0123456789")     # id d'acquittement éventuel
        try:
            data = json.loads(body)
        except ValueError:
            return
        if isinstance(data, list) and data and isinstance(data[0], str):
            self._dispatch(data[0], data[1] if len(data) > 1 else None)

    def _handle_binary_header(self, msg: str) -> None:
        m = re.match(r"^45(\d+)-\d*(.*)$", msg, re.S)
        if not m:
            return
        try:
            data = json.loads(m.group(2))
        except ValueError:
            return
        if isinstance(data, list) and data and isinstance(data[0], str):
            self._binary = {"event": data[0], "args": data[1:], "need": int(m.group(1)), "got": []}

    def _handle_binary(self, blob: bytes) -> None:
        pb = self._binary
        if not pb:
            return
        pb["got"].append(blob)
        if len(pb["got"]) < pb["need"]:
            return
        self._binary = None
        decoded: list[Any] = []
        for b in pb["got"]:
            try:
                decoded.append(json.loads(b.decode("utf-8")))
            except (ValueError, UnicodeDecodeError):
                decoded.append(None)

        def resolve(x: Any) -> Any:
            if isinstance(x, dict) and x.get("_placeholder") is True:
                idx = x.get("num", 0)
                return decoded[idx] if isinstance(idx, int) and 0 <= idx < len(decoded) else None
            if isinstance(x, list):
                return [resolve(i) for i in x]
            if isinstance(x, dict):
                return {k: resolve(v) for k, v in x.items()}
            return x

        args = [resolve(a) for a in pb["args"]]
        self._dispatch(pb["event"], args[0] if args else None)

    # ------------------------------------------------------------------ événements
    def _dispatch(self, event: str, payload: Any) -> None:
        self._seen_events.append(event)
        if PO_DEBUG and event not in NOISY_EVENTS:
            log.info("[PO] événement : %s", event)

        if event == "NotAuthorized":
            self._auth_refused = True
            self._authenticated.clear()
            self._auth_signal.set()
            log.error("Pocket Option : NotAuthorized (PO_SSID expiré ou invalide)")
        elif event in AUTH_OK_EVENTS and not self._authenticated.is_set():
            self._on_authenticated(event)

        if event in ("loadHistoryPeriod", "loadHistoryPeriodFast"):
            self._on_history(payload)
        elif event == "successopenOrder":
            self._on_open_ok(payload)
        elif event == "failopenOrder":
            self._on_open_fail(payload)
        elif event in ("successcloseOrder", "updateClosedDeals"):
            self._on_closed(payload)

        for cb in self._listeners:
            try:
                cb(event, payload)
            except Exception:
                log.exception("Erreur dans un listener Pocket Option")

        if self._auth_refused:
            raise POAuthError("Session PO_SSID refusée (NotAuthorized) : SSID expiré ou invalide")

    def _on_authenticated(self, event: str) -> None:
        self._authenticated.set()
        self._auth_signal.set()
        self._state = "ready"
        self._backoff = BACKOFF_MIN_S
        self._auth_backoff = 0
        log.info(
            "Session Pocket Option authentifiée (%s) - compte %s",
            event, "DEMO" if self.is_demo else "RÉEL",
        )

    def _match_pending(self, payload: Any) -> asyncio.Future | None:
        rid = payload.get("requestId") if isinstance(payload, dict) else None
        fut = self._pending_open.get(rid) if rid is not None else None
        if fut is None and self._pending_open:
            fut = next(iter(self._pending_open.values()))   # un seul ordre à la fois en pratique
        return fut

    def _on_open_ok(self, payload: Any) -> None:
        data = payload
        if isinstance(data, dict) and isinstance(data.get("deal"), dict):
            data = data["deal"]
        if not isinstance(data, dict):
            log.warning("successopenOrder inattendu : %r", payload)
            return
        fut = self._match_pending(data)
        if fut is not None and not fut.done():
            fut.set_result(data)
        else:
            log.warning("Ordre ouvert sans demande en attente (id=%s)", data.get("id"))

    def _on_open_fail(self, payload: Any) -> None:
        if isinstance(payload, dict):
            reason = payload.get("error") or payload.get("message") or payload.get("reason") or payload
        else:
            reason = payload or "refusé"
        fut = self._match_pending(payload)
        if fut is not None and not fut.done():
            fut.set_exception(POError(f"Ordre refusé par Pocket Option : {reason}"))
        else:
            log.warning("failopenOrder sans demande en attente : %s", reason)

    def _on_closed(self, payload: Any) -> None:
        deals: list = []
        if isinstance(payload, dict):
            if isinstance(payload.get("deals"), list):
                deals = payload["deals"]
            elif "id" in payload:
                deals = [payload]
        elif isinstance(payload, list):
            deals = payload
        for d in deals:
            if not isinstance(d, dict):
                continue
            res = parse_deal(d)
            if res is None:
                continue
            fut = self._result_waiters.get(res.id)
            if fut is not None and not fut.done():
                fut.set_result(res)
            else:
                self._early_results[res.id] = res
                while len(self._early_results) > 100:
                    self._early_results.pop(next(iter(self._early_results)))

    def _fail_pending(self, reason: str) -> None:
        for fut in [*self._pending_open.values(), *self._hist_waiters.values()]:
            if not fut.done():
                fut.set_exception(POError(reason))

    # ------------------------------------------------------------------ boucles
    async def _ping_loop(self, ws) -> None:
        while True:
            await asyncio.sleep(PING_INTERVAL_S)
            await ws.send('42["ps"]')

    async def _reader_loop(self, ws) -> None:
        async for msg in ws:
            try:
                await self._handle_frame(ws, msg)
            except (websockets.exceptions.ConnectionClosed, POAuthError, ConnectionError):
                raise
            except Exception:
                log.exception("Erreur de traitement d'un message WS (ignoré)")

    async def _auth_watchdog(self) -> None:
        try:
            await asyncio.wait_for(self._auth_signal.wait(), AUTH_TIMEOUT_S)
        except asyncio.TimeoutError:
            seen = ", ".join(self._seen_events) or "aucun"
            raise POAuthError(
                f"Authentification non confirmée en {AUTH_TIMEOUT_S}s (événements reçus : {seen})"
            ) from None
        if self._auth_refused:
            raise POAuthError("Session PO_SSID refusée (NotAuthorized)")

    def _reset_connection_state(self) -> None:
        self._authenticated.clear()
        self._auth_signal.clear()
        self._auth_refused = False
        self._binary = None
        self._seen_events.clear()

    async def _connect_once(self) -> None:
        self._state = "connecting"
        self._reset_connection_state()
        log.info("Connexion au WebSocket Pocket Option (%s)...", urlparse(self.url).netloc)

        async with websockets.connect(self.url, **_connect_kwargs()) as ws:
            self._ws = ws
            ping = asyncio.create_task(self._ping_loop(ws))
            reader = asyncio.create_task(self._reader_loop(ws))
            watch = asyncio.create_task(self._auth_watchdog())
            waiting = {ping, reader, watch}
            try:
                while waiting:
                    done, waiting = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        exc = task.exception()
                        if exc is not None:
                            raise exc
                        if task is not watch:
                            raise ConnectionError("Connexion fermée par le serveur")
                        # watchdog terminé sans erreur : authentification confirmée, on continue
            finally:
                for task in (ping, reader, watch):
                    task.cancel()
                await asyncio.gather(ping, reader, watch, return_exceptions=True)
                self._fail_pending("Connexion Pocket Option perdue")

    def _next_delay(self, refused: bool) -> float:
        if refused:
            self._auth_backoff = min(
                max(self._auth_backoff * 2, AUTH_BACKOFF_MIN_S), AUTH_BACKOFF_MAX_S
            )
            delay = self._auth_backoff
        else:
            delay = self._backoff
            self._backoff = min(self._backoff * 2, BACKOFF_MAX_S)
        return delay * random.uniform(0.85, 1.15)

    async def run_forever(self) -> None:
        log.info("Client Pocket Option démarré")
        while not self._stop.is_set():
            if not self.ssid:
                self._state = "idle"
                log.error(
                    "PO_SSID manquant : en attente (envoie /ssid dans Telegram "
                    "ou ajoute la variable PO_SSID sur Render)."
                )
                self._wake.clear()
                await self._wake.wait()
                continue

            gen = self._ssid_gen
            refused = False
            try:
                await self._connect_once()
                log.warning("Connexion Pocket Option terminée")
            except asyncio.CancelledError:
                raise
            except POAuthError as exc:
                refused = True
                log.warning("Session Pocket Option non valide : %s", exc)
            except Exception as exc:
                refused = _looks_blocked(exc)
                log.warning("Déconnexion WS Pocket Option (%s: %s)", type(exc).__name__, exc)
            finally:
                self._ws = None
                self._authenticated.clear()

            self._state = "auth_refused" if refused else "disconnected"
            if self._stop.is_set():
                break
            if self._ssid_gen != gen:
                delay = 0.5   # nouveau SSID reçu pendant la tentative : on réessaie tout de suite
            else:
                delay = self._next_delay(refused)
            log.info("Nouvelle tentative Pocket Option dans %.1fs", delay)
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), delay)
            except asyncio.TimeoutError:
                pass

    def set_ssid(self, ssid: str) -> None:
        """Change le SSID à chaud (en mémoire seulement) et force une reconnexion immédiate."""
        self.ssid = ssid.strip()
        self.is_demo = self._detect_demo()
        self._ssid_gen += 1
        self._authenticated.clear()     # wait_ready() doit attendre la nouvelle session
        self._backoff = BACKOFF_MIN_S
        self._auth_backoff = 0
        self._wake.set()
        ws = self._ws
        if ws is not None:
            task = asyncio.get_running_loop().create_task(self._close_quietly(ws))
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)

    @staticmethod
    async def _close_quietly(ws) -> None:
        try:
            await ws.close()
        except Exception:
            pass

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
