import asyncio
import html
import json
import os
import random
import re
import time
import uuid

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, ChatMemberUpdated, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError
from telethon.extensions import html as tl_html
from telethon.sessions import StringSession
from telethon.tl.functions.payments import (
    GetPaymentFormRequest,
    GetStarGiftsRequest,
    GetStarsStatusRequest,
    SendStarsFormRequest,
)
from telethon.tl.types import (
    DocumentAttributeSticker,
    InputInvoiceStarGift,
    InputPeerSelf,
    TextWithEntities,
)

# ================== НАСТРОЙКИ ==================
TOKEN = os.environ["BOT_TOKEN"]
PRIZE_GIVER = "@Tlmoxa01"  # кого тегает бот при выбитом призе
# ID админов через запятую в переменной окружения ADMIN_IDS, например: 123456789,987654321
ADMIN_IDS = {
    int(x) for x in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",") if x
}
# ID чатов, где бот работает, через запятую в переменной ALLOWED_CHAT_IDS
# (например: -1001234567890). В остальных чатах бот сам выходит.
ALLOWED_CHAT_IDS = {
    int(x) for x in os.environ.get("ALLOWED_CHAT_IDS", "").replace(" ", "").split(",") if x
}
# Аккаунт выдачи подарков (юзербот). Данные из my.telegram.org и строка сессии
API_ID = int(os.environ.get("API_ID", "0") or 0)
API_HASH = os.environ.get("API_HASH", "")
SESSION_STRING = os.environ.get("SESSION_STRING", "")
GROUPS = ("group", "supergroup")
# Короткая подпись к самому подарку (без форматирования)
GIFT_NOTE = "Поздравляю с выигрышем!"
# Сообщение победителю в личку от аккаунта выдачи
# (HTML: <b> жирный, <i> курсив, <u> подчёркнутый)
GIFT_TEXT_HTML = (
    "🎉 <b>Поздравляю с выигрышем!</b>\n\n"
    "<i>Оставьте, пожалуйста, отзыв со скриншотом тут</i> — <b>@lutootz</b>"
)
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


def load_settings():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return
    if "auto" in data:
        auto_state["on"] = bool(data["auto"])
    for mode in settings:
        try:
            settings[mode]["cells"] = int(data[mode]["cells"])
            settings[mode]["prizes"] = [[str(n), int(c)] for n, c in data[mode]["prizes"]]
        except Exception:
            pass


def save_settings():
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump({**settings, "auto": auto_state["on"]}, f, ensure_ascii=False)
    except Exception:
        pass


def total_prizes(mode: str) -> int:
    return sum(c for _, c in settings[mode]["prizes"])


def mention(user) -> str:
    return f'<a href="tg://user?id={user.id}">{html.escape(user.full_name)}</a>'


def make_cells(mode: str) -> list:
    cfg = settings[mode]
    cells = []
    for name, count in cfg["prizes"]:
        cells += [name] * count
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
        print("leave error:", chat_id, e)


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
    global ub
    session = SESSION_STRING
    if not session:
        try:
            with open("session.txt", encoding="utf-8") as f:
                session = f.read().strip()
        except Exception:
            session = ""
    if not (API_ID and API_HASH and session):
        print("ВНИМАНИЕ: аккаунт выдачи не подключён. Отправь боту /login в личке")
        return
    try:
        client = TelegramClient(StringSession(session), API_ID, API_HASH)
        await client.connect()
        if not await client.is_user_authorized():
            print("ВНИМАНИЕ: SESSION_STRING недействителен, создай новый")
            await client.disconnect()
            return
        me = await client.get_me()
        ub = client
        print("Аккаунт выдачи подключён:", me.username or me.id)
    except Exception as e:
        print("userbot error:", e)


async def get_gifts() -> list:
    if _gifts_cache["items"] and time.time() - _gifts_cache["t"] < 600:
        return _gifts_cache["items"]
    res = await ub(GetStarGiftsRequest(hash=0))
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
        async for u in ub.iter_participants(chat_id, search=user.first_name or "", limit=200):
            if u.id == user.id:
                return await ub.get_input_entity(u)
    except Exception as e:
        print("participants error:", e)
    return None


