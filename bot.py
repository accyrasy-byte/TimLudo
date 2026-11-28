import asyncio
import html
import os
import random
import uuid

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import Message, CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder

TOKEN = os.environ["BOT_TOKEN"]
PRIZE_GIVER = "@Tlmoxa01"
JACKPOT_VALUE = 64  # значение 🎰 для комбинации 777

bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

# games[game_id] = {"owner": user_id, "prizes": [...]}
games: dict[str, dict] = {}


def mention(user) -> str:
    name = html.escape(user.full_name)
    return f'<a href="tg://user?id={user.id}">{name}</a>'


def make_prizes() -> list[str]:
    prizes = ["🧸 Мишка"] * 19 + ["🌹 Роза"] * 4 + ["💐 Букет"] + ["🖼 NFT"]
    random.shuffle(prizes)
    return prizes


@dp.message(F.dice.emoji == "🎰")
async def on_slot(message: Message):
    # только группы
    if message.chat.type not in ("group", "supergroup"):
        return
    # защита от пересланных стикеров-казино
    if message.forward_origin is not None:
        return
    # работает только 777
    if message.dice.value != JACKPOT_VALUE:
        return

    game_id = uuid.uuid4().hex[:8]
    games[game_id] = {"owner": message.from_user.id, "prizes": make_prizes()}

    kb = InlineKeyboardBuilder()
    for i in range(25):
        kb.button(text="🎁", callback_data=f"pick:{game_id}:{i}")
    kb.adjust(5)

    await message.reply(
        f"🎰 <b>Д Ж Е К П О Т</b> 🎰\n\n"
        f"<blockquote>🔥 <b>ДЖЕКПОТ, ПОЗДРАВЛЯЮ</b> {mention(message.from_user)}!</blockquote>\n\n"
        f"<i>Выбери одну из 25 ячеек и забери свой приз</i> 👇",
        reply_markup=kb.as_markup(),
    )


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

    prize = game["prizes"][int(idx)]
    del games[game_id]  # одна попытка

    await call.message.edit_text(
        f"🎉 <b>ПРИЗ ВЫБИТ!</b> 🎉\n\n"
        f"<blockquote>{mention(call.from_user)} выбил: <b><u>{prize}</u></b></blockquote>\n\n"
        f"🔔 {PRIZE_GIVER}, <i>выдай приз!</i> 🎁"
    )
    await call.answer()


# --- мини веб-сервер для Render + UptimeRobot ---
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
    await start_web()
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
