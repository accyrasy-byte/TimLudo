import asyncio
import html
import json
import os
import random
import uuid

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

# ================== НАСТРОЙКИ ==================
TOKEN = os.environ["BOT_TOKEN"]
PRIZE_GIVER = "@Tlmoxa01"  # кого тегает бот при выбитом призе
# ID админов через запятую в переменной окружения ADMIN_IDS, например: 123456789,987654321
ADMIN_IDS = {
    int(x) for x in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",") if x
}
JACKPOT_VALUE = 64   # значение 🎰 для 777
MAX_CELLS = 25
SETTINGS_FILE = "settings.json"
# ===============================================

bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

PRIV = F.chat.type == "private"
ADM = F.from_user.id.in_(ADMIN_IDS)

# ---------- настройки (меняются в админ-панели) ----------
settings = {"cells": 3, "prizes": [["🧸 Мишка", 1]]}


def load_settings():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        settings["cells"] = int(data["cells"])
        settings["prizes"] = [[str(n), int(c)] for n, c in data["prizes"]]
    except Exception:
        pass


def save_settings():
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(settings, f, ensure_ascii=False)
    except Exception:
        pass


def total_prizes() -> int:
    return sum(c for _, c in settings["prizes"])


def mention(user) -> str:
    return f'<a href="tg://user?id={user.id}">{html.escape(user.full_name)}</a>'


def make_cells() -> list:
    cells = []
    for name, count in settings["prizes"]:
        cells += [name] * count
    cells += [None] * (settings["cells"] - len(cells))  # None = пустая ячейка
    random.shuffle(cells)
    return cells


def msg_link(chat, message_id: int) -> str | None:
    if chat.username:
        return f"https://t.me/{chat.username}/{message_id}"
    if str(chat.id).startswith("-100"):
        return f"https://t.me/c/{str(chat.id)[4:]}/{message_id}"
    return None


# ================== ДЖЕКПОТ 777 ==================
games: dict[str, dict] = {}


@dp.message(F.dice.emoji == "🎰")
async def on_slot(message: Message):
    if message.chat.type not in ("group", "supergroup"):
        return
    if message.forward_origin is not None:
        return
    if message.dice.value != JACKPOT_VALUE:
        return

    game_id = uuid.uuid4().hex[:8]
    cells = make_cells()
    games[game_id] = {"owner": message.from_user.id, "cells": cells}

    kb = InlineKeyboardBuilder()
    for i in range(len(cells)):
        kb.button(text="🎁", callback_data=f"pick:{game_id}:{i}")
    kb.adjust(5)

    await message.reply(
        f"🎰 <b>Д Ж Е К П О Т</b> 🎰\n\n"
        f"<blockquote>🔥 <b>ДЖЕКПОТ, ПОЗДРАВЛЯЮ</b> {mention(message.from_user)}!</blockquote>\n\n"
        f"<i>Выбери одну из {len(cells)} ячеек и забери свой приз</i> 👇",
        reply_markup=kb.as_markup(),
    )


async def notify_admins(call: CallbackQuery, prize: str):
    user = call.from_user
    uname = f"@{user.username}" if user.username else "нет username"
    chat = call.message.chat
    link = msg_link(chat, call.message.message_id)
    text = (
        "<b>Заявка на выдачу</b>\n\n"
        f"<blockquote><b>Игрок:</b> {mention(user)} ({html.escape(uname)})\n"
        f"<b>ID:</b> <code>{user.id}</code>\n"
        f"<b>Приз:</b> {html.escape(prize)}\n"
        f"<b>Чат:</b> {html.escape(chat.title or str(chat.id))}</blockquote>"
    )
    if link:
        text += f'\n\n<a href="{link}">Перейти к сообщению</a>'
    kb = InlineKeyboardBuilder()
    kb.button(text="Выдано", callback_data="done")
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text, reply_markup=kb.as_markup())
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
        await call.answer("Это не твой джекпот 😉", show_alert=True)
        return

    prize = game["cells"][int(idx)]
    del games[game_id]  # одна попытка

    if prize is None:
        await call.message.edit_text(
            f"<b>Пусто</b>\n\n"
            f"<blockquote>{mention(call.from_user)} открыл пустую ячейку</blockquote>"
        )
    else:
        await call.message.edit_text(
            f"🎉 <b>ПРИЗ ВЫБИТ!</b> 🎉\n\n"
            f"<blockquote>{mention(call.from_user)} выбил: <b><u>{html.escape(prize)}</u></b></blockquote>\n\n"
            f"🔔 {PRIZE_GIVER}, <i>выдай приз!</i> 🎁"
        )
        await notify_admins(call, prize)
    await call.answer()


# ================== АДМИН-ПАНЕЛЬ (личка) ==================
class Edit(StatesGroup):
    cells = State()
    prize = State()


def settings_text() -> str:
    prizes = "\n".join(
        f"{html.escape(n)} × {c}" for n, c in settings["prizes"]
    ) or "<i>нет призов</i>"
    empty = settings["cells"] - total_prizes()
    return (
        "<b>Панель управления</b>\n\n"
        f"<blockquote><b>Ячеек:</b> {settings['cells']}\n<b>Пустых:</b> {empty}</blockquote>\n\n"
        f"<b>Призы:</b>\n<blockquote>{prizes}</blockquote>"
    )


