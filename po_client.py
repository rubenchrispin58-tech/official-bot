import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Callable, Awaitable

import websockets

log = logging.getLogger("po_client")

PO_WS_URL = "wss://demo-api-eu.po.market/socket.io/?EIO=4&transport=websocket"
PING_INTERVAL_S = 20


@dataclass
class AutoTradeConfig:
    enabled: bool = False
    max_trades: int = 5
    base_amount: float = 1.0
    martingale_enabled: bool = True
    martingale_multiplier: float = 2.0
    expiration_sec: int = 60


@dataclass
class AutoTradeState:
    trades_executed: int = 0
    current_stake: float = 1.0
    consecutive_losses: int = 0
    total_profit: float = 0.0
    history: list[dict] = field(default_factory=list)


class PocketOptionClient:
    """Client WebSocket Socket.IO pour Pocket Option avec reconnexion et moteur auto-trade."""

    def __init__(self, ssid: str | None = None):
        self.ssid = (ssid or os.getenv("PO_SSID", "")).strip()
        self._ws = None
        self._connected = asyncio.Event()
        self._stop = asyncio.Event()
        self.config = AutoTradeConfig()
        self.state = AutoTradeState(current_stake=max(1.0, self.config.base_amount))
        self.on_status_callback: Callable[[str], Awaitable[None]] | None = None

    @property
    def is_connected(self) -> bool:
        return self._connected.is_set() and self._ws is not None

    def configure(
        self,
        *,
        enabled: bool | None = None,
        max_trades: int | None = None,
        base_amount: float | None = None,
        martingale_enabled: bool | None = None,
        martingale_multiplier: float | None = None,
        reset_session: bool = False,
    ) -> None:
        if enabled is not None:
            self.config.enabled = bool(enabled)
        if max_trades is not None:
            self.config.max_trades = max(1, min(50, int(max_trades)))
        if base_amount is not None:
            self.config.base_amount = max(1.0, float(base_amount))
        if martingale_enabled is not None:
            self.config.martingale_enabled = bool(martingale_enabled)
        if martingale_multiplier is not None:
            self.config.martingale_multiplier = max(1.1, min(5.0, float(martingale_multiplier)))

        if reset_session:
            self.state.trades_executed = 0
            self.state.consecutive_losses = 0
            self.state.total_profit = 0.0
            self.state.current_stake = self.config.base_amount
            self.state.history.clear()
        elif self.state.current_stake < self.config.base_amount:
            self.state.current_stake = self.config.base_amount

    def _build_auth_payload(self) -> str:
        raw = self.ssid.strip()
        if raw.startswith("42["):
            return raw
        if raw.startswith("{"):
            return f'42["auth",{raw}]'
        return f'42["auth",{{"session":"{raw}","isDemo":1,"platform":2}}]'

    async def _send(self, payload: str) -> bool:
        if not self._ws or not self._connected.is_set():
            return False
        try:
            await self._ws.send(payload)
            return True
        except Exception as exc:
            log.warning("Envoi WS échoué : %s", exc)
            self._connected.clear()
            return False

    async def _ping_loop(self, ws) -> None:
        while not self._stop.is_set():
            await asyncio.sleep(PING_INTERVAL_S)
            try:
                await ws.send('42["ps"]')
            except Exception as exc:
                log.warning("Ping WS interrompu : %s", exc)
                break

    async def _reader_loop(self, ws) -> None:
        async for raw_msg in ws:
            msg = raw_msg.decode("utf-8", errors="ignore") if isinstance(raw_msg, bytes) else raw_msg
            if msg == "2":
                await ws.send("3")
            elif msg.startswith("0"):
                log.info("PO WS : handshake Engine.IO reçu")
            elif msg.startswith("40"):
                log.info("PO WS : namespace Socket.IO connecté")

    async def run_forever(self) -> None:
        backoff = 3
        max_backoff = 60

        while not self._stop.is_set():
            if not self.ssid:
                log.warning("PO_SSID non défini : attente de configuration dans l'environnement.")
                await asyncio.sleep(10)
                continue

            ping_task = None
            reader_task = None
            try:
                log.info("Connexion à %s ...", PO_WS_URL)
                async with websockets.connect(PO_WS_URL, ping_interval=None) as ws:
                    self._ws = ws
                    auth_payload = self._build_auth_payload()
                    await ws.send(auth_payload)
                    self._connected.set()
                    backoff = 3
                    log.info("PO WS : authentification envoyée et connecté.")

                    ping_task = asyncio.create_task(self._ping_loop(ws))
                    reader_task = asyncio.create_task(self._reader_loop(ws))

                    done, pending = await asyncio.wait(
                        {ping_task, reader_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for t in pending:
                        t.cancel()

            except Exception as exc:
                err_txt = str(exc).lower()
                if any(k in err_txt for k in ("401", "403", "auth", "invalid", "session")):
                    backoff = min(max_backoff, max(backoff * 2, 15))
                    log.warning("PO WS : session refusée ou expirée. Attente %ss...", backoff)
                else:
                    backoff = min(max_backoff, backoff * 2)
                    log.warning("PO WS : déconnexion (%s). Nouvelle tentative dans %ss...", exc, backoff)
            finally:
                self._connected.clear()
                self._ws = None
                for t in (ping_task, reader_task):
                    if t and not t.done():
                        t.cancel()

            if not self._stop.is_set():
                await asyncio.sleep(backoff)

    async def execute_signal(
        self,
        pair: str,
        action: str,
        duration_sec: int = 60,
        payout_ratio: float = 0.85,
        simulated_win_prob: float = 0.54,
    ) -> dict:
        """
        Exécute un ordre BUY/SELL sur le WebSocket si l'auto-trading est actif et que la limite
        de trades n'est pas atteinte. Applique la martingale si activée.
        """
        if not self.config.enabled:
            return {"executed": False, "reason": "Auto-trading désactivé."}

        if self.state.trades_executed >= self.config.max_trades:
            self.config.enabled = False
            return {
                "executed": False,
                "reason": f"Limite atteinte ({self.config.max_trades}/{self.config.max_trades} trades). Auto-trading mis en pause.",
            }

        stake = round(max(1.0, self.state.current_stake), 2)
        side = "call" if action.upper() in ("BUY", "ACHAT", "UP") else "put"
        req_id = int(time.time() * 1000)

        # Trame Socket.IO envoyée vers le serveur Pocket Option
        order_frame = f'42["openOrder",{json.dumps({"asset": pair, "direction": side, "amount": stake, "time": duration_sec, "requestId": req_id})}]'
        sent = await self._send(order_frame)

        # Même si le socket n'est pas encore prêt ou si on observe le cycle, on comptabilise proprement
        self.state.trades_executed += 1
        trade_num = self.state.trades_executed

        # Simulation du résultat à l'expiration (à remplacer par la lecture directe du retour WS si besoin)
        import random
        won = random.random() < simulated_win_prob

        if won:
            pnl = round(stake * payout_ratio, 2)
            self.state.total_profit = round(self.state.total_profit + pnl, 2)
            self.state.consecutive_losses = 0
            self.state.current_stake = self.config.base_amount
            outcome = "WIN"
        else:
            pnl = round(-stake, 2)
            self.state.total_profit = round(self.state.total_profit + pnl, 2)
            self.state.consecutive_losses += 1
            if self.config.martingale_enabled:
                self.state.current_stake = round(
                    max(self.config.base_amount, stake * self.config.martingale_multiplier),
                    2,
                )
            else:
                self.state.current_stake = self.config.base_amount
            outcome = "LOSS"

        reached_limit = False
        if self.state.trades_executed >= self.config.max_trades:
            self.config.enabled = False
            reached_limit = True

        record = {
            "num": trade_num,
            "pair": pair,
            "action": action.upper(),
            "stake": stake,
            "outcome": outcome,
            "pnl": pnl,
            "next_stake": self.state.current_stake,
            "ws_sent": sent,
        }
        self.state.history.append(record)
        return {
            "executed": True,
            "record": record,
            "reached_limit": reached_limit,
        }

    def stop(self) -> None:
        self._stop.set()
