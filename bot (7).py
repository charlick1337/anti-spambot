import asyncio
import html
import json
import logging
import os
import re
import time
import subprocess
import sys
from datetime import datetime, timedelta, timezone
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

DATA_DIR = next((p for p in (Path("/app/data"), Path("/data")) if p.is_dir()),
                Path(__file__).parent)
DB = DATA_DIR / "links.json"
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


def put(key: str, value) -> None:
    data = load()
    data[key] = value
    DB.write_text(json.dumps(data, indent=2, ensure_ascii=False))


def save(links: set[str]) -> None:
    put("all", sorted(links))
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
    remember(message)
    sub = load().get("subs", {}).get(str(user.id))
    if sub and sub["until"] <= time.time():
        try:
            await message.delete()
            await mute(message.bot, message.chat.id, user.id)
        except Exception as e:
            logging.warning("Подписка: не удалось ограничить %s: %s", user.id, e)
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
    await notify(
        message.bot,
        f"🚫 {name}\nID: {user.id}\n"
        f"Группа: {html.escape(message.chat.title or '')}\n"
        f"Причина: {reason}\nИтог: {result}",
        parse_mode="HTML", reply_markup=button)


# ---------- АДМИНИСТРАТОРЫ БОТА ----------
def is_manager(user_id: int) -> bool:
    return user_id == OWNER_ID or str(user_id) in load().get("admins", {})


async def notify(bot: Bot, text: str, **kwargs) -> None:
    for user_id in [OWNER_ID, *map(int, load().get("admins", {}))]:
        try:
            await bot.send_message(user_id, text, **kwargs)
        except Exception as e:
            logging.warning("Не удалось отправить отчёт %s: %s", user_id, e)


def menu_for(user_id: int) -> InlineKeyboardMarkup:
    rows = [("➕ Добавить ссылку", "add"), ("📋 Список / удалить", "list"),
            ("⏳ Подписки", "subs")]
    if user_id == OWNER_ID:
        rows.append(("👤 Администраторы", "admins"))
    return keyboard(*rows)


def admins_keyboard() -> InlineKeyboardMarkup:
    admins = load().get("admins", {})
    return keyboard(("➕ Добавить админа", "adminadd"),
                    *[(f"❌ {name}", f"admindel:{i}") for i, name in admins.items()],
                    ("⬅️ Назад", "menu"))


async def admin_buttons(call: CallbackQuery) -> None:
    if call.from_user.id != OWNER_ID:
        return
    state = adding.setdefault(OWNER_ID, {})
    state.clear()
    if call.data == "adminadd":
        state["step"] = "admin"
        await call.message.edit_text(
            "Перешли сообщение этого человека или пришли его ID.",
            reply_markup=keyboard(("Отмена", "menu")))
        return
    if call.data.startswith("admindel:"):
        admins = load().get("admins", {})
        removed = call.data.split(":")[1]
        admins.pop(removed, None)
        put("admins", admins)
        adding.pop(int(removed), None)
        waiting.discard(int(removed))
    await call.message.edit_text("Администраторы бота:",
                                 reply_markup=admins_keyboard())


# ---------- ПОДПИСКИ ----------
MSK = timezone(timedelta(hours=3))
PERIODS = (("🧪 2 минуты (тест)", 2 / 1440), ("1 неделя", 7), ("2 недели", 14), ("3 недели", 21), ("1 месяц", 30))
adding: dict[int, dict] = {}  # шаг добавления у каждого админа бота


def remember(message: Message) -> None:
    data = load()
    chat, user = str(message.chat.id), message.from_user
    if chat not in data.get("chats", []):
        put("chats", data.get("chats", []) + [chat])
    if user.username:
        users = data.get("users", {})
        entry = [user.id, user.full_name]
        if users.get(user.username.lower()) != entry:
            users[user.username.lower()] = entry
            put("users", users)


def until_text(ts: float) -> str:
    return datetime.fromtimestamp(ts, MSK).strftime("%d.%m.%Y %H:%M МСК")


async def mute(bot: Bot, chat_id: int, user_id: int) -> None:
    await bot.restrict_chat_member(
        chat_id, user_id,
        permissions=ChatPermissions(can_send_messages=False,
                                    can_send_other_messages=False))


