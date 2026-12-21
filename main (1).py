"""
Луна — бот-предложка для «Подслушанно школы №1353».
Python 3.10+, aiogram 3.x. Запуск: python main.py
"""
import asyncio
import hmac
import html
import logging
import os
import random
import re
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
from aiogram.exceptions import (
    TelegramAPIError, TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter,
)
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import (
    EditMessageCaption, EditMessageReplyMarkup, EditMessageText, GetUpdates,
    SendMediaGroup, SendMessage, SendPhoto, SendVideo,
)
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
ADMIN_KEY = need("ADMIN_KEY").lstrip("/")             # команда входа в админку (без «/»), например yewkqhHa
ADMIN_PASSWORD = need("ADMIN_PASSWORD")               # пароль админки: ровно 4 цифры
if not re.fullmatch(r"\d{4}", ADMIN_PASSWORD):
    raise SystemExit("❌ ADMIN_PASSWORD должен состоять ровно из 4 цифр, например 0917")
_ids = [int(x) for x in re.split(r"[,\s;]+", os.getenv("ADMIN_IDS", "")) if x.isdigit()]
_main = (os.getenv("MAIN_ADMIN_ID") or "").strip()
MAIN_ADMIN_ID = int(_main) if _main.isdigit() else (_ids[0] if _ids else 0)
ADMIN_SET = set(_ids) | ({MAIN_ADMIN_ID} if MAIN_ADMIN_ID else set())
if not ADMIN_SET:
    raise SystemExit("❌ Не задана переменная ADMIN_IDS: впишите ID админов через запятую, например 111,222")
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
AUTO_DELETE_SECONDS = 180  # сообщение бота, с которым не взаимодействуют, исчезает через 3 минуты

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("luna")
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

# ───────────────────────── База данных ─────────────────────────
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.execute("PRAGMA journal_mode=WAL")
db.execute("PRAGMA synchronous=NORMAL")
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
try:
    db.execute("ALTER TABLE posts ADD COLUMN deleted INTEGER DEFAULT 0")
    db.commit()
except sqlite3.OperationalError:
    pass  # колонка уже есть


def one(sql, args=()):
    return db.execute(sql, args).fetchone()


def many(sql, args=()):
    return db.execute(sql, args).fetchall()


def run(sql, args=()):
    db.execute(sql, args)
    db.commit()


_seen: dict[int, tuple] = {}  # кэш, чтобы не писать в базу на каждое сообщение


def upsert_user(u):
    key = (u.username, u.first_name)
    if _seen.get(u.id) == key:
        return
    run("""INSERT INTO users(id, username, first_name, created) VALUES(?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET username=excluded.username, first_name=excluded.first_name""",
        (u.id, u.username, u.first_name, int(time.time())))
    _seen[u.id] = key


def ensure_user(uid):
    run("INSERT OR IGNORE INTO users(id, created) VALUES(?,?)", (uid, int(time.time())))


def is_admin(uid):
    """Админы берутся только из переменных окружения (ADMIN_IDS / MAIN_ADMIN_ID)."""
    return uid in ADMIN_SET


def can_punish(actor, target):
    """Блок/мьют: главного админа тронуть нельзя; админы друг друга — тоже, кроме главного."""
    if target == actor or target == MAIN_ADMIN_ID:
        return False
    if is_admin(target):
        return actor == MAIN_ADMIN_ID
    return True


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
last_ui: dict[int, tuple[int, str]] = {}   # user_id -> (id «живого» сообщения бота, "text"|"photo"|"card")
drafts: dict[int, "Draft"] = {}            # черновики постов, ожидающие подтверждения
finishing: set[int] = set()                # защита от двойного нажатия «подтвердить»
albums: dict[str, list[Message]] = {}
_bg: set[asyncio.Task] = set()
_del_tasks: dict[tuple, asyncio.Task] = {}


def spawn(coro):
    """Запустить в фоне, не заставляя пользователя ждать."""
    t = asyncio.create_task(coro)
    _bg.add(t)
    t.add_done_callback(_bg.discard)
    return t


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


async def ack(c: CallbackQuery, text=None, alert=False):
    """Мгновенно снимает «часики» с кнопки; устаревший запрос (из-за лагов) не ломает обработчик."""
    try:
        await c.answer(text=text, show_alert=alert)
    except TelegramAPIError:
        pass


def tmp(msg, delay=5):
    """Удалить сообщение через delay секунд."""
    async def _do():
        await asyncio.sleep(delay)
        await safe_delete(msg)
    spawn(_do())


# ---- автоудаление: у каждого сообщения свой таймер, любая правка сообщения его сбрасывает ----
async def _delayed_delete(bot, key, delay):
    try:
        await asyncio.sleep(delay)
        await del_many(bot, key[0], [key[1]])
    finally:
        if _del_tasks.get(key) is asyncio.current_task():
            _del_tasks.pop(key, None)


