import os
import re
import asyncio
import html
import logging
from datetime import datetime, timezone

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

PAGE_SIZE = 8            # accounts per page in the picker
PW_LIFETIME = 30         # seconds before a revealed password deletes itself
PICK_ACTIONS = {"marksold", "markavail", "password", "delete"}
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
dp = Dispatcher()
pool = None
pending = {}   # per-owner state, keyed by user id
tasks = set()  # keeps background tasks alive


# ---------------------------------------------------------------
# Helpers: owners, icons, buttons
# ---------------------------------------------------------------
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
            [btn("Search", "primary", "SEARCH"),
             btn("Stats", "success", "STATS")],
        ],
        resize_keyboard=True,
        input_field_placeholder="Pick a tool...",
    )


def confirm_kb():
    return ReplyKeyboardMarkup(
        keyboard=[[btn("Confirm Delete", "danger", "DELETE"),
                   btn("Keep", "success", "TICK")]],
        resize_keyboard=True,
        input_field_placeholder="Sure?",
    )


def row_btn(r):
    text = f"#{r['id']} {r['email']}"
    i = eid("CROSS" if r["sold"] else "TICK")
    if i:
        return KeyboardButton(text=text, icon_custom_emoji_id=i)
    mark = "❌" if r["sold"] else "✅"
    return KeyboardButton(text=f"#{r['id']} {mark} {r['email']}")


