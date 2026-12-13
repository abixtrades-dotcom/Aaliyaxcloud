import os, re, asyncio, html
import asyncpg
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command
from aiogram.types import Message, KeyboardButton, ReplyKeyboardMarkup
from cryptography.fernet import Fernet

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
DB_URL = os.environ["DATABASE_URL"]
fernet = Fernet(os.environ["FERNET_KEY"].encode())

bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
dp = Dispatcher()
pool = None
pending = {}


def btn(text, style=None, env=None):
    kw = {}
    if style:
        kw["style"] = style
    eid = os.environ.get(env or "", "")
    if eid:
        kw["icon_custom_emoji_id"] = eid
    return KeyboardButton(text=text, **kw)


def menu():
    return ReplyKeyboardMarkup(
        keyboard=[
            [btn("Available", "success", "ICON_AVAILABLE"),
             btn("Sold", "danger", "ICON_SOLD"),
             btn("All", "primary", "ICON_ALL")],
            [btn("Add", "primary", "ICON_ADD"),
             btn("Mark Sold", "danger", "ICON_MARKSOLD"),
             btn("Mark Available", "success", "ICON_MARKAVAIL")],
            [btn("Password", "primary", "ICON_PASSWORD"),
             btn("Delete", "danger", "ICON_DELETE"),
             btn("Cancel")],
        ],
        resize_keyboard=True,
        input_field_placeholder="Pick a tool...",
    )


def picker(rows):
    keyboard = [[KeyboardButton(text=line(r))] for r in rows]
    keyboard.append([KeyboardButton(text="Cancel")])
    return ReplyKeyboardMarkup(keyboard=keyboard, resize_keyboard=True,
                               input_field_placeholder="Choose an account...")


def line(r):
    mark = "🔴" if r["sold"] else "🟢"
    return f"#{r['id']} {mark} {r['email']}"


async def fetch(where=""):
    async with pool.acquire() as c:
        return await c.fetch(f"select * from accounts {where} order by id")


async def show(m, rows):
    if not rows:
        return await m.answer("Nothing here.", reply_markup=menu())
    text = "\n".join(html.escape(line(r)) for r in rows)
    await m.answer(text, reply_markup=menu())


async def choose(m, uid, action, where, prompt):
    rows = await fetch(where)
    if not rows:
        return await m.answer("Nothing to choose.", reply_markup=menu())
    pending[uid] = action
    await m.answer(prompt, reply_markup=picker(rows))


@dp.message(Command("start"))
async def start(m: Message):
    if m.from_user.id != ADMIN_ID:
        return
    pending.pop(m.from_user.id, None)
    await m.answer("Inventory ready.", reply_markup=menu())


@dp.message(F.text)
async def router(m: Message):
    uid = m.from_user.id
    if uid != ADMIN_ID:
        return
    t = m.text.strip()

    if t == "Cancel":
        pending.pop(uid, None)
        return await m.answer("Cancelled.", reply_markup=menu())
    if t == "Available":
        pending.pop(uid, None)
        return await show(m, await fetch("where sold=false"))
    if t == "Sold":
        pending.pop(uid, None)
        return await show(m, await fetch("where sold=true"))
    if t == "All":
        pending.pop(uid, None)
        return await show(m, await fetch())
    if t == "Add":
        pending[uid] = "add"
        return await m.answer("Send: email password")
    if t == "Mark Sold":
        return await choose(m, uid, "marksold", "where sold=false",
                            "Which one is sold?")
    if t == "Mark Available":
        return await choose(m, uid, "markavail", "where sold=true",
                            "Which one is available again?")
    if t == "Password":
        return await choose(m, uid, "password", "", "Show which password?")
    if t == "Delete":
        return await choose(m, uid, "delete", "", "Delete which one?")

    state = pending.get(uid)

    if state == "add":
        parts = t.split(maxsplit=1)
        if len(parts) != 2:
            return await m.answer("Send: email password")
        enc = fernet.encrypt(parts[1].encode()).decode()
        async with pool.acquire() as c:
            row = await c.fetchrow(
                "insert into accounts(email,password,sold) "
                "values($1,$2,false) returning *", parts[0], enc)
        pending.pop(uid, None)
        try:
            await m.delete()
        except Exception:
            pass
        return await m.answer(f"Added {html.escape(line(row))}",
                              reply_markup=menu())

    found = re.match(r"^#(\d+)", t)
    if state in ("marksold", "markavail", "password", "delete") and found:
        i = int(found.group(1))
        pending.pop(uid, None)
        async with pool.acquire() as c:
            if state in ("marksold", "markavail"):
                row = await c.fetchrow(
                    "update accounts set sold=$1 where id=$2 returning *",
                    state == "marksold", i)
                msg = f"Updated {html.escape(line(row))}" if row else "Not found."
            elif state == "password":
                row = await c.fetchrow("select * from accounts where id=$1", i)
                if row:
                    pw = fernet.decrypt(row["password"].encode()).decode()
                    msg = (f"{html.escape(row['email'])}\n"
                           f"<tg-spoiler>{html.escape(pw)}</tg-spoiler>")
                else:
                    msg = "Not found."
            else:
                await c.execute("delete from accounts where id=$1", i)
                msg = f"Deleted #{i}"
        return await m.answer(msg, reply_markup=menu())

    await m.answer("Pick a tool.", reply_markup=menu())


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
    await web.TCPSite(runner, "0.0.0.0",
                      int(os.environ.get("PORT", 8080))).start()
    await dp.start_polling(bot)


asyncio.run(main())
