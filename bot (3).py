import asyncio
import html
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

# Твой Telegram ID. Бот сам покажет его после /start в личке.
OWNER_ID = int(os.getenv("OWNER_ID") or 0)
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


def saved_links() -> set[str]:
    return set(load().get("all", []))


def banned_for(chat_id: int) -> set[str]:
    links = saved_links()
    for item in BANNED_LINKS:
        links |= extract(item)
    return links


def save(links: set[str]) -> None:
    DB.write_text(json.dumps({"all": sorted(links)}, indent=2))
    clean_cache.clear()


async def is_admin(message: Message) -> bool:
    # анонимный админ пишет от имени самой группы
    if message.sender_chat and message.sender_chat.id == message.chat.id:
        return True
    member = await message.bot.get_chat_member(message.chat.id, message.from_user.id)
    return member.status in ("creator", "administrator")


GROUP = F.chat.type == ChatType.SUPERGROUP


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

    logging.info("Пользователь %s %s: %s", user.id, result, reason)

    # отчёт владельцу в личку
    name = f'<a href="tg://user?id={user.id}">{html.escape(user.full_name)}</a>'
    if user.username:
        name += f" (@{user.username})"
    button = None
    if result == "ограничен":
        button = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="🔓 Размутить", callback_data=f"un:{message.chat.id}:{user.id}")]])
    try:
        await message.bot.send_message(
            OWNER_ID,
            f"🚫 {name}\nID: {user.id}\n"
            f"Группа: {html.escape(message.chat.title or '')}\n"
            f"Причина: {reason}\nИтог: {result}",
            parse_mode="HTML", reply_markup=button)
    except Exception as e:
        logging.warning("Не удалось отправить отчёт: %s", e)


# ---------- МЕНЮ В ЛИЧКЕ ----------
waiting: set[int] = set()  # от кого ждём ссылку
PRIVATE = F.chat.type == ChatType.PRIVATE


def keyboard(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d)] for t, d in rows])


MENU = keyboard(("➕ Добавить ссылку", "add"), ("📋 Список / удалить", "list"))


def links_keyboard() -> InlineKeyboardMarkup:
    return keyboard(*[(f"❌ {x}", f"del:{x}") for x in sorted(saved_links())],
                    ("⬅️ Назад", "menu"))


@dp.message(PRIVATE, Command("start", "menu"))
async def start(message: Message):
    user = message.from_user
    waiting.discard(user.id)
    if user.id != OWNER_ID:
        await message.answer(
            f"Привет, {user.first_name}! 👋\nТвой ID: {user.id}\n"
            "Чтобы управлять ботом, впиши этот ID в OWNER_ID.")
        return
    await message.answer(f"Привет, {user.first_name}! 👋\nЧто сделать?",
                         reply_markup=MENU)


@dp.callback_query()
async def buttons(call: CallbackQuery):
    if call.from_user.id != OWNER_ID:
        await call.answer("Нет доступа", show_alert=True)
        return
    if call.data.startswith("un:"):
        _, chat_id, user_id = call.data.split(":")
        try:
            chat = await call.bot.get_chat(int(chat_id))
            await call.bot.restrict_chat_member(
                int(chat_id), int(user_id), permissions=chat.permissions)
        except Exception as e:
            logging.warning("Не удалось размутить %s: %s", user_id, e)
            await call.answer("Не получилось, проверь права бота", show_alert=True)
            return
        await call.answer("Размучен ✅", show_alert=True)
        await call.message.edit_reply_markup(reply_markup=None)
        return
    await call.answer()
    if call.data == "add":
        waiting.add(OWNER_ID)
        await call.message.edit_text("Пришли ссылку следующим сообщением.",
                                     reply_markup=keyboard(("Отмена", "menu")))
        return
    waiting.discard(OWNER_ID)
    if call.data == "menu":
        await call.message.edit_text("Что сделать?", reply_markup=MENU)
        return
    if call.data.startswith("del:"):
        save(saved_links() - {call.data[4:]})
    text = "Нажми на ссылку, чтобы удалить:" if saved_links() else "Список пуст."
    await call.message.edit_text(text, reply_markup=links_keyboard())


@dp.message(PRIVATE)
async def receive_link(message: Message):
    if message.from_user.id != OWNER_ID:
        return
    if OWNER_ID not in waiting:
        await message.answer("Нажми кнопку:", reply_markup=MENU)
        return
    found = message_links(message)
    if not found:
        await message.answer("Это не ссылка. Пример: https://t.me/название",
                             reply_markup=keyboard(("Отмена", "menu")))
        return
    waiting.discard(OWNER_ID)
    save(saved_links() | found)
    await message.answer("Добавил ✅", reply_markup=MENU)


async def main():
    if not TOKEN:
        raise SystemExit("Вставь токен в TOKEN в начале файла")
    logging.basicConfig(level=logging.INFO)
    await dp.start_polling(Bot(TOKEN))


if __name__ == "__main__":
    asyncio.run(main())
