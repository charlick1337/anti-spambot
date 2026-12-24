import asyncio
import json
import logging
import os
import re
import time
import subprocess
import sys
from pathlib import Path

# библиотека ставится сама при первом запуске
try:
    import aiogram  # noqa: F401
except ImportError:
    subprocess.check_call([sys.executable, "-m", "pip", "install", "aiogram>=3.13,<4"])

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandObject
from aiogram.types import (CallbackQuery, ChatPermissions, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)

# ===== НАСТРОЙКИ =====
# Токен от @BotFather. Вставь между кавычками и никому не показывай этот файл.
TOKEN = os.getenv("BOT_TOKEN") or ""

# Запрещённые ссылки, например: ["https://t.me/spam_chat", "t.me/+AbC123"]
BANNED_LINKS = []
# =====================

DB = (Path("/data") if Path("/data").is_dir() else Path(__file__).parent) / "links.json"
CACHE_SECONDS = 300  # как часто перепроверять чистый профиль

dp = Dispatcher()
clean_cache: dict[tuple[int, int], float] = {}

LINK_RE = re.compile(
    r"(?:(?:https?://)?(?:www\.)?(?:t|telegram)\.(?:me|dog)/(?:s/)?"
    r"|tg://resolve\?domain=|tg://join\?invite=)"
    r"(\+[\w-]+|joinchat/[\w-]+|\w{4,})"
    r"|(?<![\w.])@(\w{4,})",
    re.IGNORECASE,
)


def extract(text: str) -> set[str]:
    """Приводит любые формы ссылки к одному виду: username или +код."""
    found = set()
    for link, mention in LINK_RE.findall(text or ""):
        value = link or mention
        if value.lower().startswith("joinchat/"):
            value = "+" + value.split("/", 1)[1]
        # в инвайт-кодах регистр важен, в username нет
        found.add(value if value.startswith("+") else value.lower())
    return found


def load() -> dict:
    return json.loads(DB.read_text()) if DB.exists() else {}


def banned_for(chat_id: int) -> set[str]:
    links = set(load().get(str(chat_id), []))
    for item in BANNED_LINKS:
        links |= extract(item)
    return links


def save(chat_id: int, links: set[str]) -> None:
    data = load()
    data[str(chat_id)] = sorted(links)
    DB.write_text(json.dumps(data, indent=2))
    clean_cache.clear()


async def is_admin(message: Message) -> bool:
    # анонимный админ пишет от имени самой группы
    if message.sender_chat and message.sender_chat.id == message.chat.id:
        return True
    member = await message.bot.get_chat_member(message.chat.id, message.from_user.id)
    return member.status in ("creator", "administrator")


GROUP = F.chat.type == ChatType.SUPERGROUP


@dp.message(GROUP, Command("addlink", "dellink"))
async def edit_links(message: Message, command: CommandObject):
    if not await is_admin(message):
        await check(message)
        return
    arg = (command.args or "").strip()
    found = extract(arg) or extract("@" + arg)
    if not found:
        await message.reply("Пример: /addlink https://t.me/channel_name")
        return
    links = banned_for(message.chat.id)
    links = links | found if command.command == "addlink" else links - found
    save(message.chat.id, links)
    await message.reply("Готово.")


@dp.message(GROUP, Command("links"))
async def show_links(message: Message):
    if not await is_admin(message):
        await check(message)
        return
    links = banned_for(message.chat.id)
    await message.reply("\n".join(sorted(links)) or "Список пуст.")


@dp.message(GROUP, Command("unmute"))
async def unmute(message: Message, command: CommandObject):
    if not await is_admin(message):
        await check(message)
        return
    if not (command.args or "").strip().isdigit():
        await message.reply("Пример: /unmute 123456789")
        return
    chat = await message.bot.get_chat(message.chat.id)
    await message.bot.restrict_chat_member(
        message.chat.id, int(command.args), permissions=chat.permissions
    )
    await message.reply("Ограничения сняты. Пусть уберёт ссылку из профиля.")


async def profile_links(bot: Bot, user_id: int) -> set[str]:
    found = set()
    user = await bot.get_chat(user_id)
    found |= extract(user.bio)
    channel = user.personal_chat
    if channel:
        if channel.username:
            found.add(channel.username.lower())
        try:
            info = await bot.get_chat(channel.id)
            found |= extract(info.description)
            if info.pinned_message:
                pinned = info.pinned_message
                found |= extract(getattr(pinned, "text", None))
                found |= extract(getattr(pinned, "caption", None))
        except Exception as e:
            logging.warning("Канал %s недоступен: %s", channel.id, e)
    return found


