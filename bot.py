import os, asyncio, html
import asyncpg
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command, CommandObject
from aiogram.types import (Message, CallbackQuery,
    InlineKeyboardMarkup, InlineKeyboardButton)
from cryptography.fernet import Fernet

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
DB_URL = os.environ["DATABASE_URL"]
fernet = Fernet(os.environ["FERNET_KEY"].encode())
EMOJI_ID = os.environ.get("PREMIUM_EMOJI_ID", "")

bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
dp = Dispatcher()
pool = None


def icon(fallback):
    if EMOJI_ID:
        return f'<tg-emoji emoji-id="{EMOJI_ID}">{fallback}</tg-emoji>'
    return fallback


def is_admin(uid):
    return uid == ADMIN_ID


def card(row):
    status = "SOLD OUT" if row["sold"] else "AVAILABLE"
    mark = "🔴" if row["sold"] else "🟢"
    return (f"{icon('📧')} <b>#{row['id']}</b>\n"
            f"Email: <code>{html.escape(row['email'])}</code>\n"
            f"Status: {mark} <b>{status}</b>")


def keys(row):
    label = "✅ Mark available" if row["sold"] else "❌ Mark sold out"
    i = row["id"]
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=f"t:{i}")],
        [InlineKeyboardButton(text="🔑 Show password", callback_data=f"p:{i}"),
         InlineKeyboardButton(text="🗑 Delete", callback_data=f"d:{i}")],
    ])


@dp.message(Command("start"))
async def start(m: Message):
    if not is_admin(m.from_user.id):
        return
    await m.answer("Commands:\n/add email password\n/list\n/available\n/sold")


@dp.message(Command("add"))
async def add(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    parts = (command.args or "").split(maxsplit=1)
    if len(parts) != 2:
        return await m.answer("Usage: /add email password")
    enc = fernet.encrypt(parts[1].encode()).decode()
    async with pool.acquire() as c:
        row = await c.fetchrow(
            "insert into accounts(email,password,sold) values($1,$2,false) returning *",
            parts[0], enc)
    await m.answer(card(row), reply_markup=keys(row))
    try:
        await m.delete()
    except Exception:
        pass


async def send_rows(m, where):
    async with pool.acquire() as c:
        rows = await c.fetch(f"select * from accounts {where} order by id")
    if not rows:
        return await m.answer("Nothing here.")
    for r in rows:
        await m.answer(card(r), reply_markup=keys(r))


@dp.message(Command("list"))
async def lst(m: Message):
    if is_admin(m.from_user.id):
        await send_rows(m, "")


@dp.message(Command("available"))
async def avail(m: Message):
    if is_admin(m.from_user.id):
        await send_rows(m, "where sold=false")


@dp.message(Command("sold"))
async def sold(m: Message):
    if is_admin(m.from_user.id):
        await send_rows(m, "where sold=true")


@dp.callback_query(F.data.regexp(r"^[tpd]:\d+$"))
async def cb(q: CallbackQuery):
    if not is_admin(q.from_user.id):
        return await q.answer("Not allowed", show_alert=True)
    act, i = q.data.split(":")
    i = int(i)
    async with pool.acquire() as c:
        if act == "t":
            row = await c.fetchrow(
                "update accounts set sold = not sold where id=$1 returning *", i)
            if row:
                await q.message.edit_text(card(row), reply_markup=keys(row))
            await q.answer("Updated")
        elif act == "p":
            row = await c.fetchrow("select * from accounts where id=$1", i)
            if not row:
                return await q.answer("Not found", show_alert=True)
            pw = fernet.decrypt(row["password"].encode()).decode()
            await q.answer(pw, show_alert=True)
        else:
            await c.execute("delete from accounts where id=$1", i)
            await q.message.edit_text(f"Deleted #{i}")
            await q.answer()


async def health(request):
    return web.Response(text="ok")


async def main():
    global pool
    pool = await asyncpg.create_pool(DB_URL)
    async with pool.acquire() as c:
        await c.execute("""create table if not exists accounts(
            id serial primary key, email text not null,
            password text not null, sold boolean default false)""")
    app = web.Application()
    app.router.add_get("/", health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.environ.get("PORT", 8080))).start()
    await dp.start_polling(bot)


asyncio.run(main())
