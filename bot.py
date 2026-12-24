import asyncio
import html
import io
import json
import logging
import os
import random
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    ChatMemberUpdated,
    ErrorEvent,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from telethon import TelegramClient, events
from telethon.errors import (
    FloodWaitError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    RPCError,
    SessionPasswordNeededError,
)
from telethon.extensions import html as tl_html
from telethon.sessions import StringSession
from telethon.tl.functions.payments import (
    GetPaymentFormRequest,
    GetStarGiftsRequest,
    GetStarsStatusRequest,
    GetStarsTransactionsRequest,
    SendStarsFormRequest,
)
from telethon.tl.types import (
    InputInvoiceStarGift,
    InputPeerSelf,
    TextWithEntities,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")


def parse_ids(raw: str) -> set[int]:
    """Разбирает список ID из переменной окружения, мусор пропускает."""
    out = set()
    for part in re.split(r"[,\s;]+", raw or ""):
        try:
            if part:
                out.add(int(part))
        except ValueError:
            log.warning("Не удалось разобрать ID: %r", part)
    return out


# ================== НАСТРОЙКИ ==================
TOKEN = os.environ["BOT_TOKEN"]
PRIZE_GIVER = "@Tlmoxa01"  # кого тегает бот при выбитом призе
# ID админов через запятую в переменной окружения ADMIN_IDS, например: 123456789,987654321
ADMIN_IDS = parse_ids(os.environ.get("ADMIN_IDS", ""))
# ID чатов, где бот работает, через запятую в переменной ALLOWED_CHAT_IDS
# (например: -1001234567890). В остальных чатах бот сам выходит.
ALLOWED_CHAT_IDS = parse_ids(os.environ.get("ALLOWED_CHAT_IDS", ""))
# Аккаунт выдачи подарков (юзербот). Данные из my.telegram.org и строка сессии
try:
    API_ID = int(os.environ.get("API_ID", "0") or 0)
except ValueError:
    API_ID = 0
API_HASH = os.environ.get("API_HASH", "")
SESSION_STRING = os.environ.get("SESSION_STRING", "")
TIMEZONE = os.environ.get("TIMEZONE", "Europe/Kyiv")  # часовой пояс для статистики «за день»
ACCOUNT_2FA = os.environ.get("ACCOUNT_2FA", "")  # пароль 2FA аккаунта выдачи (по желанию)
# Пауза перед подключением аккаунта выдачи: при деплое на Render старый и новый экземпляры
# какое-то время работают вместе, а одна сессия в двух местах может «слететь»
USERBOT_START_DELAY = int(os.environ.get("USERBOT_START_DELAY", "15") or 0)
# Свой адрес сервиса для самопинга (Render подставляет RENDER_EXTERNAL_URL сам)
SELF_URL = os.environ.get("SELF_URL") or os.environ.get("RENDER_EXTERNAL_URL", "")
GROUPS = ("group", "supergroup")
# Текст про отзыв: идёт в подписи к подарку (HTML: <b> жирный, <i> курсив, <u> подчёркнутый)
REVIEW_USER = "@lutootz"
GIFT_NOTE = "Поздравляю с выигрышем!"  # самая короткая подпись (запасной вариант)
GIFT_TEXT_HTML = (
    "🎉 <b>Поздравляю с выигрышем!</b>\n\n"
    f"<i>Оставьте, пожалуйста, отзыв со скриншотом тут</i> — <b>{REVIEW_USER}</b>"
)
REMIND_TEXT = "🎰 Крути 777! Призы от Мишки 🐻 до NFT 💎 Даже обычные комбинации дают шанс на Мишку!"
MEDIA_DIR = Path(__file__).resolve().parent / "media"  # видео для бонуса: bonus_win.mp4, bonus_lose.mp4
MAX_CELLS = 25
SETTINGS_FILE = "settings.json"

# Значение 🎰 -> режим (у каждой комбинации свои настройки в админ-панели)
# 64 = 777, 43 = три лимона, 22 = три винограда, 1 = три BAR
COMBOS = {64: "jackpot", 43: "lemon", 22: "grapes", 1: "bar"}
MODE_TITLES = {
    "jackpot": "Джекпот 777",
    "lemon": "Три лимона",
    "grapes": "Три винограда",
    "bar": "Три BAR",
}
# ===============================================

bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
START_TIME = time.time()
_bg_tasks: set = set()
READY = asyncio.Event()  # бот закончил запуск (настройки загружены, аккаунт выдачи подключён)


def spawn(coro):
    """Запускает фоновую задачу и держит на неё ссылку (иначе её может собрать сборщик мусора)."""
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    return task

PRIV = F.chat.type == "private"
ADM = F.from_user.id.in_(ADMIN_IDS)

# ---------- настройки (меняются в админ-панели) ----------
settings = {
    "jackpot": {"cells": 25, "prizes": [["🧸 Мишка", 25]]},
    "lemon": {"cells": 3, "prizes": [["🧸 Мишка", 1]]},
    "grapes": {"cells": 3, "prizes": [["🧸 Мишка", 1]]},
    "bar": {"cells": 3, "prizes": [["🧸 Мишка", 1]]},
}


auto_state = {"on": True}  # автовыдача подарков, переключается в админ-панели


stats: dict = {}   # день -> {id игрока: {"n": круток, "u": username, "f": имя}}
totals: dict = {}  # за всё время: {id игрока: {"n": круток, "u": username, "f": имя}}
stats_cfg = {"period": "day", "every": 2, "limit": 10}  # настройки закреплённой статистики
pinned: dict[int, int] = {}  # чат -> id закреплённого сообщения со статистикой
# расход звёзд на автоматически выданные подарки
spent: dict = {"days": {}, "total": {"n": 0, "stars": 0, "by": {}}, "log": [], "synced": 0}
# бонус за серию круток без комбинации
bonus: dict = {
    "on": True, "every": 15, "chance": 10, "prize": "🧸 Мишка", "auto": True,
    "win_video": "", "lose_video": "",
}
streaks: dict[str, int] = {}  # id игрока -> крутки подряд без комбинации
# правила призов: название -> {"chance": % попадания в раунд, "daily": лимит в день, "total": лимит всего} (0 = без лимита)
click_rules: dict[str, dict[str, float]] = {}  # комбинация -> {приз: шанс при нажатии, %}
remind: dict = {"on": True, "minutes": 15, "text": REMIND_TEXT}  # напоминание, если никто не крутит
prize_rules: dict[str, dict] = {}
prize_wins: dict = {"days": {}, "total": {}}  # сколько раз выбит каждый приз
prize_unlock: dict[str, int] = {}
note_set: dict = {"text": "", "pos": "random", "count": 1, "chance": 100, "modes": ["jackpot", "lemon", "grapes", "bar"]}  # надпись рядом с пустой ячейкой  # приз -> при каком общем числе круток он вернётся в ячейки
meta: dict = {"spins": 0}          # сколько всего круток сделали игроки
store_state = {"dirty": False, "urgent": False, "last": 0.0, "safe": False, "keep": 0.0, "retry": 0.0}
data_msg = {"id": None}


def snapshot() -> dict:
    return {
        "settings": settings, "auto": auto_state["on"], "stats": stats,
        "totals": totals, "stats_cfg": stats_cfg, "pinned": pinned, "spent": spent,
        "bonus": bonus, "streaks": streaks, "prize_rules": prize_rules, "prize_wins": prize_wins,
        "prize_unlock": prize_unlock, "meta": meta, "click_rules": click_rules, "remind": remind,
        "note_set": note_set,
    }


def sanitize_mode(mode: str):
    """Приводит настройки комбинации к допустимым: ячеек 1..MAX_CELLS, призов не больше, чем ячеек."""
    cfg = settings[mode]
    cfg["cells"] = max(1, min(MAX_CELLS, int(cfg["cells"])))
    clean, left = [], cfg["cells"]
    for name, count in cfg["prizes"]:
        name = str(name).strip()[:60]
        count = min(int(count), left)
        if name and count > 0:
            clean.append([name, count])
            left -= count
    cfg["prizes"] = clean


def apply_data(data: dict):
    if "auto" in data:
        auto_state["on"] = bool(data["auto"])
    src = data.get("settings", data)
    for mode in settings:
        try:
            settings[mode]["cells"] = int(src[mode]["cells"])
            settings[mode]["prizes"] = [[str(n), int(c)] for n, c in src[mode]["prizes"]]
        except Exception:
            pass
    for mode in settings:
        sanitize_mode(mode)
    st = data.get("stats")
    if isinstance(st, dict):
        stats.clear()
        stats.update(st)
    tt = data.get("totals")
    if isinstance(tt, dict):
        totals.clear()
        totals.update(tt)
    elif stats and not totals:  # старые данные: собираем общий счётчик из дней
        for users in stats.values():
            for uid, r in users.items():
                a = totals.setdefault(uid, {"n": 0, "u": "", "f": ""})
                a["n"] += r["n"]
                a["u"] = r.get("u") or a["u"]
                a["f"] = r.get("f") or a["f"]
    cfg = data.get("stats_cfg")
    if isinstance(cfg, dict):
        if cfg.get("period") in ("day", "week", "month", "all"):
            stats_cfg["period"] = cfg["period"]
        for key, lo, hi in (("every", 1, 50), ("limit", 1, 30)):
            try:
                if lo <= int(cfg.get(key)) <= hi:
                    stats_cfg[key] = int(cfg[key])
            except Exception:
                pass
    sp = data.get("spent")
    if isinstance(sp, dict):
        try:
            t = sp.get("total") or {}
            spent["days"] = {
                str(d): {"n": int(v["n"]), "stars": int(v["stars"])}
                for d, v in (sp.get("days") or {}).items()
            }
            spent["total"] = {
                "n": int(t.get("n", 0)), "stars": int(t.get("stars", 0)),
                "by": {str(k): [int(v[0]), int(v[1])] for k, v in (t.get("by") or {}).items()},
            }
            spent["log"] = [e for e in (sp.get("log") or []) if isinstance(e, dict)][-200:]
            spent["synced"] = int(sp.get("synced") or 0)
        except Exception as e:
            log.warning("не удалось прочитать данные о расходе: %s", e)
    bn = data.get("bonus")
    if isinstance(bn, dict):
        try:
            bonus["on"] = bool(bn.get("on", bonus["on"]))
            bonus["auto"] = bool(bn.get("auto", bonus["auto"]))
            if 2 <= int(bn.get("every", 0)) <= 200:
                bonus["every"] = int(bn["every"])
            if 1 <= int(bn.get("chance", 0)) <= 100:
                bonus["chance"] = int(bn["chance"])
            bonus["prize"] = str(bn.get("prize") or bonus["prize"])[:60]
            bonus["win_video"] = str(bn.get("win_video") or "")
            bonus["lose_video"] = str(bn.get("lose_video") or "")
        except Exception as e:
            log.warning("не удалось прочитать настройки бонуса: %s", e)
    pr = data.get("prize_rules")
    if isinstance(pr, dict):
        prize_rules.clear()
        for name, r in pr.items():
            try:
                prize_rules[str(name)] = {
                    "chance": max(0, min(100, int(r.get("chance", 100)))),
                    "daily": max(0, int(r.get("daily", 0))),
                    "total": max(0, int(r.get("total", 0))),
                    "cooldown": max(0, int(r.get("cooldown", 0))),
                }
            except Exception:
                pass
    pw = data.get("prize_wins")
    if isinstance(pw, dict):
        try:
            prize_wins["days"] = {
                str(d): {str(n): int(c) for n, c in v.items()} for d, v in (pw.get("days") or {}).items()
            }
            prize_wins["total"] = {str(n): int(c) for n, c in (pw.get("total") or {}).items()}
        except Exception as e:
            log.warning("не удалось прочитать счётчики призов: %s", e)
    mt = data.get("meta")
    try:
        if isinstance(mt, dict):
            meta["spins"] = max(0, int(mt.get("spins", 0)))
        elif totals:  # старые данные: общее число круток берём из счётчиков игроков
            meta["spins"] = sum(int(r.get("n", 0)) for r in totals.values())
    except Exception:
        pass
    ns = data.get("note_set")
    if isinstance(ns, dict):
        try:
            note_set["text"] = str(ns.get("text") or "")[:40]
            if ns.get("pos") in ("left", "right", "random"):
                note_set["pos"] = ns["pos"]
            if 1 <= int(ns.get("count", 1)) <= MAX_CELLS:
                note_set["count"] = int(ns["count"])
            if 0 <= int(ns.get("chance", 100)) <= 100:
                note_set["chance"] = int(ns["chance"])
            if isinstance(ns.get("modes"), list):
                note_set["modes"] = [m for m in ns["modes"] if m in settings]
        except Exception as e:
            log.warning("не удалось прочитать настройки надписи: %s", e)
    pu = data.get("prize_unlock")
    if isinstance(pu, dict):
        prize_unlock.clear()
        for k, v in pu.items():
            try:
                prize_unlock[str(k)] = int(v)
            except Exception:
                pass
    sk = data.get("streaks")
    if isinstance(sk, dict):
        streaks.clear()
        for k, v in sk.items():
            try:
                if int(v) > 0:
                    streaks[str(k)] = int(v)
            except Exception:
                pass
    cr = data.get("click_rules")
    if isinstance(cr, dict):
        click_rules.clear()
        for mode, d in cr.items():
            if mode in settings and isinstance(d, dict):
                for name, x in d.items():
                    try:
                        if 0 <= float(x) <= 100:
                            click_rules.setdefault(mode, {})[str(name)] = float(x)
                    except Exception:
                        pass
    rm = data.get("remind")
    if isinstance(rm, dict):
        try:
            remind["on"] = bool(rm.get("on", True))
            if 1 <= int(rm.get("minutes", 15)) <= 1440:
                remind["minutes"] = int(rm["minutes"])
            remind["text"] = str(rm.get("text") or REMIND_TEXT)[:1000]
        except Exception as e:
            log.warning("не удалось прочитать настройки напоминания: %s", e)
    pn = data.get("pinned")
    if isinstance(pn, dict):
        pinned.clear()
        for k, v in pn.items():
            try:
                pinned[int(k)] = int(v)
            except Exception:
                pass


def mark_dirty(urgent: bool = False):
    store_state["dirty"] = True
    if urgent:
        store_state["urgent"] = True


def load_settings():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            apply_data(json.load(f))
    except Exception:
        pass


def save_settings():
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(snapshot(), f, ensure_ascii=False)
    except Exception:
        pass
    mark_dirty(urgent=True)


def total_prizes(mode: str) -> int:
    return sum(c for _, c in settings[mode]["prizes"])


def mention(user) -> str:
    return f'<a href="tg://user?id={user.id}">{html.escape(user.full_name)}</a>'


def click_slots(mode: str, name: str, count: int) -> int:
    """Если для приза задан шанс при нажатии, число ячеек выводится из него (с вероятностным округлением)."""
    x = click_rules.get(mode, {}).get(name)
    if x is None:
        return count
    exact = x * settings[mode]["cells"] / 100
    base = int(exact)
    return base + (1 if random.random() < exact - base else 0)


def make_cells(mode: str) -> list:
    cfg = settings[mode]
    cells = []
    left = cfg["cells"]
    for name, count in cfg["prizes"]:
        slots = min(prize_slots(name, click_slots(mode, name, count)), left)
        cells += [name] * slots
        left -= slots
    cells += [None] * (cfg["cells"] - len(cells))  # None = пустая ячейка
    random.shuffle(cells)
    return cells


def msg_link(chat, message_id: int) -> str | None:
    if chat.username:
        return f"https://t.me/{chat.username}/{message_id}"
    if str(chat.id).startswith("-100"):
        return f"https://t.me/c/{str(chat.id)[4:]}/{message_id}"
    return None


# ================== ПРИВЯЗКА К ЧАТУ ==================
async def leave(chat_id: int):
    try:
        await bot.leave_chat(chat_id)
    except Exception as e:
        log.warning("leave error %s: %s", chat_id, e)


@dp.message(Command("chatid"), F.chat.type.in_(GROUPS), ADM)
async def cmd_chatid(message: Message):
    await message.reply(f"ID этого чата: <code>{message.chat.id}</code>")


@dp.message(F.chat.type.in_(GROUPS), ~F.chat.id.in_(ALLOWED_CHAT_IDS))
async def guard_foreign_chat(message: Message):
    # чужой чат: если привязка настроена, бот выходит
    if ALLOWED_CHAT_IDS:
        await leave(message.chat.id)


@dp.my_chat_member(F.chat.type.in_(GROUPS))
async def on_added(upd: ChatMemberUpdated):
    if upd.new_chat_member.status in ("member", "administrator"):
        if ALLOWED_CHAT_IDS and upd.chat.id not in ALLOWED_CHAT_IDS:
            await leave(upd.chat.id)


# ================== АВТОВЫДАЧА ПОДАРКОВ (аккаунт-юзербот) ==================
# Ключевое слово в названии приза -> эмодзи подарка Telegram
GIFT_KEYWORDS = {
    "мишк": "🧸", "bear": "🧸", "роз": "🌹", "букет": "💐", "сердц": "❤",
    "подар": "🎁", "торт": "🎂", "ракет": "🚀", "шампан": "🍾",
    "кубок": "🏆", "кольц": "💍", "бриллиант": "💎", "алмаз": "💎",
}

ub: TelegramClient | None = None  # клиент аккаунта выдачи
gift_lock = asyncio.Lock()
_gifts_cache = {"t": 0.0, "items": []}


def err_text(e: Exception) -> str:
    return f"{type(e).__name__}: {str(e)[:150]}"


async def tg_call(req, timeout: float = 30):
    """Запрос к Telegram от имени аккаунта выдачи с таймаутом (чтобы ничто не зависало навсегда)."""
    return await asyncio.wait_for(ub(req), timeout)


def norm_emoji(e: str | None) -> str:
    return (e or "").replace("\ufe0f", "")


def gift_emoji(g) -> str | None:
    # эмодзи подарка лежит в атрибуте стикера (обычного или кастом-эмодзи)
    for a in getattr(getattr(g, "sticker", None), "attributes", None) or []:
        alt = getattr(a, "alt", None)
        if alt:
            return alt
    return None


async def start_userbot():
    """Подключает аккаунт выдачи: пробует SESSION_STRING, затем файл сессии после /login."""
    global ub
    candidates = []
    if SESSION_STRING:
        candidates.append(("переменной SESSION_STRING", SESSION_STRING))
    try:
        with open("session.txt", encoding="utf-8") as f:
            file_session = f.read().strip()
        if file_session and file_session != SESSION_STRING:
            candidates.append(("файла сессии", file_session))
    except Exception:
        pass
    if not (API_ID and API_HASH and candidates):
        log.warning("Аккаунт выдачи не подключён. Отправь боту /login в личке")
        return
    for source, session in candidates:
        client = TelegramClient(
            StringSession(session), API_ID, API_HASH,
            connection_retries=5, retry_delay=2, flood_sleep_threshold=30,
        )
        try:
            await asyncio.wait_for(client.connect(), 40)
            if not await asyncio.wait_for(client.is_user_authorized(), 20):
                log.warning("Сессия из %s недействительна", source)
                await client.disconnect()
                continue
            me = await asyncio.wait_for(client.get_me(), 20)
        except Exception as e:
            log.warning("Не удалось подключиться по сессии из %s: %s", source, err_text(e))
            try:
                await client.disconnect()
            except Exception:
                pass
            continue
        ub = client
        attach_handlers(client)
        log.info("Аккаунт выдачи подключён: %s", me.username or me.id)
        return
    log.warning("Ни одна сессия не подошла, создай новую: /login")


async def get_gifts() -> list:
    if _gifts_cache["items"] and time.time() - _gifts_cache["t"] < 600:
        return _gifts_cache["items"]
    res = await tg_call(GetStarGiftsRequest(hash=0))
    items = list(getattr(res, "gifts", None) or [])
    _gifts_cache.update(t=time.time(), items=items)
    return items


async def find_gift(prize: str):
    """Подбирает подарок по эмодзи или слову в названии приза."""
    low = prize.lower()
    want = next((norm_emoji(e) for k, e in GIFT_KEYWORDS.items() if k in low), None)
    found = []
    for g in await get_gifts():
        ge = norm_emoji(gift_emoji(g))
        if not ge or not hasattr(g, "stars"):
            continue
        if getattr(g, "sold_out", False) or getattr(g, "auction", False):
            continue
        if ge == want or ge in norm_emoji(prize):
            found.append(g)
    if not found:
        return None
    # сначала безлимитные, затем самые дешёвые
    found.sort(key=lambda g: (bool(getattr(g, "limited", False)), g.stars))
    return found[0]


async def resolve_peer(user, chat_id: int):
    """Находит игрока для аккаунта выдачи (аккаунт должен быть в этом чате)."""
    for ref in (user.id, user.username):
        if not ref:
            continue
        try:
            return await ub.get_input_entity(ref)
        except Exception:
            pass
    try:
        async def _search():
            async for u in ub.iter_participants(chat_id, search=user.first_name or "", limit=200):
                if u.id == user.id:
                    return await ub.get_input_entity(u)
            return None
        return await asyncio.wait_for(_search(), 25)
    except Exception as e:
        log.warning("participants error: %s", e)
    return None


REVIEW_PLAIN = re.sub(r"<[^>]+>", "", GIFT_TEXT_HTML)  # тот же текст без оформления
REVIEW_SHORT = f"Поздравляю с выигрышем! Отзыв со скриншотом: {REVIEW_USER}"
caption_state = {"i": 0}  # с какого варианта подписи начинать (последний рабочий)
# ошибки, при которых повторять отправку бессмысленно (закрыты ЛС, лимит Telegram и т.п.)
HARD_DM_ERRORS = ("PeerFlood", "UserPrivacyRestricted", "UserIsBlocked", "InputUserDeactivated", "UserDeactivated")


# ошибки, при которых повтор отправки подарка без оформления бессмысленен
HARD_GIFT_ERRORS = ("BALANCE", "PRIVACY", "FLOOD", "SOLD", "USAGE_LIMITED", "PEER_ID", "USER_", "PREMIUM")


async def send_review(peer) -> str | None:
    """Отправляет победителю текст про отзыв сразу после подарка.
    Возвращает None при успехе или причину ошибки."""
    last = "неизвестная ошибка"
    for attempt in range(3):
        try:
            await asyncio.wait_for(ub.send_message(peer, GIFT_TEXT_HTML, parse_mode="html"), 30)
            return None
        except FloodWaitError as e:
            last = f"лимит Telegram, ждать {e.seconds} сек"
            if e.seconds > 20:
                break
            await asyncio.sleep(e.seconds + 1)
        except Exception as e:
            last = f"{type(e).__name__}: {str(e)[:100]}"
            log.warning("dm error: %s", last)
            if any(k in type(e).__name__ for k in HARD_DM_ERRORS):
                break
            try:  # возможно, не прошло оформление: шлём тот же текст без него
                await asyncio.wait_for(ub.send_message(peer, REVIEW_PLAIN), 30)
                return None
            except Exception as e2:
                last = f"{type(e2).__name__}: {str(e2)[:100]}"
                if any(k in type(e2).__name__ for k in HARD_DM_ERRORS):
                    break
                await asyncio.sleep(1.5)
    return last


async def auto_gift(user, prize: str, chat_id: int) -> tuple[bool, str]:
    """Аккаунт выдачи покупает подарок за свои звёзды и отправляет игроку.
    Текст про отзыв идёт в подписи к подарку. Возвращает (успех, пояснение)."""
    if not auto_state["on"]:
        return False, "автовыдача выключена"
    if ub is None:
        return False, "аккаунт выдачи не подключён"
    async with gift_lock:
        try:
            gift = await find_gift(prize)
        except Exception as e:
            return False, f"не удалось получить список подарков: {err_text(e)}"
        if not gift:
            return False, "для этого приза нет подходящего подарка"
        peer = await resolve_peer(user, chat_id)
        if peer is None:
            return False, "аккаунт выдачи не видит игрока (его нет в чате или он не писал)"
        # подпись к подарку: от полной к простой, начиная с последней рабочей
        # (Telegram иногда отклоняет длинную или оформленную подпись: STARGIFT_MESSAGE_INVALID)
        cap_text, cap_entities = tl_html.parse(GIFT_TEXT_HTML)
        variants = [
            (cap_text, cap_entities, True),                  # с оформлением
            (REVIEW_PLAIN, [], True),                         # обычный текст
            (" ".join(REVIEW_PLAIN.split()), [], True),       # в одну строку
            (REVIEW_SHORT, [], True),                         # коротко
            (GIFT_NOTE, [], False),                           # минимум: текст про отзыв уйдёт отдельно
        ]
        last_err = ""
        for i in range(min(caption_state["i"], len(variants) - 1), len(variants)):
            text, ents, full = variants[i]
            try:
                invoice = InputInvoiceStarGift(
                    peer=peer,
                    gift_id=gift.id,
                    message=TextWithEntities(text=text, entities=ents),
                )
                form = await tg_call(GetPaymentFormRequest(invoice=invoice))
                await tg_call(SendStarsFormRequest(form_id=form.form_id, invoice=invoice), 45)
                log.info("Подарок %s отправлен игроку %s (подпись: вариант %s)", gift_emoji(gift), user.id, i + 1)
                caption_state["i"] = i
                try:
                    record_spent(gift_emoji(gift), int(gift.stars), user, prize)
                except Exception:
                    log.exception("не удалось записать расход")
                extra = ""
                if not full:  # в подписи только поздравление: текст про отзыв отдельным сообщением
                    err = await send_review(peer)
                    extra = ", текст про отзыв отправлен в личку" if err is None else f", текст про отзыв не доставлен ({err})"
                return True, f"{gift_emoji(gift) or ''} за {gift.stars} звёзд{extra}"
            except asyncio.TimeoutError:
                # ответа нет, а подарок мог уйти: повторять нельзя (двойная покупка)
                return False, "Telegram не ответил вовремя, подарок мог уйти: проверь вручную"
            except RPCError as e:
                last_err = str(e)[:200] or type(e).__name__
                log.warning("gift error (подпись %s): %s", i + 1, last_err)
                if any(k in last_err.upper() for k in HARD_GIFT_ERRORS):
                    break  # другая подпись ничего не изменит
            except Exception as e:  # сбой связи и прочее: тоже не повторяем
                log.warning("gift error: %s", err_text(e))
                return False, f"сбой связи ({err_text(e)}), подарок мог уйти: проверь вручную"
        return False, last_err or "подарок не отправлен"


# ================== ХРАНЕНИЕ В «ИЗБРАННОМ» АККАУНТА ВЫДАЧИ ==================
# Render Free стирает файлы при перезапуске, поэтому настройки и статистика
# сохраняются файлом в «Избранном» аккаунта выдачи и подгружаются при старте.
DATA_TAG = "#botdata"
save_lock = asyncio.Lock()


async def tagged_files(limit: int = 30) -> list:
    """Файлы с данными бота в «Избранном», от новых к старым."""
    out = []
    async for m in ub.iter_messages("me", search=DATA_TAG, limit=limit):
        if m.file and (m.message or "").strip() == DATA_TAG:
            out.append(m)
    return out


async def _storage_load() -> bool:
    files = await tagged_files(10)
    if not files:
        return False
    raw = await files[0].download_media(bytes)
    apply_data(json.loads(raw.decode("utf-8")))
    data_msg["id"] = files[0].id
    log.info("Настройки и статистика загружены из Избранного")
    return True


async def storage_load():
    """True: данные загружены. False: сохранённых данных нет (это нормально для нового аккаунта).
    None: загрузить не удалось. Тогда сохранение приостановлено, чтобы не затереть данные настройками по умолчанию."""
    if ub is None:
        return False
    try:
        found = await asyncio.wait_for(_storage_load(), 60)
    except Exception as e:
        log.warning("storage load error: %s", err_text(e))
        return None
    store_state["safe"] = True
    return found


async def prune_backups():
    """Оставляем 6 последних файлов с данными: это резервные копии для /restore."""
    try:
        for m in (await tagged_files(40))[6:]:
            await ub.delete_messages("me", [m.id])
    except Exception as e:
        log.warning("prune error: %s", err_text(e))


async def storage_save():
    if ub is None or not store_state["safe"]:
        return  # данные ещё не загружены: сохранять нельзя, иначе затрём их настройками по умолчанию
    async with save_lock:
        buf = io.BytesIO(json.dumps(snapshot(), ensure_ascii=False).encode("utf-8"))
        buf.name = "bot_data.json"
        new = await asyncio.wait_for(
            ub.send_file("me", buf, caption=DATA_TAG, force_document=True), 60
        )
        old, data_msg["id"] = data_msg["id"], new.id
        if not old:
            return
        if time.time() - store_state["keep"] >= 3600:
            store_state["keep"] = time.time()  # раз в час предыдущий файл остаётся как резервная копия
            await prune_backups()
        else:
            try:
                await ub.delete_messages("me", [old])
            except Exception:
                pass


async def storage_loop():
    while True:
        await asyncio.sleep(3)
        if ub is None:
            continue
        if not store_state["safe"]:  # загрузка не удалась: пробуем снова раз в 30 секунд
            if time.time() - store_state["retry"] >= 30:
                store_state["retry"] = time.time()
                await storage_load()
            continue
        if not store_state["dirty"]:
            continue
        wait = 3 if store_state["urgent"] else 30
        if time.time() - store_state["last"] < wait:
            continue
        store_state.update(dirty=False, urgent=False, last=time.time())
        try:
            await storage_save()
        except Exception as e:
            log.warning("storage save error: %s", err_text(e))
            store_state["dirty"] = True


@dp.message(Command("restore"), PRIV, ADM)
async def cmd_restore(message: Message):
    if ub is None:
        await message.answer("<b>Аккаунт выдачи не подключён</b>")
        return
    try:
        items = await asyncio.wait_for(tagged_files(30), 40)
    except Exception as e:
        await message.answer(f"<b>Не удалось получить копии:</b> {html.escape(err_text(e))}")
        return
    if not items:
        await message.answer("<b>В «Избранном» нет сохранённых копий</b>")
        return
    tz = now_local().tzinfo
    kb = InlineKeyboardBuilder()
    for m in items[:6]:
        when = m.date.astimezone(tz).strftime("%d.%m %H:%M")
        kb.button(text=f"{when} ({max(1, round(m.file.size / 1024))} КБ)", callback_data=f"rs:{m.id}")
    kb.adjust(1)
    await message.answer(
        "<b>Резервные копии настроек</b>\n\n<blockquote><i>Выбери копию, чтобы вернуть призы, статистику и "
        "настройки. Сверху самая свежая. Если после сбоя настройки сбросились, обычно нужна не самая "
        "верхняя копия, а предыдущая.</i></blockquote>",
        reply_markup=kb.as_markup(),
    )


@dp.callback_query(F.data.startswith("rs:"), ADM)
async def cb_restore(call: CallbackQuery):
    try:
        mid = int(call.data[3:])
        m = await asyncio.wait_for(ub.get_messages("me", ids=mid), 30)
        raw = await asyncio.wait_for(m.download_media(bytes), 60)
        apply_data(json.loads(raw.decode("utf-8")))
    except Exception as e:
        await call.answer(f"Не удалось: {err_text(e)}"[:190], show_alert=True)
        return
    store_state["safe"] = True
    mark_dirty(urgent=True)
    await call.answer("Восстановлено")
    await safe_edit(call.message, "<b>Данные восстановлены из копии</b>\n\n<i>Проверь призы в панели (/start).</i>")


# ================== СТАТИСТИКА КРУТОК ==================
PERIOD_TITLES = {
    "day": "за сегодня",
    "week": "за 7 дней",
    "month": "за 30 дней",
    "all": "за всё время",
}
PERIOD_BUTTONS = {"day": "День", "week": "Неделя", "month": "Месяц", "all": "Всё время"}
PERIOD_ALIASES = {
    "day": "day", "день": "day", "сегодня": "day", "today": "day",
    "week": "week", "неделя": "week", "7": "week",
    "month": "month", "месяц": "month", "30": "month",
    "all": "all", "все": "all", "всё": "all", "всего": "all",
}
spin_counter: dict[int, int] = {}   # крутки с прошлого обновления закреплённого сообщения
refreshing: set[int] = set()
last_edit: dict[int, float] = {}
last_top: dict[int, float] = {}


_tz = None


def now_local() -> datetime:
    global _tz
    if _tz is None:
        try:
            _tz = ZoneInfo(TIMEZONE)
        except Exception:
            log.warning("Часовой пояс %r не найден, использую UTC", TIMEZONE)
            _tz = timezone.utc
    return datetime.now(_tz)


def _bump(bucket: dict, user):
    rec = bucket.setdefault(str(user.id), {"n": 0, "u": "", "f": ""})
    rec["n"] += 1
    rec["u"] = user.username or ""
    rec["f"] = user.full_name


def record_spin(user):
    day = now_local().strftime("%Y-%m-%d")
    _bump(stats.setdefault(day, {}), user)
    _bump(totals, user)  # общий счётчик за всё время
    meta["spins"] += 1   # общее число круток (для «отбивки» призов)
    for old_day in sorted(stats)[:-31]:  # по дням храним 31 день
        stats.pop(old_day, None)
    mark_dirty()


def aggregate(period: str) -> dict:
    if period == "all":
        return totals
    days = {"day": 1, "week": 7, "month": 30}[period]
    cutoff = (now_local() - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    agg: dict = {}
    for day, users in stats.items():
        if day < cutoff:
            continue
        for uid, r in users.items():
            a = agg.setdefault(uid, {"n": 0, "u": "", "f": ""})
            a["n"] += r["n"]
            a["u"] = r.get("u") or a["u"]
            a["f"] = r.get("f") or a["f"]
    return agg


def top_text(period: str | None = None, limit: int | None = None) -> str:
    period = period if period in PERIOD_TITLES else stats_cfg["period"]
    limit = limit or stats_cfg["limit"]
    now = now_local()
    users = aggregate(period)
    head = f"<b>Топ круток {PERIOD_TITLES[period]}</b>"
    ranked = sorted(users.values(), key=lambda r: (-r["n"], r.get("f", "")))[:limit]
    if not ranked:
        return f"{head}\n\n<i>Пока никто не крутил.</i>"
    rows = []
    for i, r in enumerate(ranked, 1):
        name = html.escape(r["f"] or r["u"] or "?")
        if r["u"]:
            name += f" (@{html.escape(r['u'])})"
        rows.append(f"{i}. {name} — <b>{r['n']}</b>")
    total = sum(r["n"] for r in users.values())
    return (
        f"{head}\n\n<blockquote>" + "\n".join(rows) + "</blockquote>\n\n"
        f"<i>Всего круток: {total}, участников: {len(users)}</i>\n"
        f"<i>Обновлено: {now:%d.%m.%Y %H:%M}</i>"
    )


async def refresh_pinned(chat_id: int):
    """Обновляет закреплённое сообщение со статистикой (не чаще раза в 3 секунды)."""
    try:
        mid = pinned.get(chat_id)
        if not mid:
            return
        wait = 3 - (time.time() - last_edit.get(chat_id, 0))
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            await bot.edit_message_text(top_text(), chat_id=chat_id, message_id=mid)
        except TelegramBadRequest as e:
            msg = str(e).lower()
            if "not modified" in msg:
                pass
            elif "not found" in msg or "message_id_invalid" in msg or "can't be edited" in msg:
                pinned.pop(chat_id, None)  # сообщение удалили вручную
                mark_dirty(urgent=True)
            else:
                log.warning("refresh error: %s", e)
        except Exception as e:
            log.warning("refresh error: %s", e)
        last_edit[chat_id] = time.time()
    finally:
        refreshing.discard(chat_id)


def schedule_refresh(chat_id: int):
    if chat_id in refreshing or chat_id not in pinned:
        return
    refreshing.add(chat_id)
    spawn(refresh_pinned(chat_id))


def note_spin(chat_id: int):
    """Каждые N круток обновляет закреплённую статистику."""
    if chat_id not in pinned:
        return
    spin_counter[chat_id] = spin_counter.get(chat_id, 0) + 1
    if spin_counter[chat_id] >= stats_cfg["every"]:
        spin_counter[chat_id] = 0
        schedule_refresh(chat_id)


# ================== ИГРА В ГРУППЕ ==================
games: dict[str, dict] = {}
GAME_TTL = 6 * 3600  # через сколько секунд невостребованный джекпот сгорает


def cell_label(prize: str | None, chosen: bool = False) -> str:
    """Подпись открытой ячейки. Выбранная показывает приз, который выбили, остальные только эмодзи."""
    if isinstance(prize, tuple):  # надпись рядом с открытой ячейкой
        return prize[1][:20]
    if chosen:
        return "❌ Пусто" if prize is None else prize[:14]
    if prize is None:
        return "❌"
    m = re.match(r"[^\w\s]+", prize)  # эмодзи в начале названия
    return m.group(0)[:4] if m else prize[:8]


def reveal_markup(cells: list, chosen: int, styled: bool = True):
    """Все ячейки открыты: выбранная зелёная и подписана призом, остальные красные."""
    rows, row = [], []
    for i, c in enumerate(cells):
        extra = {"style": "success" if i == chosen else "danger"} if styled else {}
        row.append(InlineKeyboardButton(text=cell_label(c, i == chosen), callback_data="noop", **extra))
        if len(row) == 5:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def edit_reveal(msg, text: str, cells: list, chosen: int) -> bool:
    """Показывает итог с открытыми ячейками. Если Telegram не принял цвета кнопок, то без цветов."""
    if await safe_edit(msg, text, reply_markup=reveal_markup(cells, chosen)):
        return True
    return await safe_edit(msg, text, reply_markup=reveal_markup(cells, chosen, styled=False))


@dp.callback_query(F.data == "noop")
async def on_noop(call: CallbackQuery):
    await call.answer()


async def safe_edit(msg, text: str, **kw) -> bool:
    """Правит сообщение бота, не падая, если оно удалено или текст не изменился."""
    try:
        await msg.edit_text(text, **kw)
        return True
    except TelegramBadRequest as e:
        if "not modified" not in str(e).lower():
            log.warning("edit error: %s", e)
    except Exception as e:
        log.warning("edit error: %s", e)
    return False


@dp.message(F.dice.emoji == "🎰")
async def on_slot(message: Message):
    if message.chat.type not in GROUPS:
        return
    if message.chat.id not in ALLOWED_CHAT_IDS:  # только привязанный чат
        return
    if message.forward_origin is not None:       # пересланные крутки не считаются
        return
    user = message.from_user
    if not user or user.is_bot or message.sender_chat or message.via_bot:
        return
    if not READY.is_set():  # бот только запускается: ждём загрузки настроек
        try:
            await asyncio.wait_for(READY.wait(), 45)
        except asyncio.TimeoutError:
            return
    last_spin[message.chat.id] = time.time()  # напоминание отсчитывает паузу от последней крутки
    reminded.discard(message.chat.id)
    record_spin(user)         # считаем все крутки, не только выигрышные
    note_spin(message.chat.id)  # каждые N круток обновляется закреплённая статистика
    mode = COMBOS.get(message.dice.value)
    if not mode:  # комбинации нет: идёт серия для бонуса
        try:
            await bonus_progress(message, user)
        except Exception:
            log.exception("bonus_progress")
        return
    if streaks.pop(str(user.id), None) is not None:  # выбил комбинацию: серия начинается заново
        mark_dirty()
    combo_name = MODE_TITLES[mode]

    game_id = uuid.uuid4().hex[:8]
    cells = make_cells(mode)
    games[game_id] = {
        "owner": user.id, "cells": cells, "combo": combo_name, "t": time.time(),
        "note": dict(note_set) if mode in note_set["modes"] else None,
    }

    kb = InlineKeyboardBuilder()
    for i in range(len(cells)):
        kb.button(text="🎁", callback_data=f"pick:{game_id}:{i}")
    kb.adjust(5)

    if mode == "jackpot":
        head = (
            f"🎰 <b>Д Ж Е К П О Т</b> 🎰\n\n"
            f"<blockquote>🔥 <b>ДЖЕКПОТ, ПОЗДРАВЛЯЮ</b> {mention(user)}!</blockquote>"
        )
    else:
        head = (
            f"🎰 <b>{combo_name.upper()}</b> 🎰\n\n"
            f"<blockquote>🔥 <b>ПОЗДРАВЛЯЮ</b> {mention(user)}!</blockquote>"
        )
    try:
        await message.reply(
            f"{head}\n\n<i>Выбери одну из {len(cells)} ячеек и забери свой приз</i> 👇",
            reply_markup=kb.as_markup(),
        )
    except Exception as e:
        games.pop(game_id, None)
        log.warning("не удалось отправить джекпот: %s", e)


pending_done: dict[str, dict] = {}  # заявки на ручную выдачу: id -> данные игрока


async def notify_admins(call: CallbackQuery, prize: str, combo: str, auto_note: str, done: bool):
    user = call.from_user
    uname = f"@{user.username}" if user.username else "нет username"
    chat = call.message.chat
    link = msg_link(chat, call.message.message_id)
    text = (
        "<b>Заявка на выдачу</b>\n\n"
        f"<blockquote><b>Игрок:</b> {mention(user)} ({html.escape(uname)})\n"
        f"<b>ID:</b> <code>{user.id}</code>\n"
        f"<b>Комбинация:</b> {html.escape(combo)}\n"
        f"<b>Приз:</b> {html.escape(prize)}\n"
        f"<b>Чат:</b> {html.escape(chat.title or str(chat.id))}</blockquote>\n\n"
        f"<i>{html.escape(auto_note)}</i>"
    )
    if link:
        text += f'\n\n<a href="{link}">Перейти к сообщению</a>'
    kb = InlineKeyboardBuilder()
    if not done:
        req_id = uuid.uuid4().hex[:8]
        pending_done[req_id] = {
            "user": {"id": user.id, "username": user.username, "first_name": user.first_name},
            "chat_id": chat.id,
        }
        while len(pending_done) > 500:  # не копим бесконечно
            pending_done.pop(next(iter(pending_done)))
        kb.button(text="Выдано", callback_data=f"done:{req_id}")
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text, reply_markup=None if done else kb.as_markup())
        except Exception as e:  # админ не нажимал /start у бота
            log.warning("notify error %s: %s", admin_id, e)


@dp.callback_query(F.data.startswith("pick:"))
async def on_pick(call: CallbackQuery):
    try:
        _, game_id, idx_raw = call.data.split(":")
        idx = int(idx_raw)
    except ValueError:
        await call.answer()
        return
    game = games.get(game_id)
    if not game:
        await call.answer("Игра устарела или уже сыграна.", show_alert=True)
        return
    if call.from_user.id != game["owner"]:
        await call.answer("Это не твой приз 😉", show_alert=True)
        return
    if not 0 <= idx < len(game["cells"]):
        await call.answer()
        return

    prize = game["cells"][idx]
    cells = game["cells"]
    del games[game_id]  # одна попытка, повторно подарок не уйдёт
    await call.answer()
    msg = call.message
    if msg is None:
        return

    # приз закрыт отбивкой: в этой ячейке его нет, он переезжает в другую пустую ячейку
    if prize is not None and lock_left(prize) > 0:
        cells[idx] = None
        free = [i for i, c in enumerate(cells) if c is None and i != idx]
        if free:
            cells[random.choice(free)] = prize
        prize = None  # дальше идёт обычный путь «Пусто», приз никому не выдаётся

    note = game.get("note")
    if prize is None and note and note["text"] and random.random() * 100 < note["chance"]:
        empty = [j for j in range(len(cells)) if j != idx and cells[j] is None]
        if note["pos"] == "left":
            cand = sorted((j for j in empty if j < idx), reverse=True)
        elif note["pos"] == "right":
            cand = sorted(j for j in empty if j > idx)
        else:
            random.shuffle(empty)
            cand = empty
        for j in cand[: note["count"]]:
            cells[j] = ("note", note["text"])
    if prize is None:
        await edit_reveal(
            msg,
            f"<b>Пусто</b>\n\n"
            f"<blockquote>{mention(call.from_user)} открыл пустую ячейку</blockquote>",
            cells, idx,
        )
        return

    record_prize_win(prize)
    try:
        ok, info = await auto_gift(call.from_user, prize, msg.chat.id)
    except Exception as e:  # что бы ни случилось, игрок не должен остаться без приза
        log.exception("auto_gift crashed")
        ok, info = False, f"внутренняя ошибка: {err_text(e)}"
    head = (
        f"🎉 <b>ПРИЗ ВЫБИТ!</b> 🎉\n\n"
        f"<blockquote>{mention(call.from_user)} выбил: <b><u>{html.escape(prize)}</u></b></blockquote>\n\n"
    )
    if ok:
        await edit_reveal(msg, head + "🎁 <i>Приз отправлен автоматически</i>", cells, idx)
        await notify_admins(call, prize, game["combo"], f"Выдано автоматически: {info}", done=True)
    else:
        # автовыдача не сработала: вручную, как раньше
        await edit_reveal(msg, head + f"🔔 {PRIZE_GIVER}, <i>выдай приз!</i> 🎁", cells, idx)
        await notify_admins(call, prize, game["combo"], f"Автовыдача не сработала: {info}", done=False)


# ================== АДМИН-ПАНЕЛЬ (личка) ==================
def valid_mode(mode: str) -> str:
    return mode if mode in settings else "jackpot"


class Edit(StatesGroup):
    cells = State()
    prize = State()
    prizes_all = State()
    bonus_prize = State()
    bonus_video = State()
    cooldown = State()
    click_value = State()
    remind_text = State()
    note = State()


def main_text() -> str:
    lines = []
    for mode, title in MODE_TITLES.items():
        cfg = settings[mode]
        lines.append(
            f"<b>{title}:</b> {cfg['cells']} ячеек, призов: {total_prizes(mode)}"
        )
    lines.append(f"<b>Автовыдача:</b> {'включена' if auto_state['on'] else 'выключена'}")
    return (
        "<b>Панель управления</b>\n\n"
        "<blockquote>" + "\n".join(lines) + "</blockquote>\n\n"
        "<i>Выбери раздел для настройки</i>"
    )


def main_kb():
    kb = InlineKeyboardBuilder()
    for mode, title in MODE_TITLES.items():
        kb.button(text=title, callback_data=f"adm:m:{mode}")
    kb.button(
        text=f"Автовыдача: {'выключить' if auto_state['on'] else 'включить'}",
        callback_data="adm:auto",
    )
    kb.button(text="Статистика круток", callback_data="adm:stats")
    kb.button(text="Расход звёзд", callback_data="adm:spent")
    kb.button(text="Бонус за серию круток", callback_data="adm:bonus")
    kb.button(text="Лимиты и шанс призов", callback_data="adm:lim")
    kb.button(text="Шанс при нажатии", callback_data="adm:ck")
    kb.button(text="Надписи рядом", callback_data="adm:ntm")
    kb.button(text="Напоминание в чате", callback_data="adm:remind")
    kb.adjust(1)
    return kb.as_markup()


def mode_text(mode: str) -> str:
    cfg = settings[mode]
    prizes = "\n".join(
        f"{html.escape(n)} × {c}" for n, c in cfg["prizes"]
    ) or "<i>нет призов</i>"
    empty = cfg["cells"] - total_prizes(mode)
    return (
        f"<b>{MODE_TITLES[mode]}</b>\n\n"
        f"<blockquote><b>Ячеек:</b> {cfg['cells']}\n<b>Пустых:</b> {empty}</blockquote>\n\n"
        f"<b>Призы:</b>\n<blockquote>{prizes}</blockquote>"
    )


def mode_kb(mode: str):
    kb = InlineKeyboardBuilder()
    kb.button(text="Количество ячеек", callback_data=f"adm:cells:{mode}")
    kb.button(text="Задать призы списком", callback_data=f"adm:all:{mode}")
    kb.button(text="Добавить приз", callback_data=f"adm:add:{mode}")
    kb.button(text="Удалить приз", callback_data=f"adm:del:{mode}")
    kb.button(text="Очистить все призы", callback_data=f"adm:clear:{mode}")
    kb.button(text="Назад", callback_data="adm:menu")
    kb.adjust(1)
    return kb.as_markup()


def note_text() -> str:
    pos = {"left": "слева", "right": "справа", "random": "случайно"}[note_set["pos"]]
    modes = ", ".join(MODE_TITLES[m] for m in note_set["modes"]) or "нигде"
    text = html.escape(note_set["text"]) if note_set["text"] else "<i>не задан</i>"
    return (
        "<b>Надпись рядом с пустой ячейкой</b>\n\n<blockquote>"
        f"<b>Текст:</b> {text}\n"
        f"<b>Где:</b> {pos}\n"
        f"<b>Ячеек с текстом:</b> {note_set['count']}\n"
        f"<b>Шанс появления:</b> {note_set['chance']}%\n"
        f"<b>Комбинации:</b> {modes}</blockquote>\n\n"
        "<i>Появляется, когда игрок открывает пустую ячейку. Текст не привязан к призу.</i>"
    )


def note_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="Задать текст", callback_data="adm:nt:t")
    for key, title in (("left", "Слева"), ("right", "Справа"), ("random", "Случайно")):
        kb.button(text=("• " if note_set["pos"] == key else "") + title, callback_data=f"adm:nt:p:{key}")
    for n in (1, 2, 3, 5):
        kb.button(text=("• " if note_set["count"] == n else "") + f"{n} шт.", callback_data=f"adm:nt:n:{n}")
    for n in (100, 50, 25):
        kb.button(text=("• " if note_set["chance"] == n else "") + f"шанс {n}%", callback_data=f"adm:nt:c:{n}")
    for mode, title in MODE_TITLES.items():
        mark = "✅ " if mode in note_set["modes"] else "❌ "
        kb.button(text=mark + title, callback_data=f"adm:nt:m:{mode}")
    kb.button(text="Назад", callback_data="adm:menu")
    kb.adjust(1, 3, 4, 3, 4, 1)
    return kb.as_markup()