async def auto_gift(user, prize: str, chat_id: int) -> tuple[bool, str]:
    """Аккаунт выдачи покупает подарок за свои звёзды и отправляет игроку."""
    if not auto_state["on"]:
        return False, "автовыдача выключена"
    if ub is None:
        return False, "аккаунт выдачи не подключён"
    async with gift_lock:
        try:
            gift = await find_gift(prize)
        except Exception as e:
            return False, f"не удалось получить список подарков: {str(e)[:150]}"
        if not gift:
            return False, "для этого приза нет подходящего подарка"
        peer = await resolve_peer(user, chat_id)
        if peer is None:
            return False, "аккаунт выдачи не видит игрока (его нет в чате или он не писал)"
        try:
            invoice = InputInvoiceStarGift(
                peer=peer,
                gift_id=gift.id,
                message=TextWithEntities(text=GIFT_NOTE, entities=[]),
            )
            form = await ub(GetPaymentFormRequest(invoice=invoice))
            await ub(SendStarsFormRequest(form_id=form.form_id, invoice=invoice))
        except Exception as e:
            return False, str(e)[:200]
    # сообщение победителю в личку (если не дойдёт, подарок уже отправлен)
    try:
        await ub.send_message(peer, GIFT_TEXT_HTML, parse_mode="html")
    except Exception as e:
        print("dm error:", e)
    return True, f"{gift_emoji(gift) or ''} за {gift.stars} звёзд"


# ================== ИГРА В ГРУППЕ ==================
games: dict[str, dict] = {}


@dp.message(F.dice.emoji == "🎰")
async def on_slot(message: Message):
    if message.chat.type not in GROUPS:
        return
    if message.chat.id not in ALLOWED_CHAT_IDS:  # только привязанный чат
        return
    if message.forward_origin is not None:
        return
    mode = COMBOS.get(message.dice.value)
    if not mode:  # остальные комбинации не работают
        return
    combo_name = MODE_TITLES[mode]

    game_id = uuid.uuid4().hex[:8]
    cells = make_cells(mode)
    games[game_id] = {"owner": message.from_user.id, "cells": cells, "combo": combo_name}

    kb = InlineKeyboardBuilder()
    for i in range(len(cells)):
        kb.button(text="🎁", callback_data=f"pick:{game_id}:{i}")
    kb.adjust(5)

    if mode == "jackpot":
        head = (
            f"🎰 <b>Д Ж Е К П О Т</b> 🎰\n\n"
            f"<blockquote>🔥 <b>ДЖЕКПОТ, ПОЗДРАВЛЯЮ</b> {mention(message.from_user)}!</blockquote>"
        )
    else:
        head = (
            f"🎰 <b>{combo_name.upper()}</b> 🎰\n\n"
            f"<blockquote>🔥 <b>ПОЗДРАВЛЯЮ</b> {mention(message.from_user)}!</blockquote>"
        )
    await message.reply(
        f"{head}\n\n<i>Выбери одну из {len(cells)} ячеек и забери свой приз</i> 👇",
        reply_markup=kb.as_markup(),
    )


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
        kb.button(text="Выдано", callback_data="done")
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text, reply_markup=kb.as_markup() if not done else None)
        except Exception as e:  # админ не нажимал /start у бота
            print("notify error:", admin_id, e)


@dp.callback_query(F.data.startswith("pick:"))
async def on_pick(call: CallbackQuery):
    _, game_id, idx = call.data.split(":")
    game = games.get(game_id)
    if not game:
        await call.answer("Игра устарела или уже сыграна.", show_alert=True)
        return
    if call.from_user.id != game["owner"]:
        await call.answer("Это не твой приз 😉", show_alert=True)
        return

    prize = game["cells"][int(idx)]
    del games[game_id]  # одна попытка, повторно подарок не уйдёт
    await call.answer()

    if prize is None:
        await call.message.edit_text(
            f"<b>Пусто</b>\n\n"
            f"<blockquote>{mention(call.from_user)} открыл пустую ячейку</blockquote>"
        )
        return

    ok, info = await auto_gift(call.from_user, prize, call.message.chat.id)
    head = (
        f"🎉 <b>ПРИЗ ВЫБИТ!</b> 🎉\n\n"
        f"<blockquote>{mention(call.from_user)} выбил: <b><u>{html.escape(prize)}</u></b></blockquote>\n\n"
    )
    if ok:
        await call.message.edit_text(head + "🎁 <i>Приз отправлен автоматически</i>")
        await notify_admins(call, prize, game["combo"], f"Выдано автоматически: {info}", done=True)
    else:
        # автовыдача не сработала: вручную, как раньше
        await call.message.edit_text(head + f"🔔 {PRIZE_GIVER}, <i>выдай приз!</i> 🎁")
        await notify_admins(call, prize, game["combo"], f"Автовыдача не сработала: {info}", done=False)