def menu_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="Количество ячеек", callback_data="adm:cells")
    kb.button(text="Добавить приз", callback_data="adm:add")
    kb.button(text="Удалить приз", callback_data="adm:del")
    kb.button(text="Очистить все призы", callback_data="adm:clear")
    kb.adjust(1)
    return kb.as_markup()


def cancel_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="Отмена", callback_data="adm:menu")
    return kb.as_markup()


@dp.message(CommandStart(), PRIV, ADM)
@dp.message(Command("admin"), PRIV, ADM)
async def adm_start(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(settings_text(), reply_markup=menu_kb())


@dp.message(CommandStart(), PRIV)
async def non_admin_start(message: Message):
    await message.answer("<i>Этот бот работает в группах.</i>")


@dp.callback_query(F.data == "adm:menu", ADM)
async def adm_menu(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.message.edit_text(settings_text(), reply_markup=menu_kb())
    await call.answer()


@dp.callback_query(F.data == "adm:cells", ADM)
async def adm_cells(call: CallbackQuery, state: FSMContext):
    await state.set_state(Edit.cells)
    await call.message.edit_text(
        "<b>Количество ячеек</b>\n\n"
        f"<blockquote><i>Отправь число от {max(1, total_prizes())} до {MAX_CELLS}.\n"
        f"Сейчас: {settings['cells']}. Ячейки без приза будут пустыми.</i></blockquote>",
        reply_markup=cancel_kb(),
    )
    await call.answer()


@dp.message(Edit.cells, PRIV, ADM)
async def adm_cells_input(message: Message, state: FSMContext):
    try:
        n = int((message.text or "").strip())
    except ValueError:
        await message.answer("<b>Нужно целое число</b>")
        return
    if n < max(1, total_prizes()) or n > MAX_CELLS:
        await message.answer(
            f"<b>Допустимо от {max(1, total_prizes())} до {MAX_CELLS}</b>\n"
            "<blockquote><i>Призов больше, чем ячеек? Удали лишние призы.</i></blockquote>"
        )
        return
    settings["cells"] = n
    save_settings()
    await state.clear()
    await message.answer(settings_text(), reply_markup=menu_kb())


@dp.callback_query(F.data == "adm:add", ADM)
async def adm_add(call: CallbackQuery, state: FSMContext):
    free = settings["cells"] - total_prizes()
    if free <= 0:
        await call.answer("Все ячейки заняты призами. Увеличь число ячеек.", show_alert=True)
        return
    await state.set_state(Edit.prize)
    await call.message.edit_text(
        "<b>Добавить приз</b>\n\n"
        "<blockquote><i>Отправь название и количество, например:\n"
        "Мишка 1\n🌹 Роза 2\n"
        "Если количество не указано, будет 1.\n"
        f"Свободных ячеек: {free}</i></blockquote>",
        reply_markup=cancel_kb(),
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
    name, count = parse_prize(message.text or "")
    free = settings["cells"] - total_prizes()
    if not name or count < 1:
        await message.answer("<b>Неверный формат</b>\n<blockquote><i>Пример: Мишка 1</i></blockquote>")
        return
    if count > free:
        await message.answer(f"<b>Не хватает ячеек</b>\n<blockquote><i>Свободно: {free}</i></blockquote>")
        return
    for p in settings["prizes"]:
        if p[0] == name:
            p[1] += count
            break
    else:
        settings["prizes"].append([name, count])
    save_settings()
    await state.clear()
    await message.answer(settings_text(), reply_markup=menu_kb())


@dp.callback_query(F.data == "adm:del", ADM)
async def adm_del(call: CallbackQuery):
    if not settings["prizes"]:
        await call.answer("Призов нет", show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    for i, (n, c) in enumerate(settings["prizes"]):
        kb.button(text=f"{n} × {c}", callback_data=f"adm:rm:{i}")
    kb.button(text="Назад", callback_data="adm:menu")
    kb.adjust(1)
    await call.message.edit_text(
        "<b>Удалить приз</b>\n\n<i>Выбери приз:</i>", reply_markup=kb.as_markup()
    )
    await call.answer()


@dp.callback_query(F.data.startswith("adm:rm:"), ADM)
async def adm_rm(call: CallbackQuery):
    i = int(call.data.split(":")[2])
    if 0 <= i < len(settings["prizes"]):
        settings["prizes"].pop(i)
        save_settings()
    await call.message.edit_text(settings_text(), reply_markup=menu_kb())
    await call.answer("Удалено")


@dp.callback_query(F.data == "adm:clear", ADM)
async def adm_clear(call: CallbackQuery):
    settings["prizes"] = []
    save_settings()
    await call.message.edit_text(settings_text(), reply_markup=menu_kb())
    await call.answer("Призы очищены")


@dp.callback_query(F.data == "done", ADM)
async def adm_done(call: CallbackQuery):
    await call.message.edit_text(call.message.html_text + "\n\n<b>Выдано</b>")
    await call.answer()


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
    load_settings()
    await start_web()
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