def find_user(message: Message):
    """Человек по пересланному сообщению, ID или @username."""
    sender = getattr(message.forward_origin, "sender_user", None)
    if sender:
        return sender.id, sender.full_name
    text = (message.text or "").strip()
    if text.isdigit():
        return int(text), text
    name = text.rsplit("/", 1)[-1].lstrip("@").lower()
    return tuple(load().get("users", {}).get(name, ())) or None


async def set_subscription(bot: Bot, user_id: int, name: str, days: int) -> str:
    subs = load().get("subs", {})
    old = subs.get(str(user_id), {}).get("until", 0)
    # если подписка ещё идёт, дни добавляются к остатку
    until = max(old, time.time()) + days * 86400
    subs[str(user_id)] = {"name": name, "until": until, "done": False}
    put("subs", subs)
    if old and old <= time.time():  # был замучен за подписку, возвращаем доступ
        for chat_id in load().get("chats", []):
            try:
                chat = await bot.get_chat(int(chat_id))
                await bot.restrict_chat_member(int(chat_id), user_id,
                                               permissions=chat.permissions)
            except Exception as e:
                logging.warning("Не удалось размутить %s: %s", user_id, e)
    return f"✅ {name}: писать может до {until_text(until)}"


async def expire_once(bot: Bot) -> None:
    for user_id, sub in load().get("subs", {}).items():
        if sub["done"] or sub["until"] > time.time():
            continue
        chats = load().get("chats", [])
        failed = 0
        for chat_id in chats:
            try:
                await mute(bot, int(chat_id), int(user_id))
            except Exception as e:
                failed += 1
                logging.warning("Подписка: %s в %s: %s", user_id, chat_id, e)
        subs = load().get("subs", {})
        if subs.get(user_id, {}).get("until") != sub["until"]:
            continue  # пока ограничивали, подписку продлили
        subs[user_id]["done"] = True
        put("subs", subs)
        note = f"⌛ Подписка закончилась: {sub['name']} (ID {user_id})."
        if not chats or failed:
            note += "\n⚠️ Ограничить получилось не везде, проверь права бота."
        await notify(bot, note)


async def expire_loop(bot: Bot) -> None:
    while True:
        try:
            await expire_once(bot)
        except Exception:
            logging.exception("Ошибка проверки подписок")
        await asyncio.sleep(15)


def subs_keyboard() -> InlineKeyboardMarkup:
    rows = []
    for user_id, sub in load().get("subs", {}).items():
        mark = "⌛" if sub["until"] <= time.time() else "✅"
        day = until_text(sub["until"])[:5]
        rows.append((f"{mark} {sub['name']} · до {day}", f"sub:{user_id}"))
    return keyboard(("➕ Добавить человека", "subadd"), *rows, ("⬅️ Назад", "menu"))


def period_keyboard() -> InlineKeyboardMarkup:
    return keyboard(*[(t, f"days:{d}") for t, d in PERIODS], ("Отмена", "menu"))


async def sub_buttons(call: CallbackQuery) -> None:
    action, _, value = call.data.partition(":")
    state = adding.setdefault(call.from_user.id, {})
    if action == "subs":
        state.clear()
        await call.message.edit_text("Подписки:", reply_markup=subs_keyboard())
    elif action == "subadd":
        state.clear()
        state["step"] = "user"
        await call.message.edit_text(
            "Перешли мне сообщение этого человека или пришли его ID. "
            "@username сработает, если он уже писал в группе.",
            reply_markup=keyboard(("Отмена", "menu")))
    elif action == "sub":
        sub = load().get("subs", {}).get(value)
        if not sub:
            return
        state.clear()
        state.update(user=(int(value), sub["name"]), step="days")
        await call.message.edit_text(
            f"{sub['name']}\nДо {until_text(sub['until'])}\n"
            "Продлить на срок ниже (или пришли число дней):",
            reply_markup=keyboard(*[(t, f"days:{d}") for t, d in PERIODS],
                                  ("🗑 Убрать подписку", f"subdel:{value}"),
                                  ("⬅️ Назад", "subs")))
    elif action == "subdel":
        subs = load().get("subs", {})
        subs.pop(value, None)
        put("subs", subs)
        state.clear()
        await call.message.edit_text(
            "Подписка убрана, срок больше не действует.",
            reply_markup=subs_keyboard())
    elif action == "days" and "user" in state:
        text = await set_subscription(call.bot, *state["user"], float(value))
        state.clear()
        await call.message.edit_text(text, reply_markup=menu_for(call.from_user.id))


