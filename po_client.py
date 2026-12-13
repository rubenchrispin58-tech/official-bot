import asyncio
import logging
import os
import websockets

log = logging.getLogger("po_ws")

PO_WS_URL = "wss://demo-api-eu.po.market/socket.io/?EIO=4&transport=websocket"
PING_INTERVAL_S = 20


class PocketOptionWS:
    def __init__(self, ssid: str | None = None):
        self.ssid = (ssid or os.getenv("PO_SSID", "")).strip()
        self._ws = None
        self._connected = asyncio.Event()
        self._stop = asyncio.Event()
        self._recv_listeners: list[asyncio.Queue] = []

    def _build_auth_payload(self) -> str:
        raw = self.ssid.strip()
        if raw.startswith("42["):
            return raw
        if raw.startswith("{"):
            return f'42["auth",{raw}]'
        return f'42["auth",{{"session":"{raw}","isDemo":1,"platform":2}}]'

    async def send_raw(self, payload: str) -> bool:
        if not self._ws or not self._connected.is_set():
            return False
        try:
            await self._ws.send(payload)
            return True
        except Exception as exc:
            log.warning("Envoi WS impossible : %s", exc)
            self._connected.clear()
            return False

    async def _ping_loop(self, ws) -> None:
        while not self._stop.is_set():
            await asyncio.sleep(PING_INTERVAL_S)
            try:
                await ws.send('42["ps"]')
                log.debug("Ping 42[\"ps\"] envoyé")
            except Exception as exc:
                log.warning("Erreur envoi ping WS : %s", exc)
                break

    async def _reader_loop(self, ws) -> None:
        async for msg in ws:
            if isinstance(msg, bytes):
                msg = msg.decode("utf-8", errors="ignore")

            # Protocole Engine.IO : "2" = ping serveur -> répondre "3"
            if msg == "2":
                await ws.send("3")
                continue

            if msg.startswith("0"):
                log.info("Handshake Engine.IO reçu")
                continue

            if msg.startswith("40"):
                log.info("Namespace Socket.IO connecté")
                continue

            # Transmet les messages aux écouteurs (futurs trades / prix)
            for q in list(self._recv_listeners):
                if not q.full():
                    q.put_nowait(msg)

    async def run_forever(self) -> None:
        backoff = 3
        max_backoff = 60

        while not self._stop.is_set():
            if not self.ssid:
                log.error("Variable d'environnement PO_SSID manquante.")
                await asyncio.sleep(10)
                continue

            ping_task = None
            reader_task = None
            try:
                log.info("Connexion au WebSocket Pocket Option...")
                async with websockets.connect(PO_WS_URL, ping_interval=None) as ws:
                    self._ws = ws
                    auth_msg = self._build_auth_payload()
                    await ws.send(auth_msg)
                    log.info("Authentification PO_SSID envoyée")

                    self._connected.set()
                    backoff = 3  # réinitialise l'attente après connexion réussie

                    ping_task = asyncio.create_task(self._ping_loop(ws))
                    reader_task = asyncio.create_task(self._reader_loop(ws))

                    done, pending = await asyncio.wait(
                        {ping_task, reader_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in pending:
                        task.cancel()

            except Exception as exc:
                err_str = str(exc).lower()
                # Si la session semble refusée / non autorisée, on augmente plus fort l'attente
                if "auth" in err_str or "401" in err_str or "403" in err_str or "invalid" in err_str:
                    backoff = min(max_backoff, max(backoff * 2, 15))
                    log.warning("Session PO_SSID possiblement refusée. Attente %ss...", backoff)
                else:
                    backoff = min(max_backoff, backoff * 2)
                    log.warning("Déconnexion WS (%s). Reconnexion dans %ss...", exc, backoff)
            finally:
                self._connected.clear()
                self._ws = None
                for t in (ping_task, reader_task):
                    if t and not t.done():
                        t.cancel()

            if not self._stop.is_set():
                await asyncio.sleep(backoff)

    def stop(self) -> None:
        self._stop.set()