# ================== АДМИН-ПАНЕЛЬ (личка) ==================
class Edit(StatesGroup):
    cells = State()
    prize = State()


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
    kb.button(text="Добавить приз", callback_data=f"adm:add:{mode}")
    kb.button(text="Удалить приз", callback_data=f"adm:del:{mode}")
    kb.button(text="Очистить все призы", callback_data=f"adm:clear:{mode}")
    kb.button(text="Назад", callback_data="adm:menu")
    kb.adjust(1)
    return kb.as_markup()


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
        res = await ub(GetStarsStatusRequest(peer=InputPeerSelf()))
        bal = getattr(res.balance, "amount", res.balance)
    except Exception as e:
        await message.answer(f"<b>Ошибка:</b> {html.escape(str(e)[:200])}")
        return
    await message.answer(f"<b>Баланс аккаунта выдачи:</b> {bal} звёзд")


@dp.callback_query(F.data.startswith("adm:m:"), ADM)
async def adm_mode(call: CallbackQuery, state: FSMContext):
    await state.clear()
    mode = call.data.split(":")[2]
    await call.message.edit_text(mode_text(mode), reply_markup=mode_kb(mode))
    await call.answer()


@dp.callback_query(F.data.startswith("adm:cells:"), ADM)
async def adm_cells(call: CallbackQuery, state: FSMContext):
    mode = call.data.split(":")[2]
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


@dp.message(Edit.cells, PRIV, ADM)
async def adm_cells_input(message: Message, state: FSMContext):
    mode = (await state.get_data()).get("mode", "jackpot")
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
    mode = call.data.split(":")[2]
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


@dp.message(Edit.prize, PRIV, ADM)
async def adm_add_input(message: Message, state: FSMContext):
    mode = (await state.get_data()).get("mode", "jackpot")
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
    mode = call.data.split(":")[2]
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
    i = int(i)
    if 0 <= i < len(settings[mode]["prizes"]):
        settings[mode]["prizes"].pop(i)
        save_settings()
    await call.message.edit_text(mode_text(mode), reply_markup=mode_kb(mode))
    await call.answer("Удалено")


@dp.callback_query(F.data.startswith("adm:clear:"), ADM)
async def adm_clear(call: CallbackQuery):
    mode = call.data.split(":")[2]
    settings[mode]["prizes"] = []
    save_settings()
    await call.message.edit_text(mode_text(mode), reply_markup=mode_kb(mode))
    await call.answer("Призы очищены")


@dp.callback_query(F.data == "done", ADM)
async def adm_done(call: CallbackQuery):
    await call.message.edit_text(call.message.html_text + "\n\n<b>Выдано</b>")
    await call.answer()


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


@dp.message(Login.phone, PRIV, ADM)
async def login_phone(message: Message, state: FSMContext):
    phone = (message.text or "").strip().replace(" ", "")
    client = TelegramClient(StringSession(), API_ID, API_HASH)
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
    }
    await state.set_state(Login.code)
    await message.answer(
        "<b>Код отправлен</b> в Telegram на этот аккаунт\n\n"
        "<blockquote><i>Отправь код, разделив цифры пробелами, например: 1 2 3 4 5\n"
        "Так Telegram не отклонит его. Сообщение с кодом бот сразу удалит.</i></blockquote>"
    )


@dp.message(Login.code, PRIV, ADM)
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
    except Exception as e:
        await drop_login(uid)
        await state.clear()
        await message.answer(
            f"<b>Ошибка:</b> {html.escape(str(e)[:200])}\n\n"
            "Запроси новый код: /login"
        )
        return
    await finish_login(message, state, data["client"])


@dp.message(Login.password, PRIV, ADM)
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


# ================== ВЕБ-СЕРВЕР ДЛЯ RENDER / UPTIMEROBOT ==================
async def health(_):
    return web.Response(text="OK")


async def start_web():
    app = web.Application()
    app.router.add_get("/", health)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 10000))
    await web.TCPSite(runner, "0.0.0.0", port).start()


async def main():
    if not ADMIN_IDS:
        print("ВНИМАНИЕ: переменная ADMIN_IDS пустая, админ-панель и заявки не работают")
    if not ALLOWED_CHAT_IDS:
        print("ВНИМАНИЕ: переменная ALLOWED_CHAT_IDS пустая, бот не работает ни в одном чате")
    load_settings()
    await start_userbot()
    await start_web()
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