def message_links(message: Message) -> set[str]:
    text = message.text or message.caption or ""
    found = extract(text)
    # ссылки, спрятанные под словом
    for entity in message.entities or message.caption_entities or []:
        if entity.url:
            found |= extract(entity.url)
    return found


# ---------- МЕНЮ С КНОПКАМИ ----------
waiting: set[tuple[int, int]] = set()  # от кого ждём ссылку


def keyboard(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d)] for t, d in rows])


MENU = keyboard(("➕ Добавить ссылку", "add"), ("📋 Список / удалить", "list"))


def links_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    links = sorted(load().get(str(chat_id), []))
    return keyboard(*[(f"❌ {x}", f"del:{x}") for x in links], ("⬅️ Назад", "menu"))


@dp.message(GROUP, Command("menu", "start"))
async def menu(message: Message):
    if not await is_admin(message):
        await check(message)
        return
    await message.answer("Запрещённые ссылки:", reply_markup=MENU)


@dp.callback_query()
async def buttons(call: CallbackQuery):
    chat_id, user_id = call.message.chat.id, call.from_user.id
    member = await call.bot.get_chat_member(chat_id, user_id)
    if member.status not in ("creator", "administrator"):
        await call.answer("Только для админов", show_alert=True)
        return
    await call.answer()
    if call.data == "add":
        waiting.add((chat_id, user_id))
        await call.message.edit_text("Пришли ссылку следующим сообщением.",
                                     reply_markup=keyboard(("Отмена", "menu")))
        return
    waiting.discard((chat_id, user_id))
    if call.data == "menu":
        await call.message.edit_text("Запрещённые ссылки:", reply_markup=MENU)
        return
    if call.data.startswith("del:"):
        links = set(load().get(str(chat_id), []))
        links.discard(call.data[4:])
        save(chat_id, links)
    text = "Нажми на ссылку, чтобы удалить:" if load().get(str(chat_id)) else "Список пуст."
    await call.message.edit_text(text, reply_markup=links_keyboard(chat_id))


def is_waiting(message: Message) -> bool:
    return bool(message.from_user) and (message.chat.id, message.from_user.id) in waiting


@dp.message(GROUP, is_waiting)
async def receive_link(message: Message):
    found = message_links(message)
    if not found:
        await message.reply("Это не похоже на ссылку. Пример: https://t.me/название",
                            reply_markup=keyboard(("Отмена", "menu")))
        return
    waiting.discard((message.chat.id, message.from_user.id))
    save(message.chat.id, set(load().get(str(message.chat.id), [])) | found)
    await message.reply("Добавил ✅", reply_markup=MENU)


@dp.message(GROUP)
@dp.edited_message(GROUP)
async def check(message: Message):
    user = message.from_user
    if not user or user.is_bot or message.sender_chat:
        return
    banned = banned_for(message.chat.id)
    if not banned:
        return

    reason = None
    if banned & message_links(message):
        reason = "ссылка в сообщении"
    elif time.time() - clean_cache.get((message.chat.id, user.id), 0) > CACHE_SECONDS:
        try:
            if banned & await profile_links(message.bot, user.id):
                reason = "ссылка в профиле"
            else:
                clean_cache[(message.chat.id, user.id)] = time.time()
        except Exception as e:
            logging.warning("Профиль %s не проверен: %s", user.id, e)

    if not reason:
        return

    try:
        await message.delete()
    except Exception as e:
        logging.error("Не удалось удалить сообщение %s: %s", user.id, e)

    try:
        await message.bot.restrict_chat_member(
            message.chat.id, user.id,
            permissions=ChatPermissions(can_send_messages=False,
                                        can_send_other_messages=False),
        )
        result = "ограничен"
    except Exception as e:
        # владельца и админов Telegram ограничить не даёт
        logging.warning("Не удалось ограничить %s: %s", user.id, e)
        result = "не ограничен (нет прав, например это админ)"

    await message.answer(
        f"Пользователь {user.full_name} (ID {user.id}) {result}: {reason}."
    )


async def main():
    if not TOKEN:
        raise SystemExit("Вставь токен в TOKEN в начале файла")
    logging.basicConfig(level=logging.INFO)
    await dp.start_polling(Bot(TOKEN))


if __name__ == "__main__":
    asyncio.run(main())
