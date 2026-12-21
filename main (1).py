"""
Луна — бот-предложка для «Подслушанно школы №1353».
Python 3.10+, aiogram 3.x. Запуск: python main.py
"""
import asyncio
import html
import logging
import os
import random
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

BASE = Path(__file__).resolve().parent  # все пути считаем от папки с main.py, а не от текущей директории

try:
    from dotenv import load_dotenv
    load_dotenv(BASE / ".env")
except ImportError:
    pass

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import SendMediaGroup, SendMessage, SendPhoto, SendVideo
from aiogram.types import (
    BotCommand, CallbackQuery, FSInputFile, InlineKeyboardButton,
    InlineKeyboardMarkup, InputMediaPhoto, InputMediaVideo,
    LinkPreviewOptions, Message, MessageOriginChannel,
)

# ───────────────────────── Настройки (переменные окружения) ─────────────────────────
def need(name):
    v = (os.getenv(name) or "").strip().strip("\"'").strip()
    if not v:
        raise SystemExit(f"❌ Не задана переменная окружения {name}. "
                         "Добавьте её в настройках bothost.ru (раздел переменных окружения) или в файл .env рядом с main.py.")
    return v


BOT_TOKEN = need("BOT_TOKEN")
try:
    CHANNEL_ID = int(need("CHANNEL_ID"))              # например -1001234567890
except ValueError:
    raise SystemExit("❌ CHANNEL_ID должен быть числом, например -1005987823017")
ADMIN_KEY = need("ADMIN_KEY").lstrip("/")             # секретная команда входа в админку (без «/»)
CHANNEL_USERNAME = os.getenv("CHANNEL_USERNAME", "overhear1353").strip().lstrip("@")
OWNER = os.getenv("OWNER_USERNAME", "KatiaYandex").strip().lstrip("@")
try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo(os.getenv("TZ_NAME", "Europe/Moscow"))
except Exception:                                      # нет zoneinfo/tzdata на сервере — берём МСК (UTC+3)
    TZ = timezone(timedelta(hours=3))
DB_PATH = os.getenv("DB_PATH", str(BASE / "luna.db"))
START_PIC, ADMIN_PIC = str(BASE / "start.jpg"), str(BASE / "admin.jpg")

CHANNEL_URL = f"https://t.me/{CHANNEL_USERNAME}"
CHANNEL_LINK = f'<a href="{CHANNEL_URL}">Подслушанно школы №1353</a>'
BOT_USERNAME = ""  # заполняется при старте

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("luna")

