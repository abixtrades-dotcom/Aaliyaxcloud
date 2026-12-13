import os
import re
import asyncio
import html
import logging

import asyncpg
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import Message, KeyboardButton, ReplyKeyboardMarkup
from cryptography.fernet import Fernet

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("inventory")

TOKEN = os.environ["BOT_TOKEN"]
DB_URL = os.environ["DATABASE_URL"]
fernet = Fernet(os.environ["FERNET_KEY"].encode())

# ---------------------------------------------------------------
# OWNERS
# Set ADMIN_IDS in Render, e.g.  ADMIN_IDS=111111111,222222222,333333333
# (falls back to the old single ADMIN_ID if ADMIN_IDS is not set)
# ---------------------------------------------------------------
_raw_admins = os.environ.get("ADMIN_IDS") or os.environ.get("ADMIN_ID", "")
ADMIN_IDS = {int(x) for x in _raw_admins.split(",") if x.strip()}
if not ADMIN_IDS:
    raise RuntimeError("Set ADMIN_IDS (comma separated Telegram user IDs)")

# ICON_AVAILABLE=123 becomes ICON["AVAILABLE"] = "123"
ICON = {k[5:]: v.strip() for k, v in os.environ.items()
        if k.startswith("ICON_") and v.strip()}
USE_ICONS = True

bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
dp = Dispatcher()
pool = None
pending = {}  # per-owner state, keyed by user id


def is_admin(m: Message) -> bool:
    return m.from_user is not None and m.from_user.id in ADMIN_IDS


def eid(name):
    return ICON.get(name) if USE_ICONS else None


def em(name, fallback):
    """Premium emoji inside message text, with a normal emoji as fallback."""
    i = eid(name)
    if i:
        return f'<tg-emoji emoji-id="{i}">{fallback}</tg-emoji>'
    return fallback


def btn(text, style, name):
    kw = {"style": style}
    i = eid(name)
    if i:
        kw["icon_custom_emoji_id"] = i
    return KeyboardButton(text=text, **kw)


def menu():
    return ReplyKeyboardMarkup(
        keyboard=[
            [btn("Available", "primary", "AVAILABLE"),
             btn("Sold", "danger", "SOLD"),
             btn("All", "success", "ALL")],
            [btn("Add", "primary", "ADD"),
             btn("Mark Sold", "danger", "MARKSOLD"),
             btn("Mark Available", "success", "MARKAVAIL")],
            [btn("Password", "primary", "PASSWORD"),
             btn("Delete", "danger", "DELETE"),
             btn("Cancel", "success", "CANCEL")],
        ],
        resize_keyboard=True,
        input_field_placeholder="Pick a tool...",
    )


def row_btn(r):
    text = f"#{r['id']} {r['email']}"
    i = eid("CROSS" if r["sold"] else "TICK")
    if i:
        return KeyboardButton(text=text, icon_custom_emoji_id=i)
    mark = "❌" if r["sold"] else "✅"
    return KeyboardButton(text=f"#{r['id']} {mark} {r['email']}")


def picker(rows):
    keyboard = [[row_btn(r)] for r in rows[:90]]
    keyboard.append([btn("Cancel", "success", "CANCEL")])
    return ReplyKeyboardMarkup(
        keyboard=keyboard,
        resize_keyboard=True,
        input_field_placeholder="Choose an account...",
    )


def line(r):
    mark = em("CROSS", "❌") if r["sold"] else em("TICK", "✅")
    return f"{mark} #{r['id']} {html.escape(r['email'])}"


async def send(m, text, kb=None):
    """Send a message. If Telegram rejects the custom emoji, retry without them."""
    global USE_ICONS
    for attempt in (1, 2):
        try:
            t = text() if callable(text) else text
            k = kb() if kb else None
            return await m.answer(t, reply_markup=k)
        except TelegramBadRequest as e:
            if attempt == 2 or not USE_ICONS:
                raise
            log.warning("Custom emoji rejected, switching to plain emoji: %s", e)
            USE_ICONS = False