def schedule_delete(bot, chat_id, ids, delay=AUTO_DELETE_SECONDS):
    for mid in ids:
        key = (chat_id, mid)
        old = _del_tasks.pop(key, None)
        if old:
            old.cancel()
        _del_tasks[key] = asyncio.create_task(_delayed_delete(bot, key, delay))


SEND_METHODS = (SendMessage, SendPhoto, SendVideo, SendMediaGroup)
EDIT_METHODS = (EditMessageText, EditMessageCaption, EditMessageReplyMarkup)


class ApiMiddleware(BaseRequestMiddleware):
    """1) повторяет запросы при лагах сети и флуд-лимитах; 2) ставит автоудаление через 3 минуты."""

    async def __call__(self, make_request, bot, method):
        if isinstance(method, GetUpdates):
            return await make_request(bot, method)
        is_send = isinstance(method, SEND_METHODS)
        response = None
        for attempt in range(4):
            try:
                response = await make_request(bot, method)
                break
            except TelegramRetryAfter as e:           # запрос отклонён сервером — повторять безопасно
                if attempt == 3:
                    raise
                await asyncio.sleep(min(e.retry_after, 10))
            except TelegramNetworkError:              # отправку не повторяем (риск дубля), остальное — да
                if is_send or attempt == 3:
                    raise
                await asyncio.sleep(0.5 * (attempt + 1))
        try:
            if is_send and method.chat_id != CHANNEL_ID:
                res = getattr(response, "result", response)
                items = res if isinstance(res, list) else [res]
                ids = [x.message_id for x in items if hasattr(x, "message_id")]
                if ids:
                    schedule_delete(bot, method.chat_id, ids)
            elif isinstance(method, EDIT_METHODS):
                if method.chat_id is not None and method.chat_id != CHANNEL_ID and method.message_id:
                    schedule_delete(bot, method.chat_id, [method.message_id])
        except Exception:
            log.exception("auto-delete scheduling failed")
        return response


# ---- правка вместо «удалить + написать заново» ----
async def edit_text(bot, chat_id, mid, text, kb=None) -> bool:
    try:
        await bot.edit_message_text(text, chat_id=chat_id, message_id=mid, reply_markup=kb,
                                    link_preview_options=NO_PREVIEW)
        return True
    except TelegramBadRequest as e:
        return "not modified" in str(e).lower()
    except TelegramAPIError:
        return False


async def edit_card(bot, chat_id, mid, text, kb=None) -> bool:
    """Карточка админки — фото с подписью (или обычный текст, если фото не загрузилось)."""
    try:
        await bot.edit_message_caption(chat_id=chat_id, message_id=mid, caption=text, reply_markup=kb)
        return True
    except TelegramBadRequest as e:
        low = str(e).lower()
        if "not modified" in low:
            return True
        if "no caption" in low:
            return await edit_text(bot, chat_id, mid, text, kb)
        return False
    except TelegramAPIError:
        return False


async def ui(bot, chat_id, uid, text, kb=None, photo=None):
    """Одно «живое» сообщение на пользователя: если прошлое текстовое — просто правим его."""
    prev = last_ui.get(uid)
    if prev and photo is None and prev[1] == "text":
        if await edit_text(bot, chat_id, prev[0], text, kb):
            return prev[0]
    if prev:
        spawn(del_many(bot, chat_id, [prev[0]]))
    sent, kind = None, "text"
    if photo:
        try:
            sent = await bot.send_photo(chat_id, FSInputFile(photo), caption=text, reply_markup=kb)
            kind = "photo"
        except TelegramNetworkError:
            raise
        except Exception:
            log.exception("не удалось отправить фото %s", photo)
    if sent is None:
        sent = await bot.send_message(chat_id, text, reply_markup=kb, link_preview_options=NO_PREVIEW)
    last_ui[uid] = (sent.message_id, kind)
    return sent.message_id


# ───────────────────────── Тексты ─────────────────────────
WELCOME = (
    "Привет, {nick} 👋\n\n"
    "Я — Луна, бот-предложка «" + CHANNEL_LINK + "». Ты пишешь мне — я публикую в канале "
    "от своего имени, не раскрывая, кто за этим стоит.\n\n"
    "Есть что сказать? /send\n"
    "Хочешь осмотреться? /menu"
)

MENU = (
    f'/send — написать пост в <a href="{CHANNEL_URL}">канал</a>\n'
    "/support — написать в тех. поддержку\n"
    "/referral — реферальная программа\n"
    "/menu — это сообщение"
)