# ───────────────────────── База данных ─────────────────────────
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS users(
    id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
    welcomed INTEGER DEFAULT 0, invited_by INTEGER,
    banned INTEGER DEFAULT 0, mute_until INTEGER DEFAULT 0, mute_total INTEGER DEFAULT 0,
    created INTEGER
);
CREATE TABLE IF NOT EXISTS posts(
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, msg_ids TEXT, created INTEGER
);
CREATE TABLE IF NOT EXISTS admins(id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
""")
db.commit()


def one(sql, args=()):
    return db.execute(sql, args).fetchone()


def many(sql, args=()):
    return db.execute(sql, args).fetchall()


def run(sql, args=()):
    db.execute(sql, args)
    db.commit()


def upsert_user(u):
    run("""INSERT INTO users(id, username, first_name, created) VALUES(?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET username=excluded.username, first_name=excluded.first_name""",
        (u.id, u.username, u.first_name, int(time.time())))


def ensure_user(uid):
    run("INSERT OR IGNORE INTO users(id, created) VALUES(?,?)", (uid, int(time.time())))


def is_admin(uid):
    return one("SELECT 1 FROM admins WHERE id=?", (uid,)) is not None


def is_banned(uid):
    r = one("SELECT banned FROM users WHERE id=?", (uid,))
    return bool(r and r["banned"])


def get_setting(key, default=None):
    r = one("SELECT value FROM settings WHERE key=?", (key,))
    return r["value"] if r else default


def set_setting(key, value):
    run("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)))


def ref_active():
    """(режим, до какого времени) или (None, 0), если программа выключена/истекла."""
    mode = get_setting("ref_mode")
    ends = int(get_setting("ref_end", 0) or 0)
    if mode in ("links", "ads") and ends > time.time():
        return mode, ends
    return None, 0


def add_post(uid, ids):
    run("INSERT INTO posts(user_id, msg_ids, created) VALUES(?,?,?)",
        (uid, ",".join(map(str, ids)), int(time.time())))


for _aid in os.getenv("ADMIN_IDS", "").replace(" ", "").split(","):
    if _aid.isdigit():
        run("INSERT OR IGNORE INTO admins(id) VALUES(?)", (int(_aid),))


def resolve_user(text):
    """ID или @юз → id пользователя (юз ищем среди тех, кто писал боту)."""
    t = (text or "").strip().replace("https://t.me/", "").replace("t.me/", "")
    if t.isdigit():
        return int(t) if one("SELECT 1 FROM users WHERE id=?", (int(t),)) else None
    r = one("SELECT id FROM users WHERE lower(username)=?", (t.lstrip("@").lower(),))
    return r["id"] if r else None


def resolve_user_loose(text):
    """Как resolve_user, но числовой ID принимается, даже если человека нет в базе."""
    t = (text or "").strip()
    if t.isdigit():
        return int(t)
    return resolve_user(text)


# ───────────────────────── Утилиты ─────────────────────────
esc = html.escape
last_bot_msg: dict[int, int] = {}   # user_id -> id последнего сообщения бота (его удаляем при новой команде)
drafts: dict[int, "Draft"] = {}     # черновики постов, ожидающие подтверждения
albums: dict[str, list[Message]] = {}
_bg: set[asyncio.Task] = set()


def fmt(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%H:%M:%S, %d.%m.%Y")


def post_url(mid):
    return f"{CHANNEL_URL}/{mid}"


def user_link(uid):
    return f'<a href="tg://user?id={uid}">{uid}</a>'


def mk(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows
    ])


async def del_many(bot, chat_id, ids):
    ids = [i for i in ids if i]
    for k in range(0, len(ids), 100):
        try:
            await bot.delete_messages(chat_id, ids[k:k + 100])
        except TelegramAPIError:
            pass


async def safe_delete(msg):
    try:
        await msg.delete()
    except TelegramAPIError:
        pass


def tmp(msg, delay=5):
    """Удалить сообщение через delay секунд."""
    async def _do():
        await asyncio.sleep(delay)
        await safe_delete(msg)
    t = asyncio.create_task(_do())
    _bg.add(t)
    t.add_done_callback(_bg.discard)


AUTO_DELETE_SECONDS = 180


def schedule_delete(bot, chat_id, ids, delay=AUTO_DELETE_SECONDS):
    async def _do():
        await asyncio.sleep(delay)
        await del_many(bot, chat_id, ids)
    t = asyncio.create_task(_do())
    _bg.add(t)
    t.add_done_callback(_bg.discard)


class AutoDelete(BaseRequestMiddleware):
    """Любое сообщение бота в личке удаляется через 3 минуты (посты в канал не трогаем)."""

    async def __call__(self, make_request, bot, method):
        response = await make_request(bot, method)
        try:
            if isinstance(method, (SendMessage, SendPhoto, SendVideo, SendMediaGroup)) \
                    and method.chat_id != CHANNEL_ID and response.ok:
                res = response.result
                items = res if isinstance(res, list) else [res]
                ids = [x.message_id for x in items if hasattr(x, "message_id")]
                if ids:
                    schedule_delete(bot, method.chat_id, ids)
        except Exception:
            log.exception("auto-delete scheduling failed")
        return response


async def clear_prev(bot, chat_id, uid):
    mid = last_bot_msg.pop(uid, None)
    if mid:
        await del_many(bot, chat_id, [mid])


async def say(m: Message, text, **kw):
    """Ответить и запомнить сообщение, чтобы удалить его при следующей команде."""
    sent = await m.answer(text, **kw)
    last_bot_msg[m.from_user.id] = sent.message_id
    return sent


# ───────────────────────── Тексты ─────────────────────────
WELCOME = (
    "Привет {nick} 👋\n"
    "Я — Луна, бот-предложка. Моя задача — сохранить анонимность: если ты хочешь написать "
    "свой пост, пишешь его сюда, а я отправляю в канал от своего имени.\n\n"
    "Если хочешь написать пост: /send\n"
    "Меню/справка по командам: /menu"
)

MENU = (
    f'/send — написать пост в <a href="{CHANNEL_URL}">канал</a>\n'
    "/support — написать в тех. поддержку\n"
    "/referral — реферальная программа\n"
    "/menu — это сообщение"
)

PHRASES = {
    "morning": ["Доброе утро, {name}", "Как спалось, {name}?", "{name}, ну ты и ранняя пташка)\nЧто так рано?",
                "Ну ты и соня, {name}."],
    "day": ["Какие планы на сегодня?", "Давно не виделись, {name}", "Какие сплетни?)"],
    "evening": ["О чём задумался(-ась), {name}?",
                "Что на уме?", "Я уже думала, что не напишешь)",
                "Как день прошёл, что расскажешь, {name}?"],
    "night": ["Не спится?", "Не поздновато?", "Спокойной ночи, малыши уже закончились.)",
              "Пора спать, {name}."],
}


def day_part():
    h = datetime.now(TZ).hour
    if 5 <= h < 11:
        return "morning"
    if 11 <= h < 17:
        return "day"
    if 17 <= h < 23:
        return "evening"
    return "night"


SEND_TEXT = (
    f"Для того чтобы написать пост в канал «{CHANNEL_LINK}», ответьте на это сообщение.\n"
    "Можно прикрепить до двух файлов любого качества и размера. 👾"
)
WARN = ("⚠️ Ваша анонимность сохраняется ровно до того момента, пока вы сами не выдадите себя. "
        "Убедитесь, что вы не оставляли свою личную информацию.")
BANNED = (f"Вам был ограничен доступ к каналу. Для того чтобы узнать причину или подать апелляцию "
          f"на разблокировку, напишите сюда — @{OWNER}.")


# ───────────────────────── Публикация ─────────────────────────
@dataclass
class Draft:
    text: str
    media: list  # [(kind, file_id)]


def footer(has_media: bool) -> str:
    now = datetime.now(TZ).strftime("%H:%M, %d.%m.%Y")
    lines = [f"{now}, пост не имеет никакого отношения к администрации канала."]
    if has_media:
        lines.append("Фото или видео могут быть сгенерированы ИИ, файлы могут содержать вирусы — будьте бдительны!")
    return ("\n\n<i>" + "\n".join(lines) + "</i>"
            f'\n\n<a href="https://t.me/{BOT_USERNAME}">Написать пост</a>')


async def collect(m: Message):
    """Собирает альбом из нескольких сообщений в один список. Для остальных сообщений вернёт None."""
    gid = m.media_group_id
    if not gid:
        return [m]
    if gid in albums:
        albums[gid].append(m)
        return None
    albums[gid] = [m]
    await asyncio.sleep(0.8)
    return sorted(albums.pop(gid), key=lambda x: x.message_id)


def parse(msgs, wm):
    """Draft или строка с текстом ошибки."""
    media, text = [], ""
    for x in msgs:
        if x.photo:
            media.append(("photo", x.photo[-1].file_id))
        elif x.video:
            media.append(("video", x.video.file_id))
        elif not x.text:
            return "Поддерживаются только текст, фото и видео."
        text = text or (x.caption or x.text or "")
    if len(media) > 2:
        return "Максимум 2 фото или видео в одном посте."
    if not media and not text.strip():
        return "Пост пустой."
    limit = (1024 if media else 4096) - ((200 if media else 110) if wm else 0)
    if len(text) > limit:
        return f"Слишком длинный текст: максимум {limit} символов (у вас {len(text)})."
    return Draft(text=text.strip(), media=media)


async def publish(bot: Bot, d: Draft, wm: bool):
    caption = (esc(d.text) + (footer(bool(d.media)) if wm else "")).strip()
    if not d.media:
        m = await bot.send_message(CHANNEL_ID, caption,
                                   link_preview_options=LinkPreviewOptions(is_disabled=True))
        return [m.message_id]
    if len(d.media) == 1:
        kind, fid = d.media[0]
        send = bot.send_photo if kind == "photo" else bot.send_video
        m = await send(CHANNEL_ID, fid, caption=caption or None)
        return [m.message_id]
    items = []
    for i, (kind, fid) in enumerate(d.media):
        cls = InputMediaPhoto if kind == "photo" else InputMediaVideo
        items.append(cls(media=fid, caption=(caption or None) if i == 0 else None,
                         parse_mode=ParseMode.HTML))
    return [x.message_id for x in await bot.send_media_group(CHANNEL_ID, items)]


# ───────────────────────── Состояния ─────────────────────────
class PostFlow(StatesGroup):
    waiting = State()


class Adm(StatesGroup):
    history = State()
    search = State()
    block = State()
    mute_target = State()
    mute_minutes = State()
    write = State()
    days = State()


# ───────────────────────── Мидлварь: учёт пользователей и бан ─────────────────────────
class Gate(BaseMiddleware):
    async def __call__(self, handler, event, data):
        u = data.get("event_from_user")
        if u and not u.is_bot:
            upsert_user(u)
            if is_banned(u.id) and not is_admin(u.id):
                if isinstance(event, CallbackQuery):
                    await event.answer(BANNED[:190], show_alert=True)
                else:
                    await safe_delete(event)
                    await event.answer(BANNED)
                return
        return await handler(event, data)


PRIVATE = F.chat.type == "private"
entry, user, admin = Router(), Router(), Router()
for r in (entry, user, admin):
    r.message.filter(PRIVATE)


async def _msg_is_admin(message: Message) -> bool:
    return bool(message.from_user) and is_admin(message.from_user.id)


async def _cb_is_admin(callback: CallbackQuery) -> bool:
    return is_admin(callback.from_user.id)


admin.message.filter(_msg_is_admin)
admin.callback_query.filter(_cb_is_admin)


# ───────────────────────── Пользовательские команды ─────────────────────────
@user.message(CommandStart())
async def cmd_start(m: Message, command: CommandObject, state: FSMContext, bot: Bot):
    await safe_delete(m)
    u = m.from_user
    await state.clear()
    drafts.pop(u.id, None)
    await clear_prev(bot, m.chat.id, u.id)

    row = one("SELECT welcomed FROM users WHERE id=?", (u.id,))
    first = not row["welcomed"]
    if first:
        ref = command.args or ""
        if ref.startswith("ref_") and ref[4:].isdigit():
            rid = int(ref[4:])
            mode, _ = ref_active()
            if mode == "links" and rid != u.id and one("SELECT 1 FROM users WHERE id=?", (rid,)):
                run("UPDATE users SET invited_by=? WHERE id=?", (rid, u.id))
        run("UPDATE users SET welcomed=1 WHERE id=?", (u.id,))

        nick = esc(f"@{u.username}" if u.username else (u.first_name or "друг"))
        text = WELCOME.format(nick=nick)
        try:
            sent = await m.answer_photo(FSInputFile(START_PIC), caption=text)
        except Exception:
            log.exception("не удалось отправить стартовое фото")
            sent = await m.answer(text)
        last_bot_msg[u.id] = sent.message_id
        return

    name = esc(u.first_name or u.username or "друг")
    phrase = random.choice(PHRASES[day_part()]).format(name=name)
    await say(m, f"{phrase}\n\n{MENU}", link_preview_options=LinkPreviewOptions(is_disabled=True))


@user.message(Command("menu"))
async def cmd_menu(m: Message, state: FSMContext, bot: Bot):
    await safe_delete(m)
    await state.clear()
    drafts.pop(m.from_user.id, None)
    await clear_prev(bot, m.chat.id, m.from_user.id)
    await say(m, MENU, link_preview_options=LinkPreviewOptions(is_disabled=True))


@user.message(Command("support"))
async def cmd_support(m: Message, state: FSMContext, bot: Bot):
    await safe_delete(m)
    await state.clear()
    await clear_prev(bot, m.chat.id, m.from_user.id)
    await say(m, f"Для связи с владельцем канала напишите сюда — @{OWNER}.\n/start ?)")


REF_BACK = mk([[("◀️ Вернуться", "ref:back")]])


@user.message(Command("referral"))
async def cmd_referral(m: Message, state: FSMContext, bot: Bot):
    await safe_delete(m)
    await state.clear()
    uid = m.from_user.id
    await clear_prev(bot, m.chat.id, uid)
    mode, ends = ref_active()
    if not mode:
        text = "К сожалению, на данный момент нет ни одной реферальной программы. Попробуйте позже."
    elif mode == "links":
        n = one("SELECT COUNT(*) c FROM users WHERE invited_by=?", (uid,))["c"]
        text = ("🔗 Ваша реферальная ссылка:\n"
                f"<code>https://t.me/{BOT_USERNAME}?start=ref_{uid}</code>\n\n"
                f"Приглашено людей: {n}\n"
                f"Программа действует до {datetime.fromtimestamp(ends, TZ):%d.%m.%Y}")
    else:
        text = f"📢 Физическая реклама. Для участия напишите сюда — @{OWNER}."
    await say(m, text, reply_markup=REF_BACK)


@user.callback_query(F.data == "ref:back")
async def ref_back(c: CallbackQuery, bot: Bot):
    await safe_delete(c.message)
    sent = await bot.send_message(c.from_user.id, MENU, link_preview_options=LinkPreviewOptions(is_disabled=True))
    last_bot_msg[c.from_user.id] = sent.message_id
    await c.answer()


@user.message(Command("undo"))
async def cmd_undo(m: Message, state: FSMContext, bot: Bot):
    """Скрытая команда (есть только в меню Telegram): стирает весь чат с ботом."""
    await state.clear()
    drafts.pop(m.from_user.id, None)
    last_bot_msg.pop(m.from_user.id, None)
    await wipe_chat(bot, m.chat.id, m.message_id)


@user.message(Command("send"))
async def cmd_send(m: Message, state: FSMContext, bot: Bot):
    await safe_delete(m)
    uid = m.from_user.id
    await state.clear()
    drafts.pop(uid, None)
    await clear_prev(bot, m.chat.id, uid)

    r = one("SELECT mute_until, mute_total FROM users WHERE id=?", (uid,))
    left = r["mute_until"] - int(time.time())
    if left > 0:
        await say(m, f"🔇 Вам заблокирован доступ к написанию постов на {r['mute_total']} мин.\n"
                     f"Осталось: {-(-left // 60)} мин.")
        return
    await say(m, SEND_TEXT, link_preview_options=LinkPreviewOptions(is_disabled=True))
    await state.set_state(PostFlow.waiting)


def countdown_text(i):
    """i — сколько секунд прошло (0..10). Внутри шкалы — отсчёт 10 → 1."""
    width = 16
    filled = round(i * width / 10)
    cells = ["▰" if k < filled else "▱" for k in range(width)]
    mid = "✓" if i >= 10 else f"{10 - i:>2}"
    bar = "".join(cells[:8]) + f" {mid} " + "".join(cells[8:])
    return f"{WARN}\n\n<code>{bar}</code>"


@user.message(PostFlow.waiting)
async def got_post(m: Message, state: FSMContext, bot: Bot):
    if m.text and m.text.startswith("/"):
        return
    msgs = await collect(m)
    if msgs is None:
        return
    uid, chat = m.from_user.id, m.chat.id
    d = parse(msgs, wm=True)
    if isinstance(d, str):
        await del_many(bot, chat, [x.message_id for x in msgs])
        tmp(await m.answer(f"⚠️ {d}"))
        return

    await state.clear()
    prompt = last_bot_msg.pop(uid, None)
    await del_many(bot, chat, [prompt] + [x.message_id for x in msgs])
    drafts[uid] = d

    msg = await bot.send_message(chat, countdown_text(0))
    for i in range(1, 10):
        await asyncio.sleep(1)
        try:
            await msg.edit_text(countdown_text(i))
        except TelegramAPIError:
            pass
    await asyncio.sleep(1)
    try:
        await msg.edit_text(countdown_text(10), reply_markup=mk([[("❌ отменить", "post:no"),
                                                                  ("✅ подтвердить", "post:ok")]]))
    except TelegramAPIError:
        pass


@user.callback_query(F.data == "post:no")
async def post_no(c: CallbackQuery, bot: Bot):
    drafts.pop(c.from_user.id, None)
    await safe_delete(c.message)
    await bot.send_message(c.from_user.id, "Как знаешь. Если я вам ещё понадоблюсь: /start.")
    await c.answer()


@user.callback_query(F.data == "post:ok")
async def post_ok(c: CallbackQuery, bot: Bot):
    uid = c.from_user.id
    d = drafts.pop(uid, None)
    await safe_delete(c.message)
    await c.answer()
    if not d:
        await bot.send_message(uid, "Время вышло, черновик потерян. Начните заново: /send")
        return
    try:
        ids = await publish(bot, d, wm=True)
    except TelegramAPIError:
        log.exception("публикация не удалась")
        await bot.send_message(uid, "Не получилось отправить пост, попробуйте позже: /send")
        return
    add_post(uid, ids)
    await bot.send_message(uid, "Удачно. Если я вам ещё понадоблюсь — /start.")


# ───────────────────────── Админка ─────────────────────────
PANEL = mk([
    [("👤 История", "adm:history"), ("🔎 Поиск", "adm:search")],
    [("Блок ❌", "adm:block"), ("Мьют 🙉", "adm:mute")],
    [("Написать ✉️", "adm:write"), ("👨‍💻 Работы", "adm:works")],
    [("Выйти", "adm:exit")],
])
BACK = mk([[("◀️ В панель", "adm:panel")]])


async def send_panel(bot: Bot, chat_id):
    try:
        await bot.send_photo(chat_id, FSInputFile(ADMIN_PIC), caption="🛠 Панель администратора",
                             reply_markup=PANEL)
    except Exception:
        await bot.send_message(chat_id, "🛠 Панель администратора", reply_markup=PANEL)


async def wipe_chat(bot: Bot, chat_id, upto_id, depth=1000):
    """Бот не читает историю чата, поэтому удаляет последние `depth` ID пачками по 100 параллельно
    (несуществующие сообщения Telegram пропускает)."""
    async def _chunk(ids):
        try:
            await bot.delete_messages(chat_id, ids)
        except TelegramAPIError:
            pass

    await asyncio.gather(*[
        _chunk(list(range(st, max(st - 100, 0), -1)))
        for st in range(upto_id, max(upto_id - depth, 0), -100)
    ])


@entry.message(F.text == "/" + ADMIN_KEY)
async def open_admin(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    drafts.pop(m.from_user.id, None)
    last_bot_msg.pop(m.from_user.id, None)
    run("INSERT OR IGNORE INTO admins(id) VALUES(?)", (m.from_user.id,))
    await wipe_chat(bot, m.chat.id, m.message_id)
    await send_panel(bot, m.chat.id)


async def ask(c: CallbackQuery, state: FSMContext, st, text, kb=BACK):
    await safe_delete(c.message)
    await state.set_state(st)
    await c.message.answer(text, reply_markup=kb)
    await c.answer()


@admin.callback_query(F.data == "adm:panel")
async def a_panel(c: CallbackQuery, state: FSMContext, bot: Bot):
    await state.clear()
    await safe_delete(c.message)
    await send_panel(bot, c.message.chat.id)
    await c.answer()


@admin.callback_query(F.data == "adm:exit")
async def a_exit(c: CallbackQuery, state: FSMContext, bot: Bot):
    await state.clear()
    last_bot_msg.pop(c.from_user.id, None)
    await wipe_chat(bot, c.message.chat.id, c.message.message_id + 20)
    await c.answer()


# ---- История ----
def history_pages(uid):
    u = one("SELECT * FROM users WHERE id=?", (uid,))
    if not u:
        return None, None
    posts = many("SELECT msg_ids, created FROM posts WHERE user_id=? ORDER BY created DESC", (uid,))
    invited = one("SELECT COUNT(*) c FROM users WHERE invited_by=?", (uid,))["c"]
    left = u["mute_until"] - int(time.time())
    status = "⛔ заблокирован" if u["banned"] else (f"🔇 мьют, осталось {-(-left // 60)} мин" if left > 0 else "✅ активен")
    head = (f"👤 ID: {user_link(uid)}\n"
            f"Имя: {esc(u['first_name'] or '—')}\n"
            f"Юз: {('@' + esc(u['username'])) if u['username'] else '—'}\n"
            f"Статус: {status}\n"
            f"Приглашено: {invited}\n"
            f"Постов: {len(posts)}")
    lines = [f'<a href="{post_url(p["msg_ids"].split(",")[0])}">{fmt(p["created"])}</a>' for p in posts]
    pages, cur = [], head + ("\n\nПосты:" if lines else "")
    for ln in lines:
        if len(cur) + len(ln) > 3800:
            pages.append(cur)
            cur = ""
        cur += "\n" + ln
    pages.append(cur)
    return pages, u


async def send_history(bot: Bot, chat_id, uid, reply_to: Optional[Message] = None):
    pages, u = history_pages(uid)
    if not pages:
        await bot.send_message(chat_id, "Пользователь не найден.", reply_markup=BACK)
        return
    rows = []
    if u["banned"]:
        rows.append([("🔓 Разблокировать", f"adm:unban:{uid}")])
    rows.append([("◀️ В панель", "adm:panel")])
    for i, p in enumerate(pages):
        kb = mk(rows) if i == len(pages) - 1 else None
        if i == 0 and reply_to:
            await reply_to.reply(p, reply_markup=kb, link_preview_options=LinkPreviewOptions(is_disabled=True))
        else:
            await bot.send_message(chat_id, p, reply_markup=kb,
                                   link_preview_options=LinkPreviewOptions(is_disabled=True))


@admin.callback_query(F.data == "adm:history")
async def a_history(c: CallbackQuery, state: FSMContext):
    await ask(c, state, Adm.history, "Введите ID (или @юз) пользователя:")


@admin.message(Adm.history)
async def h_history(m: Message, state: FSMContext, bot: Bot):
    uid = resolve_user(m.text)
    if uid is None:
        await m.reply("Не нашёл такого пользователя. Попробуйте ещё раз.", reply_markup=BACK)
        return
    await state.clear()
    await send_history(bot, m.chat.id, uid, m)


@admin.callback_query(F.data.startswith("adm:hist:"))
async def a_hist_btn(c: CallbackQuery, bot: Bot):
    await safe_delete(c.message)
    await send_history(bot, c.message.chat.id, int(c.data.split(":")[2]))
    await c.answer()


@admin.callback_query(F.data.startswith("adm:unban:"))
async def a_unban(c: CallbackQuery, bot: Bot):
    uid = int(c.data.split(":")[2])
    run("UPDATE users SET banned=0 WHERE id=?", (uid,))
    try:
        await bot.unban_chat_member(CHANNEL_ID, uid, only_if_banned=True)
    except TelegramAPIError:
        pass
    try:
        await bot.send_message(uid, "✅ Доступ восстановлен. /start")
    except TelegramAPIError:
        pass
    await c.message.edit_reply_markup(reply_markup=BACK)
    await c.answer("Разблокирован", show_alert=True)


# ---- Поиск ----
@admin.callback_query(F.data == "adm:search")
async def a_search(c: CallbackQuery, state: FSMContext):
    await ask(c, state, Adm.search, "Перешлите сюда пост из канала:")


@admin.message(Adm.search)
async def h_search(m: Message, state: FSMContext):
    o = m.forward_origin
    if not isinstance(o, MessageOriginChannel) or o.chat.id != CHANNEL_ID:
        await m.reply("Нужен пересланный пост из канала.", reply_markup=BACK)
        return
    r = one("SELECT user_id FROM posts WHERE ','||msg_ids||',' LIKE ?", (f"%,{o.message_id},%",))
    if not r:
        await m.reply("Автор не найден (пост опубликован не через бота).", reply_markup=BACK)
        return
    await state.clear()
    await m.reply(f"Автор: {user_link(r['user_id'])}",
                  reply_markup=mk([[("👤 История", f"adm:hist:{r['user_id']}")],
                                   [("◀️ В панель", "adm:panel")]]))


# ---- Блок ----
@admin.callback_query(F.data == "adm:block")
async def a_block(c: CallbackQuery, state: FSMContext):
    await ask(c, state, Adm.block, "Введите ID или @юз пользователя для блокировки:")


@admin.message(Adm.block)
async def h_block(m: Message, state: FSMContext, bot: Bot):
    uid = resolve_user_loose(m.text)
    if uid is None:
        await m.reply("Не нашёл такого пользователя. Попробуйте ещё раз.", reply_markup=BACK)
        return
    if is_admin(uid):
        await m.reply("Администратора заблокировать нельзя.", reply_markup=BACK)
        return
    ensure_user(uid)
    run("UPDATE users SET banned=1 WHERE id=?", (uid,))
    try:
        await bot.ban_chat_member(CHANNEL_ID, uid)
        note = ""
    except TelegramAPIError:
        note = "\n⚠️ Из канала удалить не удалось — проверьте права бота."
    await state.clear()
    await m.reply(f"⛔ {user_link(uid)} заблокирован.{note}", reply_markup=BACK)


# ---- Мьют ----
@admin.callback_query(F.data == "adm:mute")
async def a_mute(c: CallbackQuery, state: FSMContext):
    await ask(c, state, Adm.mute_target, "Введите ID или @юз пользователя для мьюта:")


@admin.message(Adm.mute_target)
async def h_mute_target(m: Message, state: FSMContext):
    uid = resolve_user_loose(m.text)
    if uid is None:
        await m.reply("Не нашёл такого пользователя. Попробуйте ещё раз.", reply_markup=BACK)
        return
    ensure_user(uid)
    await state.update_data(target=uid)
    await state.set_state(Adm.mute_minutes)
    await m.reply("На сколько минут запретить писать посты?", reply_markup=BACK)


@admin.message(Adm.mute_minutes)
async def h_mute_minutes(m: Message, state: FSMContext):
    try:
        mins = int((m.text or "").strip())
        assert 1 <= mins <= 525600
    except (ValueError, AssertionError):
        await m.reply("Введите число минут, например 60.", reply_markup=BACK)
        return
    uid = (await state.get_data())["target"]
    run("UPDATE users SET mute_until=?, mute_total=? WHERE id=?", (int(time.time()) + mins * 60, mins, uid))
    await state.clear()
    await m.reply(f"🙉 {user_link(uid)} не сможет писать посты {mins} мин.", reply_markup=BACK)


# ---- Написать (без подписи) ----
@admin.callback_query(F.data == "adm:write")
async def a_write(c: CallbackQuery, state: FSMContext):
    await ask(c, state, Adm.write, "Отправьте пост (текст, до 2 фото/видео). Он выйдет без подписи.")


@admin.message(Adm.write)
async def h_write(m: Message, state: FSMContext, bot: Bot):
    if m.text and m.text.startswith("/"):
        return
    msgs = await collect(m)
    if msgs is None:
        return
    d = parse(msgs, wm=False)
    if isinstance(d, str):
        tmp(await m.answer(f"⚠️ {d}"))
        return
    try:
        ids = await publish(bot, d, wm=False)
    except TelegramAPIError as e:
        await m.answer(f"Не удалось опубликовать: {esc(str(e))}", reply_markup=BACK)
        return
    add_post(m.from_user.id, ids)
    await state.clear()
    await m.answer(f'✅ Опубликовано без подписи: <a href="{post_url(ids[0])}">открыть пост</a>',
                   reply_markup=BACK)


# ---- Работы (реферальная программа) ----
MODE_NAMES = {"links": "ссылки-приглашения", "ads": "физическая реклама"}


@admin.callback_query(F.data == "adm:works")
async def a_works(c: CallbackQuery):
    mode, ends = ref_active()
    status = (f"{MODE_NAMES[mode]}, до {datetime.fromtimestamp(ends, TZ):%d.%m.%Y}" if mode else "выключена")
    rows = [[("🔗 Ссылки-приглашения", "adm:w:links")], [("📢 Физическая реклама", "adm:w:ads")]]
    if mode:
        rows.append([("⛔ Выключить программу", "adm:w:off")])
    rows.append([("◀️ В панель", "adm:panel")])
    await safe_delete(c.message)
    await c.message.answer(f"👨‍💻 Работы — реферальная программа\nСейчас: {status}\n\n"
                           "Какой способ доступа включить?", reply_markup=mk(rows))
    await c.answer()


@admin.callback_query(F.data.in_({"adm:w:links", "adm:w:ads"}))
async def a_works_mode(c: CallbackQuery, state: FSMContext):
    await state.update_data(mode=c.data.split(":")[2])
    await ask(c, state, Adm.days, "На сколько дней включить? Введите число.")


@admin.message(Adm.days)
async def h_days(m: Message, state: FSMContext):
    try:
        days = int((m.text or "").strip())
        assert 1 <= days <= 3650
    except (ValueError, AssertionError):
        await m.reply("Введите число дней, например 14.", reply_markup=BACK)
        return
    mode = (await state.get_data())["mode"]
    end = int(time.time()) + days * 86400
    set_setting("ref_mode", mode)
    set_setting("ref_end", end)
    await state.clear()
    await m.reply(f"✅ Включено: {MODE_NAMES[mode]}, {days} дн. (до {datetime.fromtimestamp(end, TZ):%d.%m.%Y}).",
                  reply_markup=BACK)


@admin.callback_query(F.data == "adm:w:off")
async def a_works_off(c: CallbackQuery, bot: Bot):
    set_setting("ref_end", 0)
    await safe_delete(c.message)
    await bot.send_message(c.message.chat.id, "⛔ Реферальная программа выключена.", reply_markup=BACK)
    await c.answer()


# ───────────────────────── Запуск ─────────────────────────
async def main():
    global BOT_USERNAME
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    bot.session.middleware(AutoDelete())
    BOT_USERNAME = (await bot.get_me()).username
    log.info("Бот запущен: @%s, канал %s", BOT_USERNAME, CHANNEL_ID)
    await bot.set_my_commands([
        BotCommand(command="start", description="Начать"),
        BotCommand(command="send", description="Написать пост в канал"),
        BotCommand(command="support", description="Тех. поддержка"),
        BotCommand(command="referral", description="Реферальная программа"),
        BotCommand(command="menu", description="Меню и справка"),
        BotCommand(command="undo", description="Очистить чат"),
    ])
    dp = Dispatcher(storage=MemoryStorage())
    dp.message.outer_middleware(Gate())
    dp.callback_query.outer_middleware(Gate())
    dp.include_routers(entry, user, admin)
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