async def sub_message(message: Message) -> None:
    state = adding[message.from_user.id]
    if state["step"] in ("user", "admin"):
        user = find_user(message)
        if not user:
            await message.answer(
                "Не нашёл. Если у него скрыта пересылка, пришли ID.",
                reply_markup=keyboard(("Отмена", "menu")))
            return
        if state["step"] == "admin":
            admins = load().get("admins", {})
            admins[str(user[0])] = user[1]
            put("admins", admins)
            state.clear()
            await message.answer("✅ Добавил. Пусть нажмёт /start у бота.",
                                 reply_markup=admins_keyboard())
            return
        state.update(user=(user[0], user[1]), step="days")
        await message.answer("На какой срок? Можно прислать число дней.",
                             reply_markup=period_keyboard())
        return
    text = (message.text or "").strip()
    if not text.isdigit() or not 0 < int(text) <= 3650:
        await message.answer("Выбери кнопку или пришли число дней.",
                             reply_markup=period_keyboard())
        return
    result = await set_subscription(message.bot, *state["user"], int(text))
    state.clear()
    await message.answer(result, reply_markup=menu_for(message.from_user.id))


# ---------- МЕНЮ В ЛИЧКЕ ----------
waiting: set[int] = set()  # от кого ждём ссылку
PRIVATE = F.chat.type == ChatType.PRIVATE


def keyboard(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d)] for t, d in rows])




def links_keyboard() -> InlineKeyboardMarkup:
    return keyboard(*[(f"❌ {x}", f"del:{x}") for x in sorted(saved_links())],
                    ("⬅️ Назад", "menu"))


@dp.message(PRIVATE, Command("start", "menu"))
async def start(message: Message):
    user = message.from_user
    waiting.discard(user.id)
    adding.pop(user.id, None)
    if not is_manager(user.id):
        await message.answer(
            f"Привет, {user.first_name}! 👋\nТвой ID: {user.id}\n"
            "Передай ID владельцу бота, чтобы получить доступ.")
        return
    await message.answer(f"Привет, {user.first_name}! 👋\nЧто сделать?",
                         reply_markup=menu_for(user.id))


@dp.callback_query()
async def buttons(call: CallbackQuery):
    if not is_manager(call.from_user.id):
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
    user_id = call.from_user.id
    if call.data.startswith("admin"):
        waiting.discard(user_id)
        await admin_buttons(call)
        return
    if call.data.startswith(("sub", "days:")):
        waiting.discard(user_id)
        await sub_buttons(call)
        return
    adding.pop(user_id, None)
    if call.data == "add":
        waiting.add(user_id)
        await call.message.edit_text("Пришли ссылку следующим сообщением.",
                                     reply_markup=keyboard(("Отмена", "menu")))
        return
    waiting.discard(user_id)
    if call.data == "menu":
        await call.message.edit_text("Что сделать?", reply_markup=menu_for(user_id))
        return
    if call.data.startswith("del:"):
        save(saved_links() - {call.data[4:]})
    text = "Нажми на ссылку, чтобы удалить:" if saved_links() else "Список пуст."
    await call.message.edit_text(text, reply_markup=links_keyboard())


@dp.message(PRIVATE)
async def receive_link(message: Message):
    user_id = message.from_user.id
    if not is_manager(user_id):
        return
    if adding.get(user_id):
        await sub_message(message)
        return
    if user_id not in waiting:
        await message.answer("Нажми кнопку:", reply_markup=menu_for(user_id))
        return
    found = message_links(message)
    if not found:
        await message.answer("Это не ссылка. Пример: https://t.me/название",
                             reply_markup=keyboard(("Отмена", "menu")))
        return
    waiting.discard(user_id)
    save(saved_links() | found)
    await message.answer("Добавил ✅", reply_markup=menu_for(user_id))


async def main():
    if not TOKEN:
        raise SystemExit("Вставь токен в TOKEN в начале файла")
    logging.basicConfig(level=logging.INFO)
    bot = Bot(TOKEN)
    logging.info("Данные хранятся в %s", DB)
    task = asyncio.create_task(expire_loop(bot))
    try:
        await dp.start_polling(bot)
    finally:
        task.cancel()


if __name__ == "__main__":
    asyncio.run(main())