@dp.message(Command("notes"), PRIV, ADM)
async def cmd_notes(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(note_text(), reply_markup=note_kb())


@dp.callback_query(F.data == "adm:ntm", ADM)
async def adm_ntm(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await safe_edit(call.message, note_text(), reply_markup=note_kb())
    await call.answer()


@dp.callback_query(F.data.startswith("adm:nt:"), ADM)
async def adm_nt(call: CallbackQuery, state: FSMContext):
    parts = call.data.split(":")
    action = parts[2] if len(parts) > 2 else ""
    val = parts[3] if len(parts) > 3 else ""
    if action == "t":
        await state.set_state(Edit.note)
        kb = InlineKeyboardBuilder()
        kb.button(text="Отмена", callback_data="adm:ntm")
        await safe_edit(
            call.message,
            "<b>Текст надписи</b>\n\n<blockquote><i>Отправь текст, до 40 символов. Отправь «-», чтобы убрать.</i></blockquote>",
            reply_markup=kb.as_markup(),
        )
        await call.answer()
        return
    await state.clear()
    if action == "p" and val in ("left", "right", "random"):
        note_set["pos"] = val
    elif action == "n" and val.isdigit() and 1 <= int(val) <= MAX_CELLS:
        note_set["count"] = int(val)
    elif action == "c" and val.isdigit() and 0 <= int(val) <= 100:
        note_set["chance"] = int(val)
    elif action == "m" and val in settings:
        if val in note_set["modes"]:
            note_set["modes"].remove(val)
        else:
            note_set["modes"].append(val)
    else:
        await call.answer()
        return
    mark_dirty(urgent=True)
    await safe_edit(call.message, note_text(), reply_markup=note_kb())
    await call.answer()


def cancel_kb(mode: str):
    kb = InlineKeyboardBuilder()
    kb.button(text="Отмена", callback_data=f"adm:m:{mode}")
    return kb.as_markup()


@dp.message(CommandStart(), PRIV, ADM)
@dp.message(Command("admin"), PRIV, ADM)
async def adm_start(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(main_text(), reply_markup=main_kb())


@dp.message(CommandStart(), PRIV)
async def non_admin_start(message: Message):
    await message.answer("<i>Этот бот работает в группах.</i>")


@dp.callback_query(F.data == "adm:menu", ADM)
async def adm_menu(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.message.edit_text(main_text(), reply_markup=main_kb())
    await call.answer()


@dp.callback_query(F.data == "adm:auto", ADM)
async def adm_auto(call: CallbackQuery):
    auto_state["on"] = not auto_state["on"]
    save_settings()
    await call.message.edit_text(main_text(), reply_markup=main_kb())
    await call.answer("Автовыдача включена" if auto_state["on"] else "Автовыдача выключена")


@dp.message(Command("gifts"), PRIV, ADM)
async def adm_gifts(message: Message):
    if ub is None:
        await message.answer("<b>Аккаунт выдачи не подключён</b>")
        return
    try:
        gifts = await get_gifts()
    except Exception as e:
        await message.answer(f"<b>Ошибка:</b> {html.escape(str(e)[:200])}")
        return
    rows = [
        f"{gift_emoji(g) or '?'} — {g.stars} звёзд" + (" (лимит.)" if getattr(g, "limited", False) else "")
        for g in gifts if hasattr(g, "stars") and not getattr(g, "sold_out", False)
    ]
    await message.answer(
        "<b>Доступные подарки</b>\n\n<blockquote>" + "\n".join(rows[:60]) + "</blockquote>"
    )


@dp.message(Command("balance"), PRIV, ADM)
async def adm_balance(message: Message):
    if ub is None:
        await message.answer("<b>Аккаунт выдачи не подключён</b>")
        return
    try:
        res = await tg_call(GetStarsStatusRequest(peer=InputPeerSelf()))
        bal = getattr(res.balance, "amount", res.balance)
    except Exception as e:
        await message.answer(f"<b>Ошибка:</b> {html.escape(str(e)[:200])}")
        return
    await message.answer(f"<b>Баланс аккаунта выдачи:</b> {bal} звёзд")


@dp.callback_query(F.data.startswith("adm:m:"), ADM)
async def adm_mode(call: CallbackQuery, state: FSMContext):
    await state.clear()
    mode = valid_mode(call.data.split(":")[2])
    await call.message.edit_text(mode_text(mode), reply_markup=mode_kb(mode))
    await call.answer()


@dp.callback_query(F.data.startswith("adm:cells:"), ADM)
async def adm_cells(call: CallbackQuery, state: FSMContext):
    mode = valid_mode(call.data.split(":")[2])
    await state.update_data(mode=mode)
    await state.set_state(Edit.cells)
    low = max(1, total_prizes(mode))
    await call.message.edit_text(
        f"<b>{MODE_TITLES[mode]}: количество ячеек</b>\n\n"
        f"<blockquote><i>Отправь число от {low} до {MAX_CELLS}.\n"
        f"Сейчас: {settings[mode]['cells']}. Ячейки без приза будут пустыми.</i></blockquote>",
        reply_markup=cancel_kb(mode),
    )
    await call.answer()


@dp.message(Edit.cells, PRIV, ADM, F.text, ~F.text.startswith("/"))
async def adm_cells_input(message: Message, state: FSMContext):
    mode = valid_mode((await state.get_data()).get("mode", "jackpot"))
    try:
        n = int((message.text or "").strip())
    except ValueError:
        await message.answer("<b>Нужно целое число</b>")
        return
    low = max(1, total_prizes(mode))
    if n < low or n > MAX_CELLS:
        await message.answer(
            f"<b>Допустимо от {low} до {MAX_CELLS}</b>\n"
            "<blockquote><i>Призов больше, чем ячеек? Удали лишние призы.</i></blockquote>"
        )
        return
    settings[mode]["cells"] = n
    save_settings()
    await state.clear()
    await message.answer(mode_text(mode), reply_markup=mode_kb(mode))


@dp.callback_query(F.data.startswith("adm:add:"), ADM)
async def adm_add(call: CallbackQuery, state: FSMContext):
    mode = valid_mode(call.data.split(":")[2])
    free = settings[mode]["cells"] - total_prizes(mode)
    if free <= 0:
        await call.answer("Все ячейки заняты призами. Увеличь число ячеек.", show_alert=True)
        return
    await state.update_data(mode=mode)
    await state.set_state(Edit.prize)
    await call.message.edit_text(
        f"<b>{MODE_TITLES[mode]}: добавить приз</b>\n\n"
        "<blockquote><i>Отправь название и количество, например:\n"
        "Мишка 1\n🌹 Роза 2\n"
        "Если количество не указано, будет 1.\n"
        f"Свободных ячеек: {free}</i></blockquote>",
        reply_markup=cancel_kb(mode),
    )
    await call.answer()


def parse_prize(text: str):
    text = text.strip()
    parts = text.rsplit(None, 1)
    if len(parts) == 2 and parts[1].isdigit():
        return parts[0].strip(), int(parts[1])
    return text, 1


@dp.message(Edit.prize, PRIV, ADM, F.text, ~F.text.startswith("/"))
async def adm_add_input(message: Message, state: FSMContext):
    mode = valid_mode((await state.get_data()).get("mode", "jackpot"))
    name, count = parse_prize(message.text or "")
    free = settings[mode]["cells"] - total_prizes(mode)
    if not name or count < 1:
        await message.answer("<b>Неверный формат</b>\n<blockquote><i>Пример: Мишка 1</i></blockquote>")
        return
    if count > free:
        await message.answer(f"<b>Не хватает ячеек</b>\n<blockquote><i>Свободно: {free}</i></blockquote>")
        return
    for p in settings[mode]["prizes"]:
        if p[0] == name:
            p[1] += count
            break
    else:
        settings[mode]["prizes"].append([name, count])
    save_settings()
    await state.clear()
    await message.answer(mode_text(mode), reply_markup=mode_kb(mode))


@dp.callback_query(F.data.startswith("adm:del:"), ADM)
async def adm_del(call: CallbackQuery):
    mode = valid_mode(call.data.split(":")[2])
    if not settings[mode]["prizes"]:
        await call.answer("Призов нет", show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    for i, (n, c) in enumerate(settings[mode]["prizes"]):
        kb.button(text=f"{n} × {c}", callback_data=f"adm:rm:{mode}:{i}")
    kb.button(text="Назад", callback_data=f"adm:m:{mode}")
    kb.adjust(1)
    await call.message.edit_text(
        f"<b>{MODE_TITLES[mode]}: удалить приз</b>\n\n<i>Выбери приз:</i>",
        reply_markup=kb.as_markup(),
    )
    await call.answer()


@dp.callback_query(F.data.startswith("adm:rm:"), ADM)
async def adm_rm(call: CallbackQuery):
    _, _, mode, i = call.data.split(":")
    mode = valid_mode(mode)
    try:
        i = int(i)
    except ValueError:
        await call.answer()
        return
    if 0 <= i < len(settings[mode]["prizes"]):
        settings[mode]["prizes"].pop(i)
        save_settings()
    await call.message.edit_text(mode_text(mode), reply_markup=mode_kb(mode))
    await call.answer("Удалено")


@dp.callback_query(F.data.startswith("adm:clear:"), ADM)
async def adm_clear(call: CallbackQuery):
    mode = valid_mode(call.data.split(":")[2])
    settings[mode]["prizes"] = []
    save_settings()
    await call.message.edit_text(mode_text(mode), reply_markup=mode_kb(mode))
    await call.answer("Призы очищены")


@dp.callback_query(F.data.startswith("done"), ADM)
async def adm_done(call: CallbackQuery):
    req_id = call.data.split(":", 1)[1] if ":" in call.data else ""
    info = pending_done.pop(req_id, None)  # None: уже нажали или бот перезапускался
    note = ""
    if info and ub is not None:
        peer = await resolve_peer(SimpleNamespace(**info["user"]), info["chat_id"])
        if peer is None:
            note = "Текст про отзыв не отправлен: аккаунт выдачи не видит игрока"
        else:
            err = await send_review(peer)
            note = "Текст про отзыв отправлен игроку" if err is None else f"Текст про отзыв не отправлен: {err}"
    if call.message is None:
        await call.answer("Отмечено")
        return
    text = (getattr(call.message, "html_text", None) or "") + "\n\n<b>Выдано</b>"
    if note:
        text += f"\n<i>{html.escape(note)}</i>"
    await safe_edit(call.message, text)
    await call.answer()


# ================== ДОПОЛНИТЕЛЬНЫЕ КОМАНДЫ АДМИНА ==================
service_msgs: list = []  # последние сообщения от Telegram (коды входа)
last_pw = {"pw": ""}     # пароль 2FA, введённый при /login (только в памяти)


async def on_service_msg(event):
    if event.chat_id != 777000:
        return
    service_msgs.append({"t": time.time(), "text": event.raw_text or ""})
    del service_msgs[:-5]


def attach_handlers(client: TelegramClient):
    client.add_event_handler(on_service_msg, events.NewMessage(incoming=True, chats=777000))


async def delete_later(msg: Message, sec: int = 60):
    await asyncio.sleep(sec)
    try:
        await msg.delete()
    except Exception:
        pass


@dp.message(Command("code"), PRIV, ADM)
async def adm_code(message: Message):
    if ub is None:
        await message.answer("<b>Аккаунт выдачи не подключён</b>")
        return
    text = None
    fresh = [m for m in service_msgs if time.time() - m["t"] < 1800]
    if fresh:
        text = fresh[-1]["text"]
    else:
        try:
            msgs = await asyncio.wait_for(ub.get_messages(777000, limit=1), 20)
            if msgs:
                text = msgs[0].message
        except Exception as e:
            log.warning("service chat error: %s", e)
    if not text:
        await message.answer(
            "<b>Сообщений от Telegram нет</b>\n"
            "<blockquote><i>Запроси вход на нужном устройстве и повтори /code.</i></blockquote>"
        )
        return
    found = re.search(r"\b\d{5,6}\b", text)
    code = f"\n\n<b>Код:</b> <code>{found.group(0)}</code>" if found else ""
    sent = await message.answer(
        f"<b>Последнее сообщение от Telegram</b>\n\n<blockquote>{html.escape(text[:500])}</blockquote>{code}\n\n"
        "<i>Сообщение удалится через минуту.</i>"
    )
    spawn(delete_later(sent))


@dp.message(Command("2fa"), PRIV, ADM)
async def adm_2fa(message: Message):
    pw = ACCOUNT_2FA or last_pw["pw"]
    if not pw:
        await message.answer(
            "<b>Пароль не сохранён</b>\n"
            "<blockquote><i>Добавь переменную ACCOUNT_2FA в Render, и бот будет его показывать.</i></blockquote>"
        )
        return
    sent = await message.answer(
        f"<b>Пароль 2FA:</b> <code>{html.escape(pw)}</code>\n\n<i>Сообщение удалится через минуту.</i>"
    )
    spawn(delete_later(sent))


@dp.message(Command("top"))
async def cmd_top(message: Message, command: CommandObject):
    """Топ круток: в привязанном чате для всех, в личке только для админов."""
    chat = message.chat
    is_admin = bool(message.from_user and message.from_user.id in ADMIN_IDS)
    if chat.type in GROUPS:
        if chat.id not in ALLOWED_CHAT_IDS:
            return
        if not is_admin:  # защита от флуда: не чаще раза в 10 секунд
            if time.time() - last_top.get(chat.id, 0) < 10:
                return
            last_top[chat.id] = time.time()
    elif not is_admin:
        return
    arg = (command.args or "").strip().lower()
    period = PERIOD_ALIASES.get(arg) if arg else None
    if arg and not period:
        await message.answer(
            "<b>Период:</b> <code>/top</code>, <code>/top неделя</code>, "
            "<code>/top месяц</code>, <code>/top все</code>"
        )
        return
    await message.answer(top_text(period))


@dp.message(Command("pintop"), F.chat.type.in_(GROUPS), ADM)
async def cmd_pintop(message: Message, command: CommandObject):
    chat_id = message.chat.id
    if chat_id not in ALLOWED_CHAT_IDS:
        return
    arg = (command.args or "").strip().lower()
    if arg:
        period = PERIOD_ALIASES.get(arg)
        if not period:
            await message.answer("<b>Период:</b> день, неделя, месяц или все")
            return
        stats_cfg["period"] = period
    old = pinned.pop(chat_id, None)
    if old:
        try:
            await bot.unpin_chat_message(chat_id, old)
        except Exception:
            pass
    sent = await message.answer(top_text())
    pinned[chat_id] = sent.message_id
    spin_counter[chat_id] = 0
    mark_dirty(urgent=True)
    try:
        await bot.pin_chat_message(chat_id, sent.message_id, disable_notification=True)
    except Exception as e:
        log.warning("pin error: %s", e)
        await message.answer(
            "<b>Не удалось закрепить</b>\n"
            "<blockquote><i>Дай боту право закреплять сообщения (админ-права). "
            "Статистика всё равно будет обновляться в этом сообщении.</i></blockquote>"
        )


@dp.message(Command("unpintop"), F.chat.type.in_(GROUPS), ADM)
async def cmd_unpintop(message: Message):
    chat_id = message.chat.id
    mid = pinned.pop(chat_id, None)
    mark_dirty(urgent=True)
    if not mid:
        await message.answer("<i>Закреплённой статистики в этом чате нет.</i>")
        return
    try:
        await bot.unpin_chat_message(chat_id, mid)
    except Exception:
        pass
    await message.answer("<b>Статистика откреплена</b>, автообновление выключено.")


def stats_kb(period: str):
    kb = InlineKeyboardBuilder()
    for p, t in PERIOD_BUTTONS.items():
        kb.button(text=("• " if p == period else "") + t, callback_data=f"adm:stats:{p}")
    kb.button(text="Настройки статистики", callback_data="adm:sset")
    kb.button(text="Назад", callback_data="adm:menu")
    kb.adjust(2, 2, 1, 1)
    return kb.as_markup()


@dp.callback_query(F.data.startswith("adm:stats"), ADM)
async def adm_stats(call: CallbackQuery):
    parts = call.data.split(":")
    period = parts[2] if len(parts) > 2 and parts[2] in PERIOD_TITLES else stats_cfg["period"]
    try:
        await call.message.edit_text(top_text(period), reply_markup=stats_kb(period))
        await call.answer()
    except Exception:
        await call.answer("Без изменений")


def sset_text() -> str:
    return (
        "<b>Настройки статистики</b>\n\n"
        f"<blockquote><b>Период в закреплённом сообщении:</b> {PERIOD_TITLES[stats_cfg['period']]}\n"
        f"<b>Обновление:</b> каждые {stats_cfg['every']} крутки\n"
        f"<b>Игроков в топе:</b> {stats_cfg['limit']}\n"
        f"<b>Закреплено в чатах:</b> {len(pinned)}</blockquote>\n\n"
        "<i>Закрепить статистику в чате: команда /pintop (админ в чате). "
        "Открепить: /unpintop. Топ для всех: /top, /top неделя, /top месяц, /top все.</i>"
    )


def sset_kb():
    kb = InlineKeyboardBuilder()
    for p, t in PERIOD_BUTTONS.items():
        mark = "• " if stats_cfg["period"] == p else ""
        kb.button(text=f"{mark}{t}", callback_data=f"adm:sp:period:{p}")
    for n in (1, 2, 3, 5, 10):
        mark = "• " if stats_cfg["every"] == n else ""
        kb.button(text=f"{mark}каждые {n}", callback_data=f"adm:sp:every:{n}")
    for n in (5, 10, 15, 20):
        mark = "• " if stats_cfg["limit"] == n else ""
        kb.button(text=f"{mark}топ {n}", callback_data=f"adm:sp:limit:{n}")
    kb.button(text="Обновить закреплённое", callback_data="adm:sref")
    kb.button(text="Назад", callback_data="adm:stats")
    kb.adjust(2, 2, 3, 2, 2, 1, 1)
    return kb.as_markup()


@dp.callback_query(F.data == "adm:sset", ADM)
async def adm_sset(call: CallbackQuery):
    await call.message.edit_text(sset_text(), reply_markup=sset_kb())
    await call.answer()


@dp.callback_query(F.data == "adm:sref", ADM)
async def adm_sref(call: CallbackQuery):
    for chat_id in list(pinned):
        schedule_refresh(chat_id)
    await call.answer("Обновляю" if pinned else "Нет закреплённых сообщений")


@dp.callback_query(F.data.startswith("adm:sp:"), ADM)
async def adm_sp(call: CallbackQuery):
    _, _, key, val = call.data.split(":")
    if key == "period" and val in PERIOD_TITLES:
        stats_cfg["period"] = val
    elif key == "every" and val.isdigit() and 1 <= int(val) <= 50:
        stats_cfg["every"] = int(val)
    elif key == "limit" and val.isdigit() and 1 <= int(val) <= 30:
        stats_cfg["limit"] = int(val)
    else:
        await call.answer()
        return
    mark_dirty(urgent=True)
    for chat_id in list(pinned):  # закреплённое сообщение сразу показывает новый период
        schedule_refresh(chat_id)
    try:
        await call.message.edit_text(sset_text(), reply_markup=sset_kb())
    except Exception:
        pass
    await call.answer("Сохранено")


@dp.callback_query(F.data.startswith("adm:all:"), ADM)
async def adm_all(call: CallbackQuery, state: FSMContext):
    mode = valid_mode(call.data.split(":")[2])
    await state.update_data(mode=mode)
    await state.set_state(Edit.prizes_all)
    await call.message.edit_text(
        f"<b>{MODE_TITLES[mode]}: задать призы списком</b>\n\n"
        "<blockquote><i>Отправь все призы, каждый с новой строки, например:\n"
        "🧸 Мишка 20\n🌹 Роза 5\n"
        f"Старые призы заменятся. Ячеек сейчас: {settings[mode]['cells']}.</i></blockquote>",
        reply_markup=cancel_kb(mode),
    )
    await call.answer()


@dp.message(Edit.prizes_all, PRIV, ADM, F.text, ~F.text.startswith("/"))
async def adm_all_input(message: Message, state: FSMContext):
    mode = valid_mode((await state.get_data()).get("mode", "jackpot"))
    merged: dict[str, int] = {}
    for line in (message.text or "").splitlines():
        if not line.strip():
            continue
        name, count = parse_prize(line)
        if not name or count < 1:
            await message.answer("<b>Неверный формат</b>\n<blockquote><i>Пример: Мишка 20</i></blockquote>")
            return
        merged[name] = merged.get(name, 0) + count
    total = sum(merged.values())
    cells = settings[mode]["cells"]
    if total > cells:
        await message.answer(
            f"<b>Призов {total}, а ячеек {cells}</b>\n"
            "<blockquote><i>Увеличь число ячеек или убери часть призов.</i></blockquote>"
        )
        return
    settings[mode]["prizes"] = [[n, c] for n, c in merged.items()]
    save_settings()
    await state.clear()
    await message.answer(mode_text(mode), reply_markup=mode_kb(mode))


# ================== ВХОД В АККАУНТ ВЫДАЧИ ПРЯМО В БОТЕ ==================
class Login(StatesGroup):
    phone = State()
    code = State()
    password = State()


login_tmp: dict[int, dict] = {}


async def drop_login(uid: int):
    data = login_tmp.pop(uid, None)
    if data:
        try:
            await data["client"].disconnect()
        except Exception:
            pass


@dp.message(Command("cancel"), PRIV, ADM)
async def login_cancel(message: Message, state: FSMContext):
    await drop_login(message.from_user.id)
    await state.clear()
    await message.answer("<i>Отменено.</i>")


@dp.message(Command("login"), PRIV, ADM)
async def login_start(message: Message, state: FSMContext):
    if not (API_ID and API_HASH):
        await message.answer(
            "<b>Сначала добавь API_ID и API_HASH в переменные Render</b>\n"
            "<blockquote><i>Их можно взять на my.telegram.org</i></blockquote>"
        )
        return
    await drop_login(message.from_user.id)
    await state.set_state(Login.phone)
    await message.answer(
        "<b>Вход в аккаунт выдачи</b>\n\n"
        "<blockquote><i>Отправь номер аккаунта с + и кодом страны, например +380...\n"
        "Отмена: /cancel</i></blockquote>"
    )


@dp.message(Login.phone, PRIV, ADM, F.text, ~F.text.startswith("/"))
async def login_phone(message: Message, state: FSMContext):
    phone = re.sub(r"[^\d+]", "", message.text or "")
    if phone and not phone.startswith("+"):
        phone = "+" + phone
    if len(phone) < 8:
        await message.answer("<b>Не похоже на номер</b>\n<blockquote><i>Пример: +380...</i></blockquote>")
        return
    client = TelegramClient(StringSession(), API_ID, API_HASH, connection_retries=3, retry_delay=2)
    try:
        await client.connect()
        sent = await client.send_code_request(phone)
    except Exception as e:
        try:
            await client.disconnect()
        except Exception:
            pass
        await state.clear()
        await message.answer(f"<b>Ошибка:</b> {html.escape(str(e)[:200])}\n\nНачни заново: /login")
        return
    login_tmp[message.from_user.id] = {
        "client": client, "phone": phone, "hash": sent.phone_code_hash,
        "t": time.time(), "tries": 0,
    }
    await state.set_state(Login.code)
    await message.answer(
        "<b>Код отправлен</b> в Telegram на этот аккаунт\n\n"
        "<blockquote><i>Отправь код, разделив цифры пробелами, например: 1 2 3 4 5\n"
        "Так Telegram не отклонит его. Сообщение с кодом бот сразу удалит.</i></blockquote>"
    )


@dp.message(Login.code, PRIV, ADM, F.text, ~F.text.startswith("/"))
async def login_code(message: Message, state: FSMContext):
    uid = message.from_user.id
    data = login_tmp.get(uid)
    code = re.sub(r"\D", "", message.text or "")
    try:
        await message.delete()
    except Exception:
        pass
    if not data:
        await state.clear()
        await message.answer("<b>Сессия входа устарела</b>\n\nНачни заново: /login")
        return
    try:
        await data["client"].sign_in(
            phone=data["phone"], code=code, phone_code_hash=data["hash"]
        )
    except SessionPasswordNeededError:
        await state.set_state(Login.password)
        await message.answer(
            "<b>Нужен пароль двухфакторной защиты</b>\n\n"
            "<blockquote><i>Отправь пароль, сообщение будет удалено.</i></blockquote>"
        )
        return
    except PhoneCodeInvalidError:
        data["tries"] += 1
        if data["tries"] < 3:
            await message.answer(
                "<b>Неверный код</b>\n<blockquote><i>Отправь код ещё раз (цифры через пробел) "
                "или /cancel.</i></blockquote>"
            )
            return
        await drop_login(uid)
        await state.clear()
        await message.answer("<b>Код введён неверно три раза</b>\n\nЗапроси новый: /login")
        return
    except PhoneCodeExpiredError:
        await drop_login(uid)
        await state.clear()
        await message.answer("<b>Код устарел</b>\n\nЗапроси новый: /login")
        return
    except Exception as e:
        await drop_login(uid)
        await state.clear()
        await message.answer(
            f"<b>Ошибка:</b> {html.escape(str(e)[:200])}\n\n"
            "Запроси новый код: /login"
        )
        return
    await finish_login(message, state, data["client"])


@dp.message(Login.password, PRIV, ADM, F.text, ~F.text.in_({"/cancel", "/start", "/admin", "/login"}))
async def login_password(message: Message, state: FSMContext):
    uid = message.from_user.id
    data = login_tmp.get(uid)
    pw = message.text or ""
    try:
        await message.delete()
    except Exception:
        pass
    if not data:
        await state.clear()
        await message.answer("<b>Сессия входа устарела</b>\n\nНачни заново: /login")
        return
    try:
        await data["client"].sign_in(password=pw)
    except Exception as e:
        await message.answer(f"<b>Неверный пароль или ошибка:</b> {html.escape(str(e)[:150])}\n\nПопробуй ещё раз или /cancel")
        return
    last_pw["pw"] = pw
    await finish_login(message, state, data["client"])


async def finish_login(message: Message, state: FSMContext, client: TelegramClient):
    global ub
    session = client.session.save()
    me = await client.get_me()
    old, ub = ub, client
    if old and old is not client:
        try:
            await old.disconnect()
        except Exception:
            pass
    attach_handlers(client)
    if await storage_load() is False:  # у нового аккаунта данных точно нет: сохраняем текущие
        mark_dirty(urgent=True)
    login_tmp.pop(message.from_user.id, None)
    await state.clear()
    try:
        with open("session.txt", "w", encoding="utf-8") as f:
            f.write(session)
    except Exception:
        pass
    name = html.escape(me.first_name or "") + (f" (@{me.username})" if me.username else "")
    await message.answer(
        f"<b>Аккаунт подключён:</b> {name}\n\n"
        "<blockquote><i>Чтобы вход не пропал после перезапуска Render, добавь строку ниже "
        "в Environment как SESSION_STRING. Потом удали это сообщение.</i></blockquote>"
    )
    await message.answer(f"<code>{session}</code>")


# ================== РАСХОД ЗВЁЗД НА ПОДАРКИ ==================
def tx_stars(t) -> int:
    """Сумма транзакции в звёздах (со знаком) для разных версий схемы Telegram."""
    a = getattr(t, "amount", None)
    if a is None:
        a = getattr(t, "stars", None)
    return int(getattr(a, "amount", a) or 0)


async def sync_spent() -> tuple[int, int]:
    """Перечитывает историю звёзд аккаунта выдачи и пересобирает расход на подарки.
    Берутся все подарки, купленные аккаунтом (и автоматические, и ручные)."""
    if ub is None:
        raise RuntimeError("аккаунт выдачи не подключён")
    tz = now_local().tzinfo
    days: dict = {}
    by: dict = {}
    items: list = []
    n_total = stars_total = 0
    offset = ""
    for _ in range(60):  # до 6000 операций
        res = await tg_call(
            GetStarsTransactionsRequest(peer=InputPeerSelf(), offset=offset, limit=100, outbound=True), 40
        )
        users = {u.id: u for u in (getattr(res, "users", None) or [])}
        for t in getattr(res, "history", None) or []:
            gift = getattr(t, "stargift", None)
            if gift is None:
                continue  # не подарок
            if getattr(t, "refund", False) or getattr(t, "failed", False) or getattr(t, "pending", False):
                continue
            if getattr(t, "stargift_upgrade", False):
                continue
            signed = tx_stars(t)
            if signed > 0:  # входящее (например, продажа подарка), не расход
                continue
            amount = abs(signed)
            if amount == 0:
                continue
            d = t.date
            dt = d if isinstance(d, datetime) else datetime.fromtimestamp(int(d), timezone.utc)
            day = dt.astimezone(tz).strftime("%Y-%m-%d")
            rec = days.setdefault(day, {"n": 0, "stars": 0})
            rec["n"] += 1
            rec["stars"] += amount
            emoji = gift_emoji(gift) or "?"
            b = by.setdefault(emoji, [0, 0])
            b[0] += 1
            b[1] += amount
            n_total += 1
            stars_total += amount
            peer = getattr(getattr(t, "peer", None), "peer", None)
            uid = getattr(peer, "user_id", 0) or 0
            u = users.get(uid)
            items.append({
                "t": int(dt.timestamp()), "u": uid,
                "f": ((getattr(u, "first_name", "") or "") if u else "")[:25],
                "n": (getattr(u, "username", "") or "") if u else "",
                "p": f"подарок {emoji}" if emoji != "?" else "подарок",
                "e": "" if emoji == "?" else emoji, "s": amount,
            })
        offset = getattr(res, "next_offset", "") or ""
        if not offset:
            break
    items.sort(key=lambda e: e["t"])
    spent["days"] = days
    spent["total"] = {"n": n_total, "stars": stars_total, "by": by}
    spent["log"] = items[-200:]
    spent["synced"] = int(time.time())
    mark_dirty(urgent=True)
    log.info("Расход пересчитан по истории аккаунта: %s подарков, %s звёзд", n_total, stars_total)
    return n_total, stars_total


def record_spent(emoji: str | None, stars: int, user, prize: str):
    """Записывает автоматически отправленный подарок: сколько звёзд потрачено и кому."""
    day = now_local().strftime("%Y-%m-%d")
    d = spent["days"].setdefault(day, {"n": 0, "stars": 0})
    d["n"] += 1
    d["stars"] += stars
    t = spent["total"]
    t["n"] += 1
    t["stars"] += stars
    by = t["by"].setdefault(emoji or "?", [0, 0])
    by[0] += 1
    by[1] += stars
    spent["log"].append({
        "t": int(time.time()), "u": user.id, "f": (user.full_name or "")[:25],
        "n": user.username or "", "p": prize[:40], "e": emoji or "", "s": stars,
    })
    del spent["log"][:-200]
    for old_day in sorted(spent["days"])[:-400]:
        spent["days"].pop(old_day, None)
    mark_dirty(urgent=True)


def spent_sum(days: int) -> tuple[int, int]:
    cutoff = (now_local() - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    n = stars = 0
    for day, v in spent["days"].items():
        if day >= cutoff:
            n += v["n"]
            stars += v["stars"]
    return n, stars


def spent_text() -> str:
    now = now_local()
    empty = {"n": 0, "stars": 0}
    today = spent["days"].get(now.strftime("%Y-%m-%d"), empty)
    yest = spent["days"].get((now - timedelta(days=1)).strftime("%Y-%m-%d"), empty)
    rows = [
        ("Сегодня", today["n"], today["stars"]),
        ("Вчера", yest["n"], yest["stars"]),
        ("7 дней", *spent_sum(7)),
        ("30 дней", *spent_sum(30)),
        ("Всё время", spent["total"]["n"], spent["total"]["stars"]),
    ]
    summary = "\n".join(f"{name}: <b>{stars}</b> ⭐ ({n} шт.)" for name, n, stars in rows)
    text = f"<b>Расход звёзд на подарки</b>\n\n<blockquote>{summary}</blockquote>"

    days = sorted(spent["days"], reverse=True)[:7]
    if days:
        by_day = "\n".join(
            f"{d[8:10]}.{d[5:7]}: <b>{spent['days'][d]['stars']}</b> ⭐ ({spent['days'][d]['n']} шт.)"
            for d in days
        )
        text += f"\n\n<b>По дням:</b>\n<blockquote>{by_day}</blockquote>"
    by = sorted(spent["total"]["by"].items(), key=lambda kv: -kv[1][1])[:8]
    if by:
        by_gift = "\n".join(f"{html.escape(e)} × {n}: <b>{st}</b> ⭐" for e, (n, st) in by)
        text += f"\n\n<b>По подаркам (всё время):</b>\n<blockquote>{by_gift}</blockquote>"
    if spent.get("synced"):
        when = datetime.fromtimestamp(spent["synced"], now.tzinfo).strftime("%d.%m %H:%M")
        text += f"\n\n<i>Считаются подарки, купленные аккаунтом выдачи. Сверка с историей: {when}. Новые подарки добавляются сами.</i>"
    else:
        text += "\n\n<i>Новые подарки добавляются сами. Кнопка «Пересчитать» подтянет прошлые из истории аккаунта.</i>"
    return text


def spent_log_text() -> str:
    items = spent["log"][-10:][::-1]
    if not items:
        return "<b>Последние выдачи</b>\n\n<i>Пока ничего не выдавалось.</i>"
    tz = now_local().tzinfo
    rows = []
    for e in items:
        when = datetime.fromtimestamp(e["t"], tz).strftime("%d.%m %H:%M")
        who = html.escape(e.get("f") or "?") + (f" (@{html.escape(e['n'])})" if e.get("n") else "")
        rows.append(f"{when} — {who}: {html.escape(e.get('p', ''))}, <b>{e['s']}</b> ⭐")
    return "<b>Последние выдачи</b>\n\n<blockquote>" + "\n".join(rows) + "</blockquote>"


def spent_kb(log_view: bool = False):
    kb = InlineKeyboardBuilder()
    if log_view:
        kb.button(text="Сводка", callback_data="adm:spent")
    else:
        kb.button(text="Последние выдачи", callback_data="adm:spentlog")
    kb.button(text="Пересчитать по истории", callback_data="adm:spentsync")
    kb.button(text="Назад", callback_data="adm:menu")
    kb.adjust(1)
    return kb.as_markup()


async def run_sync() -> str:
    """Пересчёт по истории с понятным результатом для админа."""
    try:
        n, stars = await asyncio.wait_for(sync_spent(), 150)
    except Exception as e:
        log.warning("sync error: %s", err_text(e))
        return f"Не удалось пересчитать: {err_text(e)}"
    return f"Пересчитано по истории аккаунта: {n} подарков на {stars} ⭐"


@dp.message(Command("stars"), PRIV, ADM)
async def cmd_stars(message: Message, command: CommandObject):
    note = ""
    if (command.args or "").strip().lower() in ("sync", "пересчитать", "пересчет", "пересчёт"):
        wait = await message.answer("<i>Считаю по истории аккаунта выдачи…</i>")
        note = f"<i>{html.escape(await run_sync())}</i>\n\n"
        await safe_edit(wait, note + spent_text(), reply_markup=spent_kb())
        return
    await message.answer(spent_text(), reply_markup=spent_kb())


@dp.callback_query(F.data == "adm:spentsync", ADM)
async def adm_spentsync(call: CallbackQuery):
    await call.answer("Считаю по истории аккаунта…")
    result = await run_sync()
    await safe_edit(call.message, f"<i>{html.escape(result)}</i>\n\n" + spent_text(), reply_markup=spent_kb())


@dp.callback_query(F.data == "adm:spent", ADM)
async def adm_spent(call: CallbackQuery):
    await safe_edit(call.message, spent_text(), reply_markup=spent_kb())
    await call.answer()


@dp.callback_query(F.data == "adm:spentlog", ADM)
async def adm_spentlog(call: CallbackQuery):
    await safe_edit(call.message, spent_log_text(), reply_markup=spent_kb(True))
    await call.answer()


# ================== БОНУС ЗА СЕРИЮ КРУТОК ==================
def video_state(kind: str) -> str:
    if bonus[f"{kind}_video"]:
        return "загружено в бота"
    if (MEDIA_DIR / f"bonus_{kind}.mp4").exists():
        return "из файла"
    return "нет (будет только текст)"


def bonus_text() -> str:
    return (
        "<b>Бонус за серию круток</b>\n\n<blockquote>"
        f"<b>Статус:</b> {'включён' if bonus['on'] else 'выключен'}\n"
        f"<b>Серия:</b> {bonus['every']} круток без комбинации\n"
        f"<b>Шанс приза:</b> {bonus['chance']}%\n"
        f"<b>Приз:</b> {html.escape(bonus['prize'])}\n"
        f"<b>Автовыдача бонуса:</b> {'включена' if bonus['auto'] else 'выключена'}\n"
        f"<b>Видео «выигрыш»:</b> {video_state('win')}\n"
        f"<b>Видео «ничего»:</b> {video_state('lose')}</blockquote>\n\n"
        f"<i>Игроков с незавершённой серией: {len(streaks)}. Комбинация обнуляет серию.</i>"
    )


def bonus_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="Выключить" if bonus["on"] else "Включить", callback_data="adm:bn:on")
    kb.button(text="Автовыдача: " + ("выключить" if bonus["auto"] else "включить"), callback_data="adm:bn:auto")
    for n in (10, 15, 20, 30):
        kb.button(text=f"{'• ' if bonus['every'] == n else ''}{n} круток", callback_data=f"adm:bn:every:{n}")
    for n in (5, 10, 20, 30, 50):
        kb.button(text=f"{'• ' if bonus['chance'] == n else ''}{n}%", callback_data=f"adm:bn:chance:{n}")
    kb.button(text="Изменить приз", callback_data="adm:bn:prize")
    kb.button(text="Видео: выигрыш", callback_data="adm:bn:vid:win")
    kb.button(text="Видео: ничего", callback_data="adm:bn:vid:lose")
    kb.button(text="Сбросить счётчики серий", callback_data="adm:bn:reset")
    kb.button(text="Назад", callback_data="adm:menu")
    kb.adjust(2, 4, 5, 1, 2, 1, 1)
    return kb.as_markup()


def bonus_cancel_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="Отмена", callback_data="adm:bonus")
    return kb.as_markup()


@dp.callback_query(F.data == "adm:bonus", ADM)
async def adm_bonus(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await safe_edit(call.message, bonus_text(), reply_markup=bonus_kb())
    await call.answer()


@dp.callback_query(F.data.startswith("adm:bn:"), ADM)
async def adm_bn(call: CallbackQuery, state: FSMContext):
    parts = call.data.split(":")
    key = parts[2]
    val = parts[3] if len(parts) > 3 else ""
    if key == "on":
        bonus["on"] = not bonus["on"]
    elif key == "auto":
        bonus["auto"] = not bonus["auto"]
    elif key == "every" and val.isdigit() and 2 <= int(val) <= 200:
        bonus["every"] = int(val)
    elif key == "chance" and val.isdigit() and 1 <= int(val) <= 100:
        bonus["chance"] = int(val)
    elif key == "reset":
        streaks.clear()
    elif key == "prize":
        await state.set_state(Edit.bonus_prize)
        await safe_edit(
            call.message,
            "<b>Приз за бонус</b>\n\n<blockquote><i>Отправь название приза, например: 🧸 Мишка.\n"
            "Для автовыдачи в названии должно быть слово (мишка, роза, букет) или эмодзи подарка.</i></blockquote>",
            reply_markup=bonus_cancel_kb(),
        )
        await call.answer()
        return
    elif key == "vid" and val in ("win", "lose"):
        await state.update_data(bn_kind=val)
        await state.set_state(Edit.bonus_video)
        title = "выигрыш (мишка)" if val == "win" else "«ничего»"
        await safe_edit(
            call.message,
            f"<b>Видео: {title}</b>\n\n<blockquote><i>Отправь видео сообщением в этот чат.</i></blockquote>",
            reply_markup=bonus_cancel_kb(),
        )
        await call.answer()
        return
    else:
        await call.answer()
        return
    mark_dirty(urgent=True)
    await safe_edit(call.message, bonus_text(), reply_markup=bonus_kb())
    await call.answer("Сохранено")


@dp.message(Edit.bonus_prize, PRIV, ADM, F.text, ~F.text.startswith("/"))
async def bn_prize_input(message: Message, state: FSMContext):
    name = (message.text or "").strip()[:60]
    if not name:
        await message.answer("<b>Нужно название приза</b>")
        return
    bonus["prize"] = name
    mark_dirty(urgent=True)
    await state.clear()
    await message.answer(bonus_text(), reply_markup=bonus_kb())


@dp.message(Edit.bonus_video, PRIV, ADM, F.video | F.animation)
async def bn_video_input(message: Message, state: FSMContext):
    kind = (await state.get_data()).get("bn_kind", "win")
    media = message.video or message.animation
    bonus[f"{kind}_video"] = media.file_id
    mark_dirty(urgent=True)
    await state.clear()
    await message.answer("<b>Видео сохранено</b>")
    await message.answer(bonus_text(), reply_markup=bonus_kb())


@dp.message(Edit.bonus_video, PRIV, ADM, ~F.text.startswith("/"))
async def bn_video_wrong(message: Message):
    await message.answer("<b>Нужно видео.</b> Отправь его файлом или отмени кнопкой.")


def bonus_win_text(user, status: str) -> str:
    return (
        "🧸 <b>БОНУС ЗА СЕРИЮ!</b>\n\n"
        f"<blockquote>{mention(user)}, {bonus['every']} круток без комбинации, "
        f"и удача на твоей стороне!\n"
        f"Выпал приз: <b><u>{html.escape(bonus['prize'])}</u></b></blockquote>\n\n{status}"
    )


def bonus_lose_text(user) -> str:
    return (
        "🎰 <b>БОНУС ЗА СЕРИЮ</b>\n\n"
        f"<blockquote>{mention(user)}, {bonus['every']} круток без комбинации. "
        f"На этот раз выпало ❌ <b>ничего</b>.</blockquote>\n\n"
        "<i>Серия начинается заново, всё ещё впереди!</i>"
    )


async def send_bonus_video(message: Message, won: bool, caption: str):
    """Отправляет видео с подписью. Если видео нет или оно не отправилось, то только текст."""
    kind = "win" if won else "lose"
    key = f"{kind}_video"
    path = MEDIA_DIR / f"bonus_{kind}.mp4"
    sources = []
    if bonus[key]:
        sources.append(("file_id", bonus[key]))
    if path.exists():
        sources.append(("file", FSInputFile(path)))
    for how, src in sources:
        try:
            sent = await message.reply_video(src, caption=caption, supports_streaming=True)
            if how == "file" and sent.video:  # запоминаем, чтобы дальше не грузить файл
                bonus[key] = sent.video.file_id
                mark_dirty(urgent=True)
            return sent
        except Exception as e:
            log.warning("видео бонуса (%s) не отправилось: %s", how, err_text(e))
    try:
        return await message.reply(caption)
    except Exception as e:
        log.warning("бонус не отправился: %s", err_text(e))
        return None


async def edit_bonus_text(sent, text: str):
    try:
        if sent.video:
            await sent.edit_caption(caption=text)
        else:
            await sent.edit_text(text)
    except Exception as e:
        if "not modified" not in str(e).lower():
            log.warning("не удалось обновить подпись бонуса: %s", e)


async def send_bonus(message: Message, user, won: bool):
    if not won:
        await send_bonus_video(message, False, bonus_lose_text(user))
        return
    prize = bonus["prize"]
    record_prize_win(prize)
    manual = f"🔔 {PRIZE_GIVER}, <i>выдай приз!</i> 🎁"
    sent = await send_bonus_video(message, True, bonus_win_text(user, "⏳ <i>Отправляю подарок…</i>" if bonus["auto"] else manual))
    ok, info = False, "автовыдача для бонуса выключена, нужно выдать вручную"
    if bonus["auto"]:
        try:
            ok, info = await auto_gift(user, prize, message.chat.id)
        except Exception as e:
            log.exception("auto_gift (бонус) упал")
            ok, info = False, f"внутренняя ошибка: {err_text(e)}"
        if sent:
            await edit_bonus_text(sent, bonus_win_text(user, "🎁 <i>Приз отправлен автоматически</i>" if ok else manual))
    where = SimpleNamespace(from_user=user, message=sent or message)
    note = f"Выдано автоматически: {info}" if ok else f"Автовыдача не сработала: {info}"
    await notify_admins(where, prize, f"Бонус за {bonus['every']} круток", note, done=ok)


async def bonus_progress(message: Message, user):
    """Спин без комбинации: серия растёт, на нужной крутке разыгрывается бонус."""
    if not bonus["on"]:
        return
    key = str(user.id)
    streaks[key] = streaks.get(key, 0) + 1
    mark_dirty()
    if streaks[key] < bonus["every"]:
        return
    streaks.pop(key, None)  # новый круг серии
    won = random.random() * 100 < bonus["chance"]
    try:
        await send_bonus(message, user, won)
    except Exception:
        log.exception("ошибка бонуса за серию")


# ================== ЛИМИТЫ, ШАНС И «ОТБИВКА» ПРИЗОВ ==================
def prize_names() -> list[str]:
    """Все призы, которые есть в настройках комбинаций или имеют правила."""
    names = {n for cfg in settings.values() for n, _ in cfg["prizes"]} | set(prize_rules)
    return sorted(names)


def wins_today(name: str) -> int:
    return prize_wins["days"].get(now_local().strftime("%Y-%m-%d"), {}).get(name, 0)


def open_slots(name: str) -> int:
    """Сколько таких призов лежит сейчас в ещё не сыгранных раундах."""
    return sum(1 for g in games.values() for c in g["cells"] if c == name)


def rule_of(name: str) -> dict:
    r = prize_rules.get(name) or {}
    return {
        "chance": r.get("chance", 100), "daily": r.get("daily", 0),
        "total": r.get("total", 0), "cooldown": r.get("cooldown", 0),
    }


def lock_left(name: str) -> int:
    """Сколько круток осталось до возвращения приза после выигрыша (0 = приз доступен)."""
    if rule_of(name)["cooldown"] <= 0:
        return 0
    return max(0, prize_unlock.get(name, 0) - meta["spins"])


def prize_slots(name: str, count: int) -> int:
    """Сколько ячеек с этим призом попадёт в новый раунд с учётом шанса и лимитов.
    Отбивка сюда не влияет: закрытый приз остаётся в сетке, но при нажатии не выпадает."""
    if name not in prize_rules:
        return count
    rule = rule_of(name)
    if rule["chance"] <= 0:
        return 0
    if rule["chance"] < 100 and random.random() * 100 >= rule["chance"]:
        return 0
    open_n = open_slots(name)
    if rule["daily"] > 0:
        count = min(count, max(0, rule["daily"] - wins_today(name) - open_n))
    if rule["total"] > 0:
        count = min(count, max(0, rule["total"] - prize_wins["total"].get(name, 0) - open_n))
    return count


def record_prize_win(name: str):
    day = now_local().strftime("%Y-%m-%d")
    d = prize_wins["days"].setdefault(day, {})
    d[name] = d.get(name, 0) + 1
    prize_wins["total"][name] = prize_wins["total"].get(name, 0) + 1
    for old in sorted(prize_wins["days"])[:-60]:
        prize_wins["days"].pop(old, None)
    cooldown = rule_of(name)["cooldown"]
    if cooldown > 0:  # приз выбит: откроется снова, когда игроки прокрутят ещё cooldown раз
        prize_unlock[name] = meta["spins"] + cooldown
    mark_dirty(urgent=True)


def rule_line(name: str) -> str:
    r = rule_of(name)
    parts = [f"шанс {r['chance']}%"]
    parts.append(f"в день {r['daily']}" if r["daily"] else "в день без лимита")
    parts.append(f"всего {r['total']}" if r["total"] else "всего без лимита")
    parts.append(f"отбивка {r['cooldown']} круток" if r["cooldown"] else "без отбивки")
    return ", ".join(parts)


def status_line(name: str) -> str:
    left = lock_left(name)
    if left > 0:
        return f"закрыт, откроется через {left} круток"
    return "доступен"


def lim_text() -> str:
    names = prize_names()
    if not names:
        return "<b>Лимиты призов</b>\n\n<i>Призов пока нет.</i>"
    rows = "\n".join(
        f"{html.escape(n)}: {rule_line(n)}; {status_line(n)}; выбито сегодня {wins_today(n)}"
        for n in names
    )
    return (
        "<b>Лимиты, шанс и отбивка призов</b>\n\n"
        f"<blockquote>{rows}</blockquote>\n\n"
        f"<i>Всего круток в чате: {meta['spins']}.\n"
        "Отбивка: после выигрыша приз остаётся в ячейках, но открыть его нельзя: при нажатии он "
        "переезжает в другую ячейку, пока игроки суммарно не прокрутят заданное число раз. "
        "Шанс: вероятность, что приз попадёт в новый раунд. Лимит: сколько раз приз может быть выбит. "
        "Открытые ячейки всегда показывают, что реально лежало в раунде.</i>"
    )


def lim_kb():
    kb = InlineKeyboardBuilder()
    for i, n in enumerate(prize_names()):
        kb.button(text=n[:40], callback_data=f"adm:lim:p:{i}")
    kb.button(text="Назад", callback_data="adm:menu")
    kb.adjust(1)
    return kb.as_markup()


def click_lines(name: str) -> str:
    """Реальный шанс получить приз при нажатии ячейки в каждой комбинации."""
    r = rule_of(name)
    left = lock_left(name)
    lines = []
    for mode, c in settings.items():
        cnt = sum(k for n, k in c["prizes"] if n == name)
        if not cnt:
            continue
        eff = 0.0 if left > 0 else cnt / c["cells"] * 100 * r["chance"] / 100
        lines.append(f"{MODE_TITLES[mode]}: {eff:.1f}% ({cnt} из {c['cells']} ячеек, шанс {r['chance']}%)")
    return "\n".join(lines) or "в комбинациях не используется"


def prize_text(name: str) -> str:
    return (
        f"<b>{html.escape(name)}</b>\n\n"
        f"<blockquote>{rule_line(name)}\n"
        f"<b>Шанс получить при нажатии ячейки:</b>\n{click_lines(name)}\n"
        f"<b>Сейчас:</b> {status_line(name)}\n"
        f"Всего круток в чате: {meta['spins']}\n"
        f"Выбито сегодня: {wins_today(name)}, всего: {prize_wins['total'].get(name, 0)}\n"
        f"Лежит в открытых раундах: {open_slots(name)}</blockquote>\n\n"
        "<i>Шанс: с какой вероятностью приз попадает в раунд. Шанс при нажатии = шанс × доля ячеек "
        "с этим призом. Шанс 0% убирает приз из новых раундов. Отбивка: после выигрыша приз остаётся "
        "в сетке, но не выпадает при нажатии, пока игроки не прокрутят столько раз.</i>"
    )


def prize_kb(i: int, name: str):
    r = rule_of(name)
    kb = InlineKeyboardBuilder()
    for n in (100, 75, 50, 25, 10, 5, 0):
        kb.button(text=f"{'• ' if r['chance'] == n else ''}шанс {n}%", callback_data=f"adm:lim:c:{i}:{n}")
    for n in (0, 1, 2, 3, 5):
        label = "день: нет" if n == 0 else f"день: {n}"
        kb.button(text=f"{'• ' if r['daily'] == n else ''}{label}", callback_data=f"adm:lim:d:{i}:{n}")
    for n in (0, 1, 3, 5, 10):
        label = "всего: нет" if n == 0 else f"всего: {n}"
        kb.button(text=f"{'• ' if r['total'] == n else ''}{label}", callback_data=f"adm:lim:t:{i}:{n}")
    for n in (0, 300, 500, 650, 1000, 1500):
        label = "отбивка: нет" if n == 0 else f"отбивка {n}"
        kb.button(text=f"{'• ' if r['cooldown'] == n else ''}{label}", callback_data=f"adm:lim:k:{i}:{n}")
    kb.button(text="Своё число отбивки", callback_data=f"adm:lim:kc:{i}")
    kb.button(text="Вернуть приз сейчас", callback_data=f"adm:lim:u:{i}")
    kb.button(text="Сбросить правила", callback_data=f"adm:lim:r:{i}")
    kb.button(text="Назад", callback_data="adm:lim")
    kb.adjust(4, 3, 3, 2, 3, 2, 3, 3, 1, 1, 1, 1)
    return kb.as_markup()


@dp.callback_query(F.data == "adm:lim", ADM)
async def adm_lim(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await safe_edit(call.message, lim_text(), reply_markup=lim_kb())
    await call.answer()


@dp.callback_query(F.data.startswith("adm:lim:"), ADM)
async def adm_lim_prize(call: CallbackQuery, state: FSMContext):
    parts = call.data.split(":")  # adm:lim:<действие>:<номер приза>[:<значение>]
    names = prize_names()
    try:
        action, i = parts[2], int(parts[3])
        name = names[i]
    except (IndexError, ValueError):
        await call.answer("Список изменился, открой заново", show_alert=True)
        return
    if action in ("c", "d", "t", "k") and len(parts) > 4 and parts[4].isdigit():
        r = dict(rule_of(name))
        field = {"c": "chance", "d": "daily", "t": "total", "k": "cooldown"}[action]
        cap = {"c": 100, "d": 1000, "t": 1000, "k": 100000}[action]
        r[field] = max(0, min(cap, int(parts[4])))
        prize_rules[name] = r
        mark_dirty(urgent=True)
    elif action == "u":  # вернуть приз в открытые сразу, не дожидаясь отбивки
        prize_unlock.pop(name, None)
        mark_dirty(urgent=True)
    elif action == "r":
        prize_rules.pop(name, None)
        prize_unlock.pop(name, None)
        mark_dirty(urgent=True)
    elif action == "kc":
        await state.update_data(lim_name=name)
        await state.set_state(Edit.cooldown)
        await safe_edit(
            call.message,
            f"<b>Отбивка для {html.escape(name)}</b>\n\n<blockquote><i>Отправь число: сколько раз игроки "
            f"суммарно должны прокрутить после выигрыша, чтобы приз снова открылся (0 = без отбивки).</i></blockquote>",
            reply_markup=lim_cancel_kb(i),
        )
        await call.answer()
        return
    await safe_edit(call.message, prize_text(name), reply_markup=prize_kb(i, name))
    await call.answer("Сохранено" if action != "p" else None)


def lim_cancel_kb(i: int):
    kb = InlineKeyboardBuilder()
    kb.button(text="Отмена", callback_data=f"adm:lim:p:{i}")
    return kb.as_markup()


@dp.message(Edit.cooldown, PRIV, ADM, F.text, ~F.text.startswith("/"))
async def lim_cooldown_input(message: Message, state: FSMContext):
    name = (await state.get_data()).get("lim_name")
    try:
        n = int((message.text or "").strip())
        assert 0 <= n <= 100000
    except Exception:
        await message.answer("<b>Нужно целое число от 0 до 100000</b>")
        return
    await state.clear()
    if name is None:
        await message.answer("<b>Данные устарели</b>, открой приз заново.")
        return
    r = dict(rule_of(name))
    r["cooldown"] = n
    prize_rules[name] = r
    mark_dirty(urgent=True)
    names = prize_names()
    i = names.index(name) if name in names else 0
    await message.answer(prize_text(name), reply_markup=prize_kb(i, name))


@dp.message(Edit.note, PRIV, ADM, F.text, ~F.text.startswith("/"))
async def nt_text_input(message: Message, state: FSMContext):
    text = (message.text or "").strip()[:40]
    await state.clear()
    note_set["text"] = "" if text == "-" else text
    mark_dirty(urgent=True)
    await message.answer(note_text(), reply_markup=note_kb())


# ================== ШАНС ПРИЗА ПРИ НАЖАТИИ ЯЧЕЙКИ ==================
def ck_auto(mode: str, name: str) -> float:
    """Шанс при нажатии, который получается из настроенного количества ячеек с призом."""
    cfg = settings[mode]
    cnt = sum(c for n, c in cfg["prizes"] if n == name)
    return cnt / cfg["cells"] * 100


def ck_value(mode: str, name: str) -> float | None:
    return click_rules.get(mode, {}).get(name)


def ck_effective(mode: str, name: str) -> float:
    """Итоговый шанс с учётом остальных правил (шанс попадания в раунд, отбивка)."""
    base = ck_value(mode, name)
    base = ck_auto(mode, name) if base is None else base
    if lock_left(name) > 0:
        return 0.0
    return base * rule_of(name)["chance"] / 100


def fmt_pct(x: float) -> str:
    return f"{x:.1f}".rstrip("0").rstrip(".").replace(".", ",") + "%"


def ck_modes_text() -> str:
    return (
        "<b>Шанс при нажатии</b>\n\n"
        "<blockquote><i>Здесь задаётся шанс, что в ячейке, куда нажмёт игрок, окажется нужный приз "
        "(NFT, мишка и т.д.). Бот подбирает число таких ячеек в раунде так, чтобы шанс был именно "
        "таким. Открытые ячейки показывают реальную раскладку раунда.</i></blockquote>\n\n"
        "<b>Выбери комбинацию:</b>"
    )


def ck_modes_kb():
    kb = InlineKeyboardBuilder()
    for mode, title in MODE_TITLES.items():
        kb.button(text=title, callback_data=f"adm:ck:m:{mode}")
    kb.button(text="Назад", callback_data="adm:menu")
    kb.adjust(1)
    return kb.as_markup()


def ck_mode_text(mode: str) -> str:
    cfg = settings[mode]
    rows = []
    for name, _ in cfg["prizes"]:
        v = ck_value(mode, name)
        shown = f"задан {fmt_pct(v)}" if v is not None else f"авто {fmt_pct(ck_auto(mode, name))}"
        rows.append(f"{html.escape(name)}: {shown}")
    body = "\n".join(rows) or "<i>В этой комбинации нет призов</i>"
    return f"<b>Шанс при нажатии: {MODE_TITLES[mode]}</b>\n\n<blockquote>{body}</blockquote>\n\n<i>Выбери приз.</i>"


def ck_mode_kb(mode: str):
    kb = InlineKeyboardBuilder()
    for i, (name, _) in enumerate(settings[mode]["prizes"]):
        v = ck_value(mode, name)
        shown = fmt_pct(v) if v is not None else "авто"
        kb.button(text=f"{name[:24]}: {shown}", callback_data=f"adm:ck:p:{mode}:{i}")
    kb.button(text="Назад", callback_data="adm:ck")
    kb.adjust(1)
    return kb.as_markup()


def ck_prize_text(mode: str, name: str) -> str:
    v = ck_value(mode, name)
    cfg = settings[mode]
    lines = [
        f"<b>Сейчас:</b> {'задан ' + fmt_pct(v) if v is not None else 'авто ' + fmt_pct(ck_auto(mode, name))}",
        f"<b>Итог с учётом остальных правил:</b> {fmt_pct(ck_effective(mode, name))}",
        f"<b>Ячеек в раунде:</b> {cfg['cells']}",
    ]
    return (
        f"<b>{html.escape(name)}</b>, {MODE_TITLES[mode]}\n\n<blockquote>" + "\n".join(lines) + "</blockquote>\n\n"
        "<i>Шанс, что нажатая ячейка окажется с этим призом. «Авто» оставляет то количество ячеек, "
        "которое задано в разделе комбинации. Итог может быть меньше, если у приза есть шанс попадания "
        "в раунд или идёт отбивка (раздел «Лимиты и шанс призов»).</i>"
    )


def ck_prize_kb(mode: str, i: int, name: str):
    v = ck_value(mode, name)
    kb = InlineKeyboardBuilder()
    kb.button(text=("• " if v is None else "") + "Авто", callback_data=f"adm:ck:s:{mode}:{i}:a")
    for n in (0, 1, 2, 3, 5, 10, 25, 50, 75, 100):
        kb.button(text=("• " if v is not None and abs(v - n) < 1e-9 else "") + f"{n}%", callback_data=f"adm:ck:s:{mode}:{i}:{n}")
    kb.button(text="Своё число", callback_data=f"adm:ck:c:{mode}:{i}")
    kb.button(text="Назад", callback_data=f"adm:ck:m:{mode}")
    kb.adjust(1, 4, 4, 2, 1, 1)
    return kb.as_markup()


@dp.callback_query(F.data == "adm:ck", ADM)
async def adm_ck(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await safe_edit(call.message, ck_modes_text(), reply_markup=ck_modes_kb())
    await call.answer()


@dp.callback_query(F.data.startswith("adm:ck:"), ADM)
async def adm_ck_nav(call: CallbackQuery, state: FSMContext):
    parts = call.data.split(":")  # adm:ck:<действие>:<режим>[:<номер приза>[:<значение>]]
    try:
        action, mode = parts[2], valid_mode(parts[3])
        if action == "m":
            await state.clear()
            await safe_edit(call.message, ck_mode_text(mode), reply_markup=ck_mode_kb(mode))
            await call.answer()
            return
        i = int(parts[4])
        name = settings[mode]["prizes"][i][0]
    except (IndexError, ValueError):
        await call.answer("Список изменился, открой заново", show_alert=True)
        return
    if action == "s" and len(parts) > 5:
        val = parts[5]
        if val == "a":
            click_rules.get(mode, {}).pop(name, None)
        elif val.isdigit() and 0 <= int(val) <= 100:
            click_rules.setdefault(mode, {})[name] = float(val)
        mark_dirty(urgent=True)
    elif action == "c":
        await state.update_data(ck_mode=mode, ck_name=name)
        await state.set_state(Edit.click_value)
        kb = InlineKeyboardBuilder()
        kb.button(text="Отмена", callback_data=f"adm:ck:p:{mode}:{i}")
        await safe_edit(
            call.message,
            f"<b>{html.escape(name)}: свой шанс</b>\n\n<blockquote><i>Отправь число от 0 до 100, можно с "
            "десятичной частью (например 2,5).</i></blockquote>",
            reply_markup=kb.as_markup(),
        )
        await call.answer()
        return
    await safe_edit(call.message, ck_prize_text(mode, name), reply_markup=ck_prize_kb(mode, i, name))
    await call.answer("Сохранено" if action == "s" else None)


@dp.message(Edit.click_value, PRIV, ADM, F.text, ~F.text.startswith("/"))
async def ck_value_input(message: Message, state: FSMContext):
    data = await state.get_data()
    mode, name = data.get("ck_mode"), data.get("ck_name")
    try:
        x = float((message.text or "").strip().replace(",", "."))
        assert 0 <= x <= 100
    except Exception:
        await message.answer("<b>Нужно число от 0 до 100</b>")
        return
    await state.clear()
    if mode not in settings or name is None:
        await message.answer("<b>Данные устарели</b>, открой раздел заново: /start")
        return
    click_rules.setdefault(mode, {})[name] = round(x, 2)
    mark_dirty(urgent=True)
    names = [n for n, _ in settings[mode]["prizes"]]
    i = names.index(name) if name in names else 0
    await message.answer(ck_prize_text(mode, name), reply_markup=ck_prize_kb(mode, i, name))


# ================== НАПОМИНАНИЕ В ЧАТЕ, ЕСЛИ НИКТО НЕ КРУТИТ ==================
last_spin: dict[int, float] = {}  # чат -> когда в последний раз крутили
reminded: set[int] = set()        # чаты, где напоминание уже отправлено после последней крутки


def remind_text_screen() -> str:
    return (
        "<b>Напоминание в чате</b>\n\n<blockquote>"
        f"<b>Статус:</b> {'включено' if remind['on'] else 'выключено'}\n"
        f"<b>Если никто не крутит:</b> {remind['minutes']} мин\n"
        f"<b>Текст:</b>\n{html.escape(remind['text'])}</blockquote>\n\n"
        "<i>Напоминание отправляется один раз после паузы. Новая крутка запускает отсчёт заново.</i>"
    )


def remind_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="Выключить" if remind["on"] else "Включить", callback_data="adm:remind:on")
    for m in (10, 15, 30, 60):
        kb.button(text=f"{'• ' if remind['minutes'] == m else ''}{m} мин", callback_data=f"adm:remind:min:{m}")
    kb.button(text="Изменить текст", callback_data="adm:remind:text")
    kb.button(text="Отправить сейчас (проверка)", callback_data="adm:remind:test")
    kb.button(text="Назад", callback_data="adm:menu")
    kb.adjust(1, 4, 1, 1, 1)
    return kb.as_markup()


async def send_remind(chat_id: int):
    try:
        await bot.send_message(chat_id, remind["text"])
    except TelegramBadRequest:  # в тексте сломанная разметка: шлём как обычный текст
        await bot.send_message(chat_id, remind["text"], parse_mode=None)


@dp.callback_query(F.data == "adm:remind", ADM)
async def adm_remind(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await safe_edit(call.message, remind_text_screen(), reply_markup=remind_kb())
    await call.answer()


@dp.callback_query(F.data.startswith("adm:remind:"), ADM)
async def adm_remind_set(call: CallbackQuery, state: FSMContext):
    parts = call.data.split(":")
    key = parts[2]
    if key == "on":
        remind["on"] = not remind["on"]
    elif key == "min" and len(parts) > 3 and parts[3].isdigit() and 1 <= int(parts[3]) <= 1440:
        remind["minutes"] = int(parts[3])
    elif key == "test":
        sent = 0
        for chat_id in ALLOWED_CHAT_IDS:
            try:
                await send_remind(chat_id)
                sent += 1
            except Exception as e:
                log.warning("не удалось отправить напоминание в %s: %s", chat_id, e)
        await call.answer(f"Отправлено в чатов: {sent}", show_alert=True)
        return
    elif key == "text":
        await state.set_state(Edit.remind_text)
        kb = InlineKeyboardBuilder()
        kb.button(text="Отмена", callback_data="adm:remind")
        await safe_edit(
            call.message,
            "<b>Текст напоминания</b>\n\n<blockquote><i>Отправь новый текст. Можно с жирным, курсивом и эмодзи.</i></blockquote>",
            reply_markup=kb.as_markup(),
        )
        await call.answer()
        return
    else:
        await call.answer()
        return
    mark_dirty(urgent=True)
    await safe_edit(call.message, remind_text_screen(), reply_markup=remind_kb())
    await call.answer("Сохранено")


@dp.message(Edit.remind_text, PRIV, ADM, F.text, ~F.text.startswith("/"))
async def remind_text_input(message: Message, state: FSMContext):
    text = message.html_text
    if len(text) > 1000:
        await message.answer("<b>Слишком длинный текст</b> (максимум 1000 символов)")
        return
    remind["text"] = text
    mark_dirty(urgent=True)
    await state.clear()
    await message.answer(remind_text_screen(), reply_markup=remind_kb())


async def remind_loop():
    """Если в чате никто не крутил заданное время, отправляет напоминание (один раз за паузу)."""
    await READY.wait()
    while True:
        await asyncio.sleep(30)
        if not remind["on"]:
            continue
        now = time.time()
        for chat_id in ALLOWED_CHAT_IDS:
            started = last_spin.setdefault(chat_id, now)  # отсчёт от последней крутки или от запуска бота
            if chat_id in reminded or now - started < remind["minutes"] * 60:
                continue
            reminded.add(chat_id)  # одно напоминание за паузу, даже если отправка не удалась
            try:
                await send_remind(chat_id)
            except Exception as e:
                log.warning("не удалось отправить напоминание в %s: %s", chat_id, e)


# ================== ЗАПУСК, ОБСЛУЖИВАНИЕ, ОШИБКИ ==================
@dp.errors()
async def on_error(event: ErrorEvent):
    """Любая ошибка в обработчике попадает в лог, а кнопка не «зависает» у пользователя."""
    exc = event.exception
    if not (isinstance(exc, TelegramBadRequest) and "not modified" in str(exc).lower()):
        log.error("Ошибка в обработчике: %s", err_text(exc), exc_info=exc)
    cq = getattr(event.update, "callback_query", None)
    if cq:
        try:
            await cq.answer()
        except Exception:
            pass
    return True


@dp.message(Command("status"), PRIV, ADM)
async def adm_status(message: Message):
    up = int(time.time() - START_TIME)
    h, rem = divmod(up, 3600)
    userbot = "подключён" if ub is not None else "не подключён (/login)"
    if ub is None:
        storage = "только локально (после перезапуска сбросится)"
    elif not store_state["safe"]:
        storage = "НЕ загружены из Избранного, сохранение приостановлено (бот повторяет попытку)"
    else:
        storage = "в Избранном аккаунта"
    await message.answer(
        "<b>Состояние бота</b>\n\n"
        f"<blockquote><b>Аккаунт выдачи:</b> {userbot}\n"
        f"<b>Автовыдача:</b> {'включена' if auto_state['on'] else 'выключена'}\n"
        f"<b>Данные хранятся:</b> {storage}\n"
        f"<b>Привязанных чатов:</b> {len(ALLOWED_CHAT_IDS)}\n"
        f"<b>Ждут выбора ячейки:</b> {len(games)}\n"
        f"<b>Работает:</b> {h} ч {rem // 60} мин</blockquote>"
    )


async def background_sync():
    """Подтягивает расход из истории аккаунта в фоне, не задерживая запуск игры."""
    try:
        log.info("Расход пуст, пересчитываю по истории аккаунта")
        log.info(await run_sync())
    except Exception:
        log.exception("фоновый пересчёт расхода")


async def ready_fallback():
    """Игра не ждёт запуск дольше 75 секунд, даже если аккаунт выдачи отвечает медленно."""
    await asyncio.sleep(75)
    if not READY.is_set():
        log.warning("Аккаунт выдачи отвечает слишком долго: запускаю игру без ожидания")
        READY.set()


async def init_services():
    """Фоновый запуск: аккаунт выдачи, загрузка данных. Игра ждёт READY (не дольше 75 секунд)."""
    try:
        have_session = bool(SESSION_STRING) or os.path.exists("session.txt")
        if USERBOT_START_DELAY and API_ID and API_HASH and have_session:
            log.info("Жду %s сек перед подключением аккаунта выдачи", USERBOT_START_DELAY)
            await asyncio.sleep(USERBOT_START_DELAY)
        await start_userbot()
        if ub is not None:
            await storage_load()
        spawn(storage_loop())
    except Exception:
        log.exception("Ошибка при запуске аккаунта выдачи")
    finally:
        READY.set()
        log.info("Бот готов к работе")
    if ub is not None and spent["total"]["n"] == 0:  # данных о расходе нет: считаем в фоне
        spawn(background_sync())


async def maintenance_loop():
    """Раз в 5 минут чистит то, что могло накопиться в памяти."""
    while True:
        await asyncio.sleep(300)
        try:
            now = time.time()
            for gid in [g for g, v in games.items() if now - v.get("t", now) > GAME_TTL]:
                games.pop(gid, None)
            while len(games) > 2000:
                games.pop(next(iter(games)))
            for uid in [u for u, v in login_tmp.items() if now - v.get("t", now) > 600]:
                await drop_login(uid)
            for d in (last_top, last_edit, spin_counter):
                if len(d) > 200:
                    d.clear()
        except Exception:
            log.exception("maintenance error")


async def keep_alive():
    """Пингует собственный адрес, чтобы бесплатный Render не усыплял сервис."""
    if not SELF_URL:
        return
    await asyncio.sleep(60)
    url = SELF_URL.rstrip("/") + "/health"
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as sess:
        while True:
            try:
                async with sess.get(url) as r:
                    await r.read()
            except Exception as e:
                log.debug("self-ping error: %s", e)
            await asyncio.sleep(600)


@dp.shutdown()
async def on_shutdown():
    """Перед остановкой сохраняем данные и аккуратно отключаем аккаунт выдачи."""
    log.info("Остановка бота")
    if ub is not None:
        try:
            if store_state["dirty"] and store_state["safe"]:
                await asyncio.wait_for(storage_save(), 12)
        except Exception as e:
            log.warning("не удалось сохранить данные при остановке: %s", e)
        try:
            await asyncio.wait_for(ub.disconnect(), 10)
        except Exception:
            pass


# ================== ВЕБ-СЕРВЕР ДЛЯ RENDER / UPTIMEROBOT ==================
async def health(_):
    return web.Response(text="OK")


async def start_web():
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 10000))
    await web.TCPSite(runner, "0.0.0.0", port).start()


async def main():
    if not ADMIN_IDS:
        log.warning("ВНИМАНИЕ: переменная ADMIN_IDS пустая, админ-панель и заявки не работают")
    if not ALLOWED_CHAT_IDS:
        log.warning("ВНИМАНИЕ: переменная ALLOWED_CHAT_IDS пустая, бот не работает ни в одном чате")
    load_settings()
    await start_web()  # порт открывается сразу, Render видит, что сервис жив
    spawn(init_services())
    spawn(ready_fallback())
    spawn(maintenance_loop())
    spawn(remind_loop())
    spawn(keep_alive())
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