async def fetch(where=""):
    async with pool.acquire() as c:
        return await c.fetch(f"select * from accounts {where} order by id")


async def show(m, rows):
    if not rows:
        return await send(m, lambda: f"{em('EMPTY', '📭')} Nothing here.", menu)
    await send(m, lambda: "\n".join(line(r) for r in rows), menu)


async def choose(m, uid, action, where, prompt):
    rows = await fetch(where)
    if not rows:
        return await send(m, lambda: f"{em('EMPTY', '📭')} Nothing to choose.", menu)
    pending[uid] = action
    await send(m, prompt, lambda: picker(rows))


@dp.message(Command("start"))
async def start(m: Message):
    if not is_admin(m):
        return
    pending.pop(m.from_user.id, None)
    await send(m, lambda: f"{em('READY', '⚡')} Inventory ready.", menu)


@dp.message(F.text)
async def router(m: Message):
    if not is_admin(m):
        return
    uid = m.from_user.id
    t = m.text.strip()

    if t == "Cancel":
        pending.pop(uid, None)
        return await send(m, lambda: f"{em('CANCELLED', '🚫')} Cancelled.", menu)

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
        return await send(m, lambda: f"{em('ADD', '➕')} Send: email password")

    if t == "Mark Sold":
        return await choose(m, uid, "marksold", "where sold=false",
                            lambda: f"{em('MARKSOLD', '❌')} Which one is sold?")

    if t == "Mark Available":
        return await choose(m, uid, "markavail", "where sold=true",
                            lambda: f"{em('MARKAVAIL', '✅')} Which one is available again?")

    if t == "Password":
        return await choose(m, uid, "password", "",
                            lambda: f"{em('PASSWORD', '🔑')} Show which password?")

    if t == "Delete":
        return await choose(m, uid, "delete", "",
                            lambda: f"{em('DELETE', '🗑')} Delete which one?")

    state = pending.get(uid)

    if state == "add":
        parts = t.split(maxsplit=1)
        if len(parts) != 2:
            return await send(m, "Send: email password")
        enc = fernet.encrypt(parts[1].encode()).decode()
        async with pool.acquire() as c:
            row = await c.fetchrow(
                "insert into accounts(email, password, sold) "
                "values($1, $2, false) returning *", parts[0], enc)
        pending.pop(uid, None)
        try:
            await m.delete()  # remove the message containing the password
        except Exception:
            pass
        return await send(m, lambda: f"{em('ADDED', '➕')} Added\n{line(row)}", menu)

    found = re.match(r"^#(\d+)", t)
    if state in ("marksold", "markavail", "password", "delete") and found:
        i = int(found.group(1))
        pending.pop(uid, None)
        async with pool.acquire() as c:
            if state in ("marksold", "markavail"):
                row = await c.fetchrow(
                    "update accounts set sold=$1 where id=$2 returning *",
                    state == "marksold", i)
                if row:
                    return await send(
                        m, lambda: f"{em('UPDATED', '🔄')} Updated\n{line(row)}", menu)
                return await send(m, "Not found.", menu)

            if state == "password":
                row = await c.fetchrow("select * from accounts where id=$1", i)
                if not row:
                    return await send(m, "Not found.", menu)
                try:
                    pw = fernet.decrypt(row["password"].encode()).decode()
                except Exception:
                    return await send(m, "Could not decrypt this entry.", menu)
                return await send(
                    m,
                    lambda: (f"{em('PASSWORD', '🔑')} {html.escape(row['email'])}\n"
                             f"<tg-spoiler>{html.escape(pw)}</tg-spoiler>"),
                    menu)

            await c.execute("delete from accounts where id=$1", i)
        return await send(m, lambda: f"{em('DELETED', '🗑')} Deleted #{i}", menu)

    await send(m, "Pick a tool.", menu)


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

    log.info("Bot started with %d icon IDs and %d owners", len(ICON), len(ADMIN_IDS))
    await dp.start_polling(bot)


asyncio.run(main())