def picker(rows, page):
    pages = max(1, -(-len(rows) // PAGE_SIZE))
    page = min(max(page, 0), pages - 1)
    chunk = rows[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    keyboard = [[row_btn(r)] for r in chunk]
    nav = []
    if page > 0:
        nav.append(btn("◀ Prev", "primary", "PREV"))
    if page < pages - 1:
        nav.append(btn("Next ▶", "primary", "NEXT"))
    if nav:
        keyboard.append(nav)
    keyboard.append([btn("Cancel", "success", "CANCEL")])
    return ReplyKeyboardMarkup(
        keyboard=keyboard,
        resize_keyboard=True,
        input_field_placeholder="Choose an account...",
    )


# ---------------------------------------------------------------
# Helpers: text formatting
# ---------------------------------------------------------------
def ago(ts):
    if not ts:
        return ""
    secs = int((datetime.now(timezone.utc) - ts).total_seconds())
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= n:
            return f"{secs // n}{unit} ago"
    return "just now"


def line(r, age=False):
    mark = em("CROSS", "❌") if r["sold"] else em("TICK", "✅")
    s = f"{mark} <b>#{r['id']}</b> <code>{html.escape(r['email'])}</code>"
    if age and r["sold"] and r["sold_at"]:
        s += f" · <i>sold {ago(r['sold_at'])}</i>"
    return s


def dash_text(total, avail, sold):
    return (f"{em('STATS', '📊')} <b>{total}</b> total  ·  "
            f"{em('TICK', '✅')} <b>{avail}</b> available  ·  "
            f"{em('CROSS', '❌')} <b>{sold}</b> sold")


def chunk_lines(lines, limit=3500):
    out, cur, size = [], [], 0
    for ln in lines:
        if size + len(ln) + 1 > limit and cur:
            out.append("\n".join(cur))
            cur, size = [], 0
        cur.append(ln)
        size += len(ln) + 1
    if cur:
        out.append("\n".join(cur))
    return out


def schedule_delete(msg, delay):
    async def _later():
        await asyncio.sleep(delay)
        try:
            await msg.delete()
        except Exception:
            pass
    t = asyncio.create_task(_later())
    tasks.add(t)
    t.add_done_callback(tasks.discard)


# ---------------------------------------------------------------
# Helpers: sending and database
# ---------------------------------------------------------------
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


async def fetch(where="", *args, order="id", limit=None):
    sql = f"select * from accounts {where} order by {order}"
    if limit:
        sql += f" limit {int(limit)}"
    async with pool.acquire() as c:
        return await c.fetch(sql, *args)


async def counts():
    async with pool.acquire() as c:
        r = await c.fetchrow(
            "select count(*) as total, "
            "count(*) filter (where sold) as sold from accounts")
    total, sold = r["total"], r["sold"]
    return total, total - sold, sold


async def reply_with_dash(m, body_fn):
    t, a, s = await counts()
    await send(m, lambda: f"{body_fn()}\n\n{dash_text(t, a, s)}", menu)


async def show(m, rows, title, age=False):
    t, a, s = await counts()
    if not rows:
        return await send(
            m, lambda: f"{em('EMPTY', '📭')} Nothing here.\n\n{dash_text(t, a, s)}", menu)
    chunks = chunk_lines([line(r, age) for r in rows])
    last = len(chunks) - 1
    for i, ch in enumerate(chunks):
        def body(ch=ch, i=i):
            head = f"<b>{title}</b> · {len(rows)}\n\n" if i == 0 else ""
            foot = f"\n\n{dash_text(t, a, s)}" if i == last else ""
            return head + ch + foot
        await send(m, body, menu)


async def send_picker(m, st, rows):
    pages = max(1, -(-len(rows) // PAGE_SIZE))
    st["page"] = min(max(st["page"], 0), pages - 1)
    page = st["page"]
    await send(
        m,
        lambda: f"{st['prompt']()}\n<i>Page {page + 1} of {pages}</i>",
        lambda: picker(rows, page))


async def choose(m, uid, action, where, prompt):
    rows = await fetch(where)
    if not rows:
        return await send(m, lambda: f"{em('EMPTY', '📭')} Nothing to choose.", menu)
    st = {"action": action, "where": where, "page": 0, "prompt": prompt}
    pending[uid] = st
    await send_picker(m, st, rows)


# ---------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------
@dp.message(Command("start"))
async def start(m: Message):
    if not is_admin(m):
        return
    pending.pop(m.from_user.id, None)
    await reply_with_dash(m, lambda: f"{em('READY', '⚡')} <b>Inventory ready.</b>")


@dp.message(F.text)
async def router(m: Message):
    if not is_admin(m):
        return
    uid = m.from_user.id
    t = m.text.strip()
    state = pending.get(uid) or {}
    action = state.get("action")

    if t == "Cancel" or (t == "Keep" and action == "confirm_delete"):
        pending.pop(uid, None)
        return await send(m, lambda: f"{em('CANCELLED', '🚫')} Cancelled.", menu)

    if t == "Available":
        pending.pop(uid, None)
        return await show(m, await fetch("where sold=false"), "Available")

    if t == "Sold":
        pending.pop(uid, None)
        return await show(m, await fetch("where sold=true"), "Sold", age=True)

    if t == "All":
        pending.pop(uid, None)
        return await show(m, await fetch(), "All accounts", age=True)

    if t == "Stats":
        pending.pop(uid, None)
        total, avail, sold = await counts()
        recent = await fetch("where sold=true and sold_at is not null",
                             order="sold_at desc", limit=3)

        def body():
            s = dash_text(total, avail, sold)
            if recent:
                s += "\n\n<b>Recently sold</b>\n" + "\n".join(
                    line(r, age=True) for r in recent)
            return s
        return await send(m, body, menu)

    if t == "Search":
        pending[uid] = {"action": "search"}
        return await send(m, lambda: f"{em('SEARCH', '🔎')} Type part of an email.")

    if t == "Add":
        pending[uid] = {"action": "add"}
        return await send(
            m, lambda: f"{em('ADD', '➕')} Send: email password\n"
                       f"<i>Send several lines to add many at once.</i>")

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

    if t in ("◀ Prev", "Next ▶") and action in PICK_ACTIONS:
        state["page"] += 1 if t.startswith("Next") else -1
        return await send_picker(m, state, await fetch(state["where"]))

    if t == "Confirm Delete" and action == "confirm_delete":
        i = state["id"]
        pending.pop(uid, None)
        async with pool.acquire() as c:
            await c.execute("delete from accounts where id=$1", i)
        return await reply_with_dash(m, lambda: f"{em('DELETED', '🗑')} Deleted #{i}")

    if action == "search":
        pending.pop(uid, None)
        needle = t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        rows = await fetch("where email ilike $1", f"%{needle}%")
        return await show(m, rows, f"Search: {html.escape(t[:40])}", age=True)

    if action == "add":
        entries, bad = [], []
        for raw in t.splitlines():
            raw = raw.strip()
            if not raw:
                continue
            parts = raw.split(maxsplit=1)
            if len(parts) != 2 or not EMAIL_RE.match(parts[0]):
                bad.append(parts[0][:40])
                continue
            entries.append((parts[0].lower(), parts[1]))
        if not entries:
            return await send(m, "Send: email password (one per line)")

        added, dupes = [], []
        async with pool.acquire() as c:
            for email, pw in entries:
                if await c.fetchval(
                        "select 1 from accounts where lower(email)=$1", email):
                    dupes.append(email)
                    continue
                enc = fernet.encrypt(pw.encode()).decode()
                row = await c.fetchrow(
                    "insert into accounts(email, password, sold) "
                    "values($1, $2, false) returning *", email, enc)
                added.append(row)
        pending.pop(uid, None)
        try:
            await m.delete()  # remove the message containing the password
        except Exception:
            pass

        def body():
            s = f"{em('ADDED', '➕')} Added <b>{len(added)}</b>"
            if added:
                s += "\n" + "\n".join(line(r) for r in added)
            if dupes:
                s += "\n\n<i>Skipped duplicates:</i> " + ", ".join(
                    html.escape(d) for d in dupes)
            if bad:
                s += "\n<i>Skipped invalid:</i> " + ", ".join(
                    html.escape(b) for b in bad)
            return s
        return await reply_with_dash(m, body)

    found = re.match(r"^#(\d+)", t)
    if action in PICK_ACTIONS and found:
        i = int(found.group(1))

        if action == "delete":
            rows = await fetch("where id=$1", i)
            if not rows:
                pending.pop(uid, None)
                return await send(m, "Not found.", menu)
            row = rows[0]
            pending[uid] = {"action": "confirm_delete", "id": i}
            return await send(
                m, lambda: f"{em('DELETE', '🗑')} <b>Delete this account?</b>\n\n{line(row)}",
                confirm_kb)

        pending.pop(uid, None)
        async with pool.acquire() as c:
            if action in ("marksold", "markavail"):
                row = await c.fetchrow(
                    "update accounts set sold=$1::boolean, "
                    "sold_at=case when $1::boolean then now() else null end "
                    "where id=$2 returning *", action == "marksold", i)
                if not row:
                    return await send(m, "Not found.", menu)
                return await reply_with_dash(
                    m, lambda: f"{em('UPDATED', '🔄')} Updated\n{line(row, age=True)}")

            row = await c.fetchrow("select * from accounts where id=$1", i)
        if not row:
            return await send(m, "Not found.", menu)
        try:
            pw = fernet.decrypt(row["password"].encode()).decode()
        except Exception:
            return await send(m, "Could not decrypt this entry.", menu)
        msg = await send(
            m,
            lambda: (f"{em('PASSWORD', '🔑')} <code>{html.escape(row['email'])}</code>\n"
                     f"<tg-spoiler>{html.escape(pw)}</tg-spoiler>\n"
                     f"<i>This message deletes itself in {PW_LIFETIME}s.</i>"),
            menu)
        if msg:
            schedule_delete(msg, PW_LIFETIME)
        return

    await send(m, "Pick a tool.", menu)


async def health(request):
    return web.Response(text="ok")


async def main():
    global pool
    pool = await asyncpg.create_pool(
        DB_URL, min_size=1, max_size=5, statement_cache_size=0)
    async with pool.acquire() as c:
        await c.execute("""create table if not exists accounts(
            id serial primary key, email text not null,
            password text not null, sold boolean default false)""")
        await c.execute(
            "alter table accounts add column if not exists "
            "created_at timestamptz default now()")
        await c.execute(
            "alter table accounts add column if not exists sold_at timestamptz")

    app = web.Application()
    app.router.add_get("/", health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.environ.get("PORT", 8080))).start()

    log.info("Bot started with %d icon IDs and %d owners", len(ICON), len(ADMIN_IDS))
    await dp.start_polling(bot)


asyncio.run(main())