PHRASES = {
    "morning": ["Доброе утро, {name}", "Как спалось, {name}?",
                "{name}, ну ты и ранняя пташка)\nЧто так рано?",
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


def footer() -> str:
    """Только время со знаком ⚠️ и ссылка «Написать пост». У постов админа подписи нет."""
    now = datetime.now(TZ).strftime("%H:%M, %d.%m.%Y")
    return (f"\n\n<i>{now}, ⚠️</i>"
            f'\n<a href="https://t.me/{BOT_USERNAME}">Написать пост</a>')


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
    limit = (1024 if media else 4096) - (50 if wm else 0)
    if len(text) > limit:
        return f"Слишком длинный текст: максимум {limit} символов (у вас {len(text)})."
    return Draft(text=text.strip(), media=media)


async def publish(bot: Bot, d: Draft, wm: bool):
    caption = (esc(d.text) + (footer() if wm else "")).strip()
    if not d.media:
        m = await bot.send_message(CHANNEL_ID, caption, link_preview_options=NO_PREVIEW)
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
    delete = State()


# ───────────────────────── Мидлварь: учёт пользователей и бан ─────────────────────────
class Gate(BaseMiddleware):
    async def __call__(self, handler, event, data):
        u = data.get("event_from_user")
        if u and not u.is_bot:
            upsert_user(u)
            if is_banned(u.id) and not is_admin(u.id):
                if isinstance(event, CallbackQuery):
                    await ack(event, BANNED[:190], True)
                else:
                    spawn(safe_delete(event))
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
    u = m.from_user
    spawn(safe_delete(m))
    await state.clear()
    drafts.pop(u.id, None)

    row = one("SELECT welcomed FROM users WHERE id=?", (u.id,))
    if not row["welcomed"]:
        ref = command.args or ""
        if ref.startswith("ref_") and ref[4:].isdigit():
            rid = int(ref[4:])
            mode, _ = ref_active()
            if mode == "links" and rid != u.id and one("SELECT 1 FROM users WHERE id=?", (rid,)):
                run("UPDATE users SET invited_by=? WHERE id=?", (rid, u.id))
        run("UPDATE users SET welcomed=1 WHERE id=?", (u.id,))
        nick = esc(f"@{u.username}" if u.username else (u.first_name or "друг"))
        await ui(bot, m.chat.id, u.id, WELCOME.format(nick=nick), photo=START_PIC)
        return

    name = esc(u.first_name or u.username or "друг")
    phrase = random.choice(PHRASES[day_part()]).format(name=name)
    await ui(bot, m.chat.id, u.id, f"{phrase}\n\n{MENU}")


@user.message(Command("menu"))
async def cmd_menu(m: Message, state: FSMContext, bot: Bot):
    spawn(safe_delete(m))
    await state.clear()
    drafts.pop(m.from_user.id, None)
    await ui(bot, m.chat.id, m.from_user.id, MENU)


@user.message(Command("support"))
async def cmd_support(m: Message, state: FSMContext, bot: Bot):
    spawn(safe_delete(m))
    await state.clear()
    await ui(bot, m.chat.id, m.from_user.id, f"Для связи с владельцем канала напишите сюда — @{OWNER}.\n/start ?)")


REF_BACK = mk([[("◀️ Вернуться", "ref:back")]])


@user.message(Command("referral"))
async def cmd_referral(m: Message, state: FSMContext, bot: Bot):
    spawn(safe_delete(m))
    await state.clear()
    uid = m.from_user.id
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
    await ui(bot, m.chat.id, uid, text, REF_BACK)


@user.callback_query(F.data == "ref:back")
async def ref_back(c: CallbackQuery, bot: Bot):
    await ack(c)
    uid, chat, mid = c.from_user.id, c.message.chat.id, c.message.message_id
    last_ui[uid] = (mid, "text")
    await ui(bot, chat, uid, MENU)


@user.message(Command("undo"))
async def cmd_undo(m: Message, state: FSMContext, bot: Bot):
    """Скрытая команда (есть только в меню Telegram): стирает весь чат с ботом."""
    await state.clear()
    drafts.pop(m.from_user.id, None)
    last_ui.pop(m.from_user.id, None)
    await wipe_chat(bot, m.chat.id, m.message_id)


@user.message(Command("send"))
async def cmd_send(m: Message, state: FSMContext, bot: Bot):
    uid = m.from_user.id
    spawn(safe_delete(m))
    await state.clear()
    drafts.pop(uid, None)

    r = one("SELECT mute_until, mute_total FROM users WHERE id=?", (uid,))
    left = r["mute_until"] - int(time.time())
    if left > 0:
        await ui(bot, m.chat.id, uid, f"🔇 Вам заблокирован доступ к написанию постов на {r['mute_total']} мин.\n"
                                      f"Осталось: {-(-left // 60)} мин.")
        return
    await state.set_state(PostFlow.waiting)
    await ui(bot, m.chat.id, uid, SEND_TEXT)


def countdown_text(i):
    """i — сколько секунд прошло (0..10). Внутри шкалы — отсчёт 10 → 1."""
    width = 16
    filled = round(i * width / 10)
    cells = ["▰" if k < filled else "▱" for k in range(width)]
    mid = "✓" if i >= 10 else f"{10 - i:>2}"
    bar = "".join(cells[:8]) + f" {mid} " + "".join(cells[8:])
    text = f"{WARN}\n\n<code>{bar}</code>"
    if i >= 10:
        text += "\n\nВы уверены, что хотите продолжить?"
    return text


CONFIRM_KB = mk([[("❌ отменить", "post:no"), ("✅ подтвердить", "post:ok")]])


@user.message(PostFlow.waiting)
async def got_post(m: Message, state: FSMContext, bot: Bot):
    if m.text and m.text.startswith("/"):
        return
    msgs = await collect(m)
    if msgs is None:
        return
    uid, chat = m.from_user.id, m.chat.id
    ids = [x.message_id for x in msgs]
    d = parse(msgs, wm=True)
    if isinstance(d, str):
        spawn(del_many(bot, chat, ids))
        tmp(await m.answer(f"⚠️ {d}"))
        return

    await state.clear()
    drafts[uid] = d
    spawn(del_many(bot, chat, ids))                      # сообщение пользователя убираем в фоне
    mid = await ui(bot, chat, uid, countdown_text(0))    # приглашение «ответьте на это сообщение» превращается в отсчёт
    for i in range(1, 10):
        await asyncio.sleep(1)
        if drafts.get(uid) is not d:                     # пользователь нажал другую команду
            return
        await edit_text(bot, chat, mid, countdown_text(i))
    await asyncio.sleep(1)
    if drafts.get(uid) is not d:
        return
    if not await edit_text(bot, chat, mid, countdown_text(10), CONFIRM_KB):
        await edit_text(bot, chat, mid, countdown_text(10), CONFIRM_KB)   # один повтор при лаге


async def finish_cb(bot: Bot, c: CallbackQuery, text: str):
    """Заменяем сообщение с кнопками итоговым текстом (правка, а не удалить+написать)."""
    uid, chat, mid = c.from_user.id, c.message.chat.id, c.message.message_id
    last_ui[uid] = (mid, "text")                         # следующая команда это сообщение уберёт/перепишет
    if not await edit_text(bot, chat, mid, text):
        await ui(bot, chat, uid, text)


@user.callback_query(F.data == "post:no")
async def post_no(c: CallbackQuery, bot: Bot):
    await ack(c)
    drafts.pop(c.from_user.id, None)
    await finish_cb(bot, c, "Как знаешь. Если я вам ещё понадоблюсь: /start.")


@user.callback_query(F.data == "post:ok")
async def post_ok(c: CallbackQuery, bot: Bot):
    uid = c.from_user.id
    await ack(c)
    if uid in finishing:
        return
    finishing.add(uid)
    try:
        d = drafts.pop(uid, None)
        if not d:
            await finish_cb(bot, c, "Черновик потерян. Начните заново: /send")
            return
        try:
            ids = await publish(bot, d, wm=True)
        except TelegramAPIError:
            log.exception("публикация не удалась")
            await finish_cb(bot, c, "Не получилось отправить пост, попробуйте позже: /send")
            return
        add_post(uid, ids)
        await finish_cb(bot, c, "Удачно. Если я вам ещё понадоблюсь — /start.")
    finally:
        finishing.discard(uid)


# ───────────────────────── Админка ─────────────────────────
PANEL_TEXT = "🛠 Панель администратора"
PANEL = mk([
    [("👤 История", "adm:history"), ("🔎 Поиск", "adm:search")],
    [("Блок ❌", "adm:block"), ("Мьют 🙉", "adm:mute")],
    [("Написать ✉️", "adm:write"), ("👨‍💻 Работы", "adm:works")],
    [("🗑 Удалить пост", "adm:delete")],
    [("Выйти", "adm:exit")],
])
BACK = mk([[("◀️ В панель", "adm:panel")]])
CLOSE = mk([[("✖️ Закрыть", "adm:close")]])


async def card(bot: Bot, chat_id, uid, text, kb=None):
    """Карточка админки (фото + подпись + кнопки). Правим существующую; новую шлём, только если старой нет."""
    prev = last_ui.get(uid)
    if prev and prev[1] == "card":
        if await edit_card(bot, chat_id, prev[0], text, kb):
            return prev[0]
    if prev:
        spawn(del_many(bot, chat_id, [prev[0]]))
    try:
        sent = await bot.send_photo(chat_id, FSInputFile(ADMIN_PIC), caption=text, reply_markup=kb)
    except TelegramNetworkError:
        raise
    except Exception:
        sent = await bot.send_message(chat_id, text, reply_markup=kb)
    last_ui[uid] = (sent.message_id, "card")
    return sent.message_id


async def card_cb(c: CallbackQuery, bot: Bot, text, kb=None):
    """Правим ту карточку, на которой нажали кнопку."""
    uid, chat, mid = c.from_user.id, c.message.chat.id, c.message.message_id
    last_ui[uid] = (mid, "card")
    await card(bot, chat, uid, text, kb)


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


pw_buf: dict[int, str] = {}        # admin_id -> введённые цифры
pw_fail: dict[int, list] = {}      # admin_id -> [неудачных попыток, заблокирован до]
PW_KB = mk([
    [("1", "pw:1"), ("2", "pw:2"), ("3", "pw:3")],
    [("4", "pw:4"), ("5", "pw:5"), ("6", "pw:6")],
    [("7", "pw:7"), ("8", "pw:8"), ("9", "pw:9")],
    [("◀️", "pw:back"), ("0", "pw:0"), ("✅", "pw:ok")],
])


def pw_text(n, note=""):
    dots = "  ".join("●" if k < n else "*" for k in range(4))
    return f"Введите пароль{(chr(10) + note) if note else ''}\n\n<code>    {dots}</code>"


def pw_lock_left(uid):
    return max(0, int(pw_fail.get(uid, [0, 0])[1] - time.time()))


@entry.message(F.text == "/" + ADMIN_KEY, _msg_is_admin)   # не админам бот не отвечает вообще
async def login(m: Message, state: FSMContext, bot: Bot):
    uid = m.from_user.id
    spawn(safe_delete(m))
    await state.clear()
    drafts.pop(uid, None)
    left = pw_lock_left(uid)
    if left:
        await ui(bot, m.chat.id, uid, f"🔒 Слишком много попыток. Попробуйте через {-(-left // 60)} мин.")
        return
    pw_buf[uid] = ""
    await ui(bot, m.chat.id, uid, pw_text(0), PW_KB)


@entry.callback_query(F.data.startswith("pw:"))
async def pw_press(c: CallbackQuery, bot: Bot):
    uid = c.from_user.id
    if not is_admin(uid):
        return
    key, chat, mid = c.data[3:], c.message.chat.id, c.message.message_id
    buf = pw_buf.get(uid)
    if buf is None:
        await ack(c, "Введите команду входа заново", True)
        return

    if key == "ok":
        if len(buf) < 4:
            await ack(c, "Нужно ввести 4 цифры")
            return
        await ack(c)
        if hmac.compare_digest(buf, ADMIN_PASSWORD):
            pw_buf.pop(uid, None)
            pw_fail.pop(uid, None)
            last_ui.pop(uid, None)
            await asyncio.gather(wipe_chat(bot, chat, mid),
                                 card(bot, chat, uid, PANEL_TEXT, PANEL))
            return
        fail = pw_fail.setdefault(uid, [0, 0])
        fail[0] += 1
        pw_buf[uid] = ""
        if fail[0] >= 5:                                # защита от подбора: 5 ошибок — блок на 15 минут
            fail[0], fail[1] = 0, time.time() + 900
            pw_buf.pop(uid, None)
            await edit_text(bot, chat, mid, "🔒 Слишком много попыток. Панель закрыта на 15 минут.")
        else:
            await edit_text(bot, chat, mid, pw_text(0, "❌ Неверный пароль"), PW_KB)
        return

    await ack(c)
    if pw_lock_left(uid):
        return
    if key == "back":
        buf = buf[:-1]
    elif key.isdigit() and len(buf) < 4:
        buf += key
    else:
        return
    pw_buf[uid] = buf
    await edit_text(bot, chat, mid, pw_text(len(buf)), PW_KB)


async def ask(c: CallbackQuery, bot: Bot, state: FSMContext, st, text):
    await ack(c)
    await state.set_state(st)
    await card_cb(c, bot, text, BACK)


@admin.callback_query(F.data == "adm:panel")
async def a_panel(c: CallbackQuery, state: FSMContext, bot: Bot):
    await ack(c)
    await state.clear()
    await card_cb(c, bot, PANEL_TEXT, PANEL)


@admin.callback_query(F.data == "adm:close")
async def a_close(c: CallbackQuery):
    await ack(c)
    await safe_delete(c.message)


@admin.callback_query(F.data == "adm:exit")
async def a_exit(c: CallbackQuery, state: FSMContext, bot: Bot):
    await ack(c)
    await state.clear()
    last_ui.pop(c.from_user.id, None)
    await wipe_chat(bot, c.message.chat.id, c.message.message_id + 20)


# ---- История ----
def history_pages(uid):
    u = one("SELECT * FROM users WHERE id=?", (uid,))
    if not u:
        return None, None
    posts = many("SELECT msg_ids, created, deleted FROM posts WHERE user_id=? ORDER BY created DESC", (uid,))
    invited = one("SELECT COUNT(*) c FROM users WHERE invited_by=?", (uid,))["c"]
    left = u["mute_until"] - int(time.time())
    status = "⛔ заблокирован" if u["banned"] else (f"🔇 мьют, осталось {-(-left // 60)} мин" if left > 0 else "✅ активен")
    head = (f"👤 ID: {user_link(uid)}\n"
            f"Имя: {esc(u['first_name'] or '—')}\n"
            f"Юз: {('@' + esc(u['username'])) if u['username'] else '—'}\n"
            f"Статус: {status}\n"
            f"Приглашено: {invited}\n"
            f"Постов: {len(posts)}")
    lines = []
    for p in posts:
        if p["deleted"]:
            lines.append(f"<s>{fmt(p['created'])}</s> 🗑 удалён")
        else:
            lines.append(f'<a href="{post_url(p["msg_ids"].split(",")[0])}">{fmt(p["created"])}</a>')
    pages, cur = [], head + ("\n\nПосты:" if lines else "")
    for ln in lines:
        if len(cur) + len(ln) > 3800:
            pages.append(cur)
            cur = ""
        cur += "\n" + ln
    pages.append(cur)
    return pages, u


async def send_history(bot: Bot, chat_id, uid) -> bool:
    """История уходит отдельными сообщениями под карточкой (длинный список не влезет в подпись фото)."""
    pages, u = history_pages(uid)
    if not pages:
        return False
    rows = []
    if u["banned"]:
        rows.append([("🔓 Разблокировать", f"adm:unban:{uid}")])
    rows.append([("✖️ Закрыть", "adm:close")])
    for i, p in enumerate(pages):
        await bot.send_message(chat_id, p, reply_markup=mk(rows) if i == len(pages) - 1 else None,
                               link_preview_options=NO_PREVIEW)
    return True


@admin.callback_query(F.data == "adm:history")
async def a_history(c: CallbackQuery, bot: Bot, state: FSMContext):
    await ask(c, bot, state, Adm.history, "Введите ID (или @юз) пользователя:")


@admin.message(Adm.history)
async def h_history(m: Message, state: FSMContext, bot: Bot):
    spawn(safe_delete(m))
    uid = resolve_user(m.text)
    if uid is None:
        await card(bot, m.chat.id, m.from_user.id, "❌ Не нашёл такого пользователя. Введите ID или @юз ещё раз:", BACK)
        return
    await state.clear()
    await card(bot, m.chat.id, m.from_user.id, PANEL_TEXT, PANEL)
    await send_history(bot, m.chat.id, uid)


@admin.callback_query(F.data.startswith("adm:hist:"))
async def a_hist_btn(c: CallbackQuery, bot: Bot):
    await ack(c)
    await send_history(bot, c.message.chat.id, int(c.data.split(":")[2]))


@admin.callback_query(F.data.startswith("adm:unban:"))
async def a_unban(c: CallbackQuery, bot: Bot):
    uid = int(c.data.split(":")[2])
    run("UPDATE users SET banned=0 WHERE id=?", (uid,))
    await ack(c, "✅ Разблокирован")
    try:
        await c.message.edit_reply_markup(reply_markup=CLOSE)
    except TelegramAPIError:
        pass
    try:
        await bot.unban_chat_member(CHANNEL_ID, uid, only_if_banned=True)
    except TelegramAPIError:
        pass
    try:
        await bot.send_message(uid, "✅ Доступ восстановлен. /start")
    except TelegramAPIError:
        pass


# ---- Поиск ----
@admin.callback_query(F.data == "adm:search")
async def a_search(c: CallbackQuery, bot: Bot, state: FSMContext):
    await ask(c, bot, state, Adm.search, "Перешлите сюда пост из канала:")


@admin.message(Adm.search)
async def h_search(m: Message, state: FSMContext, bot: Bot):
    spawn(safe_delete(m))
    aid, chat = m.from_user.id, m.chat.id
    o = m.forward_origin
    if not isinstance(o, MessageOriginChannel) or o.chat.id != CHANNEL_ID:
        await card(bot, chat, aid, "❌ Нужен пересланный пост из канала. Перешлите ещё раз:", BACK)
        return
    r = one("SELECT user_id FROM posts WHERE ','||msg_ids||',' LIKE ?", (f"%,{o.message_id},%",))
    if not r:
        await card(bot, chat, aid, "❌ Автор не найден (пост опубликован не через бота). Перешлите другой пост:", BACK)
        return
    await state.clear()
    await card(bot, chat, aid, f"🔎 Автор: {user_link(r['user_id'])}",
               mk([[("👤 История", f"adm:hist:{r['user_id']}")], [("◀️ В панель", "adm:panel")]]))


# ---- Блок ----
@admin.callback_query(F.data == "adm:block")
async def a_block(c: CallbackQuery, bot: Bot, state: FSMContext):
    await ask(c, bot, state, Adm.block, "Введите ID или @юз пользователя для блокировки:")


@admin.message(Adm.block)
async def h_block(m: Message, state: FSMContext, bot: Bot):
    spawn(safe_delete(m))
    aid, chat = m.from_user.id, m.chat.id
    uid = resolve_user_loose(m.text)
    if uid is None:
        await card(bot, chat, aid, "❌ Не нашёл такого пользователя. Введите ID или @юз ещё раз:", BACK)
        return
    if not can_punish(aid, uid):
        await card(bot, chat, aid, "❌ Администратора заблокировать нельзя. Введите другой ID:", BACK)
        return
    ensure_user(uid)
    run("UPDATE users SET banned=1 WHERE id=?", (uid,))
    await state.clear()
    try:
        await bot.ban_chat_member(CHANNEL_ID, uid)
        note = ""
    except TelegramAPIError:
        note = "\n⚠️ Из канала удалить не удалось — проверьте права бота."
    await card(bot, chat, aid, f"⛔ {user_link(uid)} заблокирован.{note}", BACK)


# ---- Мьют ----
@admin.callback_query(F.data == "adm:mute")
async def a_mute(c: CallbackQuery, bot: Bot, state: FSMContext):
    await ask(c, bot, state, Adm.mute_target, "Введите ID или @юз пользователя для мьюта:")


@admin.message(Adm.mute_target)
async def h_mute_target(m: Message, state: FSMContext, bot: Bot):
    spawn(safe_delete(m))
    uid = resolve_user_loose(m.text)
    if uid is None:
        await card(bot, m.chat.id, m.from_user.id, "❌ Не нашёл такого пользователя. Введите ID или @юз ещё раз:", BACK)
        return
    if not can_punish(m.from_user.id, uid):
        await card(bot, m.chat.id, m.from_user.id, "❌ Администратору мьют выдать нельзя. Введите другой ID:", BACK)
        return
    ensure_user(uid)
    await state.update_data(target=uid)
    await state.set_state(Adm.mute_minutes)
    await card(bot, m.chat.id, m.from_user.id, "На сколько минут запретить писать посты?", BACK)


@admin.message(Adm.mute_minutes)
async def h_mute_minutes(m: Message, state: FSMContext, bot: Bot):
    spawn(safe_delete(m))
    aid, chat = m.from_user.id, m.chat.id
    try:
        mins = int((m.text or "").strip())
        assert 1 <= mins <= 525600
    except (ValueError, AssertionError):
        await card(bot, chat, aid, "❌ Введите число минут, например 60:", BACK)
        return
    uid = (await state.get_data())["target"]
    run("UPDATE users SET mute_until=?, mute_total=? WHERE id=?", (int(time.time()) + mins * 60, mins, uid))
    await state.clear()
    await card(bot, chat, aid, f"🙉 {user_link(uid)} не сможет писать посты {mins} мин.", BACK)


# ---- Написать (без подписи) ----
@admin.callback_query(F.data == "adm:write")
async def a_write(c: CallbackQuery, bot: Bot, state: FSMContext):
    await ask(c, bot, state, Adm.write, "Отправьте пост (текст, до 2 фото/видео). Он выйдет без подписи.")


@admin.message(Adm.write)
async def h_write(m: Message, state: FSMContext, bot: Bot):
    if m.text and m.text.startswith("/"):
        return
    msgs = await collect(m)
    if msgs is None:
        return
    aid, chat = m.from_user.id, m.chat.id
    spawn(del_many(bot, chat, [x.message_id for x in msgs]))
    d = parse(msgs, wm=False)
    if isinstance(d, str):
        await card(bot, chat, aid, f"❌ {d}\nОтправьте пост ещё раз:", BACK)
        return
    try:
        ids = await publish(bot, d, wm=False)
    except TelegramAPIError as e:
        await card(bot, chat, aid, f"❌ Не удалось опубликовать: {esc(str(e))[:300]}", BACK)
        return
    add_post(aid, ids)
    await state.clear()
    await card(bot, chat, aid, f'✅ Опубликовано без подписи: <a href="{post_url(ids[0])}">открыть пост</a>', BACK)


# ---- Удалить пост из канала ----
pending_del: dict[int, tuple] = {}  # admin_id -> (ID сообщений в канале, id строки в posts или None)


@admin.callback_query(F.data == "adm:delete")
async def a_delete(c: CallbackQuery, bot: Bot, state: FSMContext):
    await ask(c, bot, state, Adm.delete,
              "Перешлите сюда пост из канала или отправьте ссылку на него (t.me/…/123):")


@admin.message(Adm.delete)
async def h_delete(m: Message, state: FSMContext, bot: Bot):
    spawn(safe_delete(m))
    aid, chat = m.from_user.id, m.chat.id
    mid = None
    o = m.forward_origin
    if isinstance(o, MessageOriginChannel) and o.chat.id == CHANNEL_ID:
        mid = o.message_id
    else:
        found = re.search(rf"t\.me/{re.escape(CHANNEL_USERNAME)}/(\d+)", m.text or "", re.I)
        if found:
            mid = int(found.group(1))
    if mid is None:
        await card(bot, chat, aid, "❌ Не вижу поста нашего канала. Перешлите пост или пришлите ссылку:", BACK)
        return
    r = one("SELECT id, msg_ids, user_id FROM posts WHERE ','||msg_ids||',' LIKE ?", (f"%,{mid},%",))
    ids = [int(x) for x in r["msg_ids"].split(",")] if r else [mid]
    pending_del[aid] = (ids, r["id"] if r else None)
    await state.clear()
    who = f"Автор: {user_link(r['user_id'])}\n" if r else "Пост опубликован не через бота.\n"
    await card(bot, chat, aid,
               f'🗑 Удалить этот пост из канала?\n{who}<a href="{post_url(ids[0])}">Открыть пост</a>',
               mk([[("🗑 Да, удалить", "adm:delok")], [("◀️ Отмена", "adm:panel")]]))


@admin.callback_query(F.data == "adm:delok")
async def a_delok(c: CallbackQuery, bot: Bot):
    await ack(c)
    p = pending_del.pop(c.from_user.id, None)
    if not p:
        await card_cb(c, bot, "❌ Нечего удалять — начните заново.", BACK)
        return
    ids, row_id = p
    try:
        await bot.delete_messages(CHANNEL_ID, ids)
    except TelegramAPIError as e:
        await card_cb(c, bot, f"❌ Не удалось удалить: {esc(str(e))[:200]}\n"
                              "Проверьте, что у бота есть право «Удаление сообщений» в канале.", BACK)
        return
    if row_id:
        run("UPDATE posts SET deleted=1 WHERE id=?", (row_id,))
    await card_cb(c, bot, "🗑 Пост удалён из канала.", BACK)


# ---- Работы (реферальная программа) ----
MODE_NAMES = {"links": "ссылки-приглашения", "ads": "физическая реклама"}


@admin.callback_query(F.data == "adm:works")
async def a_works(c: CallbackQuery, bot: Bot):
    await ack(c)
    mode, ends = ref_active()
    status = (f"{MODE_NAMES[mode]}, до {datetime.fromtimestamp(ends, TZ):%d.%m.%Y}" if mode else "выключена")
    rows = [[("🔗 Ссылки-приглашения", "adm:w:links")], [("📢 Физическая реклама", "adm:w:ads")]]
    if mode:
        rows.append([("⛔ Выключить программу", "adm:w:off")])
    rows.append([("◀️ В панель", "adm:panel")])
    await card_cb(c, bot, f"👨‍💻 Работы — реферальная программа\nСейчас: {status}\n\nКакой способ доступа включить?",
                  mk(rows))


@admin.callback_query(F.data.in_({"adm:w:links", "adm:w:ads"}))
async def a_works_mode(c: CallbackQuery, bot: Bot, state: FSMContext):
    await state.update_data(mode=c.data.split(":")[2])
    await ask(c, bot, state, Adm.days, "На сколько дней включить? Введите число.")


@admin.message(Adm.days)
async def h_days(m: Message, state: FSMContext, bot: Bot):
    spawn(safe_delete(m))
    aid, chat = m.from_user.id, m.chat.id
    try:
        days = int((m.text or "").strip())
        assert 1 <= days <= 3650
    except (ValueError, AssertionError):
        await card(bot, chat, aid, "❌ Введите число дней, например 14:", BACK)
        return
    mode = (await state.get_data())["mode"]
    end = int(time.time()) + days * 86400
    set_setting("ref_mode", mode)
    set_setting("ref_end", end)
    await state.clear()
    await card(bot, chat, aid,
               f"✅ Включено: {MODE_NAMES[mode]}, {days} дн. (до {datetime.fromtimestamp(end, TZ):%d.%m.%Y}).", BACK)


@admin.callback_query(F.data == "adm:w:off")
async def a_works_off(c: CallbackQuery, bot: Bot):
    await ack(c)
    set_setting("ref_end", 0)
    await card_cb(c, bot, "⛔ Реферальная программа выключена.", BACK)


# ───────────────────────── Запуск ─────────────────────────
async def main():
    global BOT_USERNAME
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    bot.session.middleware(ApiMiddleware())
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
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())
