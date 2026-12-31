"""Affichage Telegram partagé par les deux bots."""
import asyncio
import logging

from aiogram import Bot
from aiogram.types import BufferedInputFile, InlineKeyboardMarkup, InputMediaPhoto

log = logging.getLogger("ui")


# ───────────────────────────── Un seul message par discussion ─────────────────────────────
class ChatCleaner:
    """Le bot garde UN message par discussion : il le modifie au lieu d'en envoyer d'autres.

    Chaque écran est une photo avec légende : la bulle, donc les boutons, prend toute la largeur.
    """

    def __init__(self, get_photo):
        self.get_photo = get_photo                     # fonction (bot, visuel) -> photo à envoyer
        self.screen: dict[int, tuple[int, str]] = {}   # chat -> (message_id, visuel affiché)
        self.view: dict[int, str] = {}                 # chat -> écran affiché ("auto", ...)
        self.file_ids: dict[str, str] = {}             # visuel -> file_id Telegram (évite de renvoyer l'image)
        self.keep: set[int] = set()                    # messages à ne jamais effacer (sauvegarde)
        self._locks: dict[int, asyncio.Lock] = {}

    async def _photo(self, bot: Bot, slot: str, image: bytes | None):
        if image:
            return BufferedInputFile(image, filename="graphique.png")
        return self.file_ids.get(slot) or await self.get_photo(bot, slot)

    def _remember(self, chat_id: int, msg, slot: str) -> None:
        self.screen[chat_id] = (msg.message_id, slot)
        if getattr(msg, "photo", None) and slot:
            self.file_ids[slot] = msg.photo[-1].file_id

    async def show(
        self, bot: Bot, chat_id: int, text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
        slot: str = "menu", view: str = "", fresh: bool = False,
        image: bytes | None = None,
    ) -> None:
        """Affiche un écran. fresh=True : nouveau message (donc notification), l'ancien est effacé.
        image : graphique unique, envoyé à la place du visuel habituel."""
        text = text[:1024]
        if image:
            slot = ""
        async with self._locks.setdefault(chat_id, asyncio.Lock()):
            self.view[chat_id] = view
            cur = self.screen.get(chat_id)
            if cur and not fresh:
                try:
                    if cur[1] == slot and not image:
                        await bot.edit_message_caption(
                            chat_id=chat_id, message_id=cur[0], caption=text, reply_markup=reply_markup)
                    else:
                        msg = await bot.edit_message_media(
                            chat_id=chat_id, message_id=cur[0], reply_markup=reply_markup,
                            media=InputMediaPhoto(media=await self._photo(bot, slot, image), caption=text))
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
                    chat_id=chat_id, photo=await self._photo(bot, slot, image), caption=text, reply_markup=reply_markup)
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
