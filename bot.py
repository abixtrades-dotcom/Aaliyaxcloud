import os
import re
import io
import csv
import asyncio
import html
import logging
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
import asyncpg
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import Message, KeyboardButton, ReplyKeyboardMarkup, BufferedInputFile
from cryptography.fernet import Fernet
from PIL import Image, ImageDraw, ImageFont
esc = html.escape
logging.basicConfig(level=logging.INFO)
log = logging.getLogger('inventory')
TOKEN = os.environ['BOT_TOKEN']
DB_URL = os.environ['DATABASE_URL']
fernet = Fernet(os.environ['FERNET_KEY'].encode())
_raw_admins = os.environ.get('ADMIN_IDS') or os.environ.get('ADMIN_ID', '')
ADM = {int(x) for x in _raw_admins.split(',') if x.strip()}
if not ADM:
	raise RuntimeError('Set ADMIN_IDS (comma separated Telegram user IDs)')
IC = {k[5:]: v.strip() for k, v in os.environ.items() if k.startswith('ICON_') and v.strip()}
UI = True
PS = 8
PWL = 30
LOWS = int(os.environ.get('LOW_STOCK', '3'))
TZ = timezone(timedelta(minutes=int(os.environ.get('TZ_OFFSET_MIN', '330'))))
PICKA = {'marksold', 'markavail', 'password', 'delete', 'edit', 'check'}
EDITF = {'edit_email', 'edit_pw', 'edit_note'}
ERE = re.compile('^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$')
bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode='HTML'))
dp = Dispatcher()
db = None
pend = {}
tasks = set()
ST = {}
CUR = ContextVar('owner', default=0)
_ids = [int(x) for x in _raw_admins.split(',') if x.strip()]
LEGACY_OWNER = int(os.environ.get('LEGACY_OWNER_ID') or _ids[0])
def isadm(m: Message) -> bool:
	return m.from_user is not None and m.from_user.id in ADM and (m.chat.type == 'private')
def eid(name):
	return IC.get(name) if UI else None
def em(name, fallback):
	i = eid(name)
	if i:
		return f'<tg-emoji emoji-id="{i}">{fallback}</tg-emoji>'
	return fallback
def btn(text, style, name):
	kw = {'style': style}
	i = eid(name)
	if i:
		kw['icon_custom_emoji_id'] = i
	return KeyboardButton(text=text, **kw)
def menu():
	s = ST.get(CUR.get(), {'total': 0, 'avail': 0, 'sold': 0})
	return ReplyKeyboardMarkup(keyboard=[[btn(f'Available · {s['avail']}', 'primary', 'AVAILABLE'), btn(f'Sold · {s['sold']}', 'danger', 'SOLD'), btn(f'All · {s['total']}', 'success', 'ALL')], [btn('Add', 'primary', 'ADD'), btn('Mark Sold', 'danger', 'MARKSOLD'), btn('Mark Available', 'success', 'MARKAVAIL')], [btn('Password', 'primary', 'PASSWORD'), btn('Edit', 'primary', 'EDIT'), btn('Delete', 'danger', 'DELETE')], [btn('Search', 'primary', 'SEARCH'), btn('Stats', 'success', 'STATS'), btn('Export', 'success', 'EXPORT')], [btn('Check', 'primary', 'CHECK')]], resize_keyboard=True, is_persistent=True, input_field_placeholder='Pick a tool...')
def xkb(placeholder='Type here...'):
	return ReplyKeyboardMarkup(keyboard=[[btn('Cancel', 'success', 'CANCEL')]], resize_keyboard=True, is_persistent=True, input_field_placeholder=placeholder)
def ckb():
	return ReplyKeyboardMarkup(keyboard=[[btn('Confirm Delete', 'danger', 'CONFIRM'), btn('Keep', 'success', 'KEEP')]], resize_keyboard=True, is_persistent=True, input_field_placeholder='Sure?')
def ekb():
	return ReplyKeyboardMarkup(keyboard=[[btn('Edit Email', 'primary', 'EMAIL'), btn('Edit Password', 'primary', 'PASSWORD')], [btn('Edit Note', 'primary', 'NOTE'), btn('Cancel', 'success', 'CANCEL')]], resize_keyboard=True, is_persistent=True, input_field_placeholder='What to change?')
def rbtn(r):
	text = f'#{r['num']} {r['email']}'
	i = eid('CROSS' if r['sold'] else 'TICK')
	if i:
		return KeyboardButton(text=text, icon_custom_emoji_id=i)
	mark = '❌' if r['sold'] else '✅'
	return KeyboardButton(text=f'#{r['num']} {mark} {r['email']}')
def pick(rows, page, last='Cancel'):
	pages = max(1, -(-len(rows) // PS))
	page = min(max(page, 0), pages - 1)
	chunk = rows[page * PS:(page + 1) * PS]
	keyboard = [[rbtn(r)] for r in chunk]
	nav = []
	if page > 0:
		nav.append(btn('◀ Prev', 'primary', 'PREV'))
	if page < pages - 1:
		nav.append(btn('Next ▶', 'primary', 'NEXT'))
	if nav:
		keyboard.append(nav)
	keyboard.append([btn(last, 'success', 'DONE' if last == 'Done' else 'CANCEL')])
	return ReplyKeyboardMarkup(keyboard=keyboard, resize_keyboard=True, is_persistent=True, input_field_placeholder='Choose an account...')
FONTS = ['/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf', '/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf', '/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf', 'DejaVuSans-Bold.ttf', 'arialbd.ttf']
def font(size):
	for p in FONTS:
		try:
			return ImageFont.truetype(p, size)
		except Exception:
			pass
	try:
		return ImageFont.load_default(size)
	except Exception:
		return ImageFont.load_default()
def status_card(r):
	sold = bool(r['sold'])
	top, bot_, accent = ((127, 29, 29), (220, 38, 38), (254, 202, 202)) if sold else ((20, 83, 45), (22, 163, 74), (187, 247, 208))
	W, H = 900, 520
	img = Image.new('RGB', (W, H), top)
	d = ImageDraw.Draw(img)
	for y in range(H):
		k = y / H
		d.line([(0, y), (W, y)], fill=tuple(int(top[i] + (bot_[i] - top[i]) * k) for i in range(3)))
	d.rounded_rectangle((30, 30, W - 30, H - 30), radius=36, outline=(255, 255, 255), width=3)
	cx, cy = 130, 140
	d.ellipse((cx - 55, cy - 55, cx + 55, cy + 55), fill=(255, 255, 255))
	if sold:
		d.line((cx - 24, cy - 24, cx + 24, cy + 24), fill=bot_, width=14)
		d.line((cx - 24, cy + 24, cx + 24, cy - 24), fill=bot_, width=14)
	else:
		d.line((cx - 26, cy + 2, cx - 6, cy + 24), fill=bot_, width=14)
		d.line((cx - 8, cy + 24, cx + 28, cy - 22), fill=bot_, width=14)
	d.text((220, 140), 'UNAVAILABLE' if sold else 'AVAILABLE', font=font(64), fill=(255, 255, 255), anchor='lm')
	email = r['email']
	size = 46
	while size > 22 and d.textlength(email, font=font(size)) > W - 120:
		size -= 2
	d.text((60, 270), email, font=font(size), fill=(255, 255, 255), anchor='lm')
	sub = f"Account #{r['num']}"
	if sold and r['sold_at']:
		sub += f"  -  sold {ago(r['sold_at'])}"
	d.text((60, 345), sub, font=font(32), fill=accent, anchor='lm')
	if r['note']:
		d.text((60, 410), 'Note: ' + r['note'][:45], font=font(30), fill=accent, anchor='lm')
	buf = io.BytesIO()
	img.save(buf, 'PNG')
	return buf.getvalue()
def ago(ts):
	if not ts:
		return ''
	secs = int((datetime.now(timezone.utc) - ts).total_seconds())
	for unit, n in (('d', 86400), ('h', 3600), ('m', 60)):
		if secs >= n:
			return f'{secs // n}{unit} ago'
	return 'just now'
def greet(name):
	h = datetime.now(TZ).hour
	part = 'morning' if h < 12 else 'afternoon' if h < 17 else 'evening'
	return f'Good {part}, {esc(name or 'Sir')}'
def line(r, age=False):
	mark = em('CROSS', '❌') if r['sold'] else em('TICK', '✅')
	s = f'{mark} <b>#{r['num']}</b> <code>{esc(r['email'])}</code>'
	if age and r['sold'] and r['sold_at']:
		s += f' · <i>sold {ago(r['sold_at'])}</i>'
	if r['note']:
		s += f' · <i>{esc(r['note'][:30])}</i>'
	return s
def card(r):
	s = f'{em('EMAIL', '✉️')} <code>{esc(r['email'])}</code>\n'
	if r['sold']:
		s += f'{em('CROSS', '❌')} <b>Sold</b>'
		if r['sold_at']:
			s += f' · {ago(r['sold_at'])}'
	else:
		s += f'{em('TICK', '✅')} <b>Available</b>'
	if r['created_at']:
		s += f'\n{em('CLOCK', '🕒')} Added {ago(r['created_at'])}'
	if r['note']:
		s += f'\n{em('NOTE', '📝')} {esc(r['note'])}'
	return s
def bar(avail, total, width=10):
	if not total:
		return '▱' * width
	filled = round(width * avail / total)
	return '▰' * filled + '▱' * (width - filled)
def dash(total, avail, sold):
	s = f'{em('STATS', '📊')} <b>{total}</b> total  ·  {em('TICK', '✅')} <b>{avail}</b> available  ·  {em('CROSS', '❌')} <b>{sold}</b> sold'
	if total:
		pct = round(100 * avail / total)
		s += f'\n{em('STOCK', '📦')} {bar(avail, total)} <b>{pct}%</b> in stock'
	if total and avail <= LOWS:
		warn = '<b>Out of stock</b>' if avail == 0 else f'<b>Low stock:</b> {avail} left'
		s += f'\n{em('WARN', '⚠️')} {warn}'
	return s
def chk(lines, limit=3500):
	out, cur, size = ([], [], 0)
	for ln in lines:
		if size + len(ln) + 1 > limit and cur:
			out.append('\n'.join(cur))
			cur, size = ([], 0)
		cur.append(ln)
		size += len(ln) + 1
	if cur:
		out.append('\n'.join(cur))
	return out
def scell(v):
	v = '' if v is None else str(v)
	return "'" + v if v[:1] in ('=', '+', '-', '@') else v
def sdel(msg, delay):
	async def _later():
		await asyncio.sleep(delay)
		try:
			await msg.delete()
		except Exception:
			pass
	t = asyncio.create_task(_later())
	tasks.add(t)
	t.add_done_callback(tasks.discard)
async def send(m, text, kb=None):
	global UI
	for attempt in (1, 2):
		try:
			t = text() if callable(text) else text
			k = kb() if kb else None
			return await m.answer(t, reply_markup=k)
		except TelegramBadRequest as e:
			if attempt == 2 or not UI:
				raise
			log.warning('Custom emoji rejected, switching to plain emoji: %s', e)
			UI = False
async def fetch(where='', *args, order='id', limit=None):
	owner = CUR.get()
	sub = f'select *, row_number() over (order by id) as num from accounts where owner_id=${len(args) + 1}'
	args = (*args, owner)
	sql = f'select * from ({sub}) a {where} order by {order}'
	if limit:
		sql += f' limit {int(limit)}'
	async with db.acquire() as c:
		return await c.fetch(sql, *args)
async def one(account_id):
	rows = await fetch('where id=$1', account_id)
	return rows[0] if rows else None
async def cnt():
	async with db.acquire() as c:
		r = await c.fetchrow('select count(*) as total, count(*) filter (where sold) as sold from accounts where owner_id=$1', CUR.get())
	total, sold = (r['total'], r['sold'])
	ST[CUR.get()] = {'total': total, 'avail': total - sold, 'sold': sold}
	return (total, total - sold, sold)
async def rwd(m, body_fn):
	t, a, s = await cnt()
	await send(m, lambda: f'{body_fn()}\n\n{dash(t, a, s)}', menu)
async def show(m, rows, title, age=False):
	t, a, s = await cnt()
	if not rows:
		return await send(m, lambda: f'{em('EMPTY', '📭')} Nothing here.\n\n{dash(t, a, s)}', menu)
	chunks = chk([line(r, age) for r in rows])
	last = len(chunks) - 1
	for i, ch in enumerate(chunks):
		def body(ch=ch, i=i):
			head = f'<b>{title}</b> · {len(rows)}\n\n' if i == 0 else ''
			foot = f'\n\n{dash(t, a, s)}' if i == last else ''
			if len(rows) > 10:
				ch = f'<blockquote expandable>{ch}</blockquote>'
			return head + ch + foot
		await send(m, body, menu)
async def spick(m, st, rows):
	pages = max(1, -(-len(rows) // PS))
	st['page'] = min(max(st['page'], 0), pages - 1)
	page = st['page']
	last = 'Done' if st['action'] in ('marksold', 'markavail', 'check') else 'Cancel'
	await send(m, lambda: f'{st['prompt']()}\n<i>Page {page + 1} of {pages}</i>', lambda: pick(rows, page, last))
async def choose(m, uid, action, where, prompt):
	rows = await fetch(where)
	if not rows:
		return await send(m, lambda: f'{em('EMPTY', '📭')} Nothing to choose.', menu)
	st = {'action': action, 'where': where, 'page': 0, 'prompt': prompt}
	pend[uid] = st
	await spick(m, st, rows)
EDIT_PROMPTS = {'Edit Email': ('edit_email', 'new email', lambda: f'{em('EMAIL', '✉️')} Send the new email.'), 'Edit Password': ('edit_pw', 'new password', lambda: f'{em('PASSWORD', '🔑')} Send the new password.'), 'Edit Note': ('edit_note', 'note', lambda: f'{em('NOTE', '📝')} Send a note (a buyer name, say), or - to clear it.')}
@dp.message(Command('start'))
async def start(m: Message):
	if not isadm(m):
		return
	CUR.set(m.from_user.id)
	pend.pop(m.from_user.id, None)
	name = m.from_user.first_name
	await rwd(m, lambda: f'{em('READY', '⚡')} <b>{greet(name)}.</b>\nInventory ready.')
@dp.message(F.text)
async def router(m: Message):
	if m.chat.type != 'private':
		if m.from_user is not None and m.from_user.id in ADM:
			await m.answer('🔒 Please use me in a private chat.')
		return
	if not isadm(m):
		return
	uid = m.from_user.id
	CUR.set(uid)
	t = m.text.strip()
	cmd = re.sub('\\s*·\\s*\\d+$', '', t)
	state = pend.get(uid) or {}
	action = state.get('action')
	if cmd == 'Cancel' or (cmd == 'Keep' and action == 'confirm_delete'):
		pend.pop(uid, None)
		return await send(m, lambda: f'{em('CANCELLED', '🚫')} Cancelled.', menu)
	if cmd == 'Done' and action in ('marksold', 'markavail', 'check'):
		pend.pop(uid, None)
		return await rwd(m, lambda: f'{em('DONE', '🎉')} Done.')
	if cmd == 'Available':
		pend.pop(uid, None)
		return await show(m, await fetch('where sold=false'), 'Available')
	if cmd == 'Sold':
		pend.pop(uid, None)
		return await show(m, await fetch('where sold=true'), 'Sold', age=True)
	if cmd == 'All':
		pend.pop(uid, None)
		return await show(m, await fetch(), 'All accounts', age=True)
	if cmd == 'Stats':
		pend.pop(uid, None)
		total, avail, sold = await cnt()
		recent = await fetch('where sold=true and sold_at is not null', order='sold_at desc', limit=3)
		def body():
			s = dash(total, avail, sold)
			if recent:
				s += '\n\n<b>Recently sold</b>\n' + '\n'.join((line(r, age=True) for r in recent))
			return s
		return await send(m, body, menu)
	if cmd == 'Search':
		pend[uid] = {'action': 'search'}
		return await send(m, lambda: f'{em('SEARCH', '🔎')} Type part of an email.', lambda: xkb('part of an email'))
	if cmd == 'Export':
		pend.pop(uid, None)
		rows = await fetch()
		if not rows:
			return await send(m, lambda: f'{em('EMPTY', '📭')} Nothing to export.', menu)
		buf = io.StringIO()
		w = csv.writer(buf)
		w.writerow(['no', 'email', 'status', 'added_utc', 'sold_utc', 'note'])
		for r in rows:
			w.writerow([r['num'], scell(r['email']), 'sold' if r['sold'] else 'available', r['created_at'].strftime('%Y-%m-%d %H:%M') if r['created_at'] else '', r['sold_at'].strftime('%Y-%m-%d %H:%M') if r['sold_at'] else '', scell(r['note'])])
		data = buf.getvalue().encode('utf-8-sig')
		return await m.answer_document(BufferedInputFile(data, filename='inventory.csv'), caption=f'📤 {len(rows)} accounts · passwords are never exported', reply_markup=menu())
	if cmd == 'Add':
		pend[uid] = {'action': 'add'}
		return await send(m, lambda: f'{em('ADD', '➕')} Send: email password\n<i>Send several lines to add many at once.</i>', lambda: xkb('email password'))
	if cmd == 'Mark Sold':
		return await choose(m, uid, 'marksold', 'where sold=false', lambda: f'{em('MARKSOLD', '❌')} Which one is sold?')
	if cmd == 'Mark Available':
		return await choose(m, uid, 'markavail', 'where sold=true', lambda: f'{em('MARKAVAIL', '✅')} Which one is available again?')
	if cmd == 'Password':
		return await choose(m, uid, 'password', '', lambda: f'{em('PASSWORD', '🔑')} Show which password?')
	if cmd == 'Edit':
		return await choose(m, uid, 'edit', '', lambda: f'{em('EDIT', '✏️')} Edit which one?')
	if cmd == 'Check':
		return await choose(m, uid, 'check', '', lambda: f'{em('SEARCH', '🔎')} Check which one?')
	if cmd == 'Delete':
		return await choose(m, uid, 'delete', '', lambda: f'{em('DELETE', '🗑')} Delete which one?')
	if t in ('◀ Prev', 'Next ▶') and action in PICKA:
		state['page'] += 1 if t.startswith('Next') else -1
		return await spick(m, state, await fetch(state['where']))
	if cmd == 'Confirm Delete' and action == 'confirm_delete':
		i = state['id']
		num = state['num']
		pend.pop(uid, None)
		async with db.acquire() as c:
			await c.execute('delete from accounts where id=$1 and owner_id=$2', i, uid)
		return await rwd(m, lambda: f'{em('DELETED', '🗑')} Deleted #{num}')
	if cmd in EDIT_PROMPTS and action == 'edit_menu':
		key, placeholder, prompt = EDIT_PROMPTS[cmd]
		pend[uid] = {'action': key, 'id': state['id']}
		return await send(m, prompt, lambda: xkb(placeholder))
	if action == 'search':
		pend.pop(uid, None)
		needle = t.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
		rows = await fetch('where email ilike $1', f'%{needle}%')
		return await show(m, rows, f'Search: {esc(t[:40])}', age=True)
	if action == 'add':
		entries, bad = ([], [])
		for raw in t.splitlines():
			raw = raw.strip()
			if not raw:
				continue
			parts = raw.split(maxsplit=1)
			if len(parts) != 2 or not ERE.match(parts[0]):
				bad.append(parts[0][:40])
				continue
			entries.append((parts[0].lower(), parts[1]))
		if not entries:
			return await send(m, 'Send: email password (one per line)', lambda: xkb('email password'))
		added, dupes = ([], [])
		async with db.acquire() as c:
			for email, pw in entries:
				if await c.fetchval('select 1 from accounts where lower(email)=$1 and owner_id=$2', email, uid):
					dupes.append(email)
					continue
				enc = fernet.encrypt(pw.encode()).decode()
				row = await c.fetchrow('insert into accounts(email, password, sold, owner_id) values($1, $2, false, $3) returning *', email, enc, uid)
				added.append(row['id'])
		pend.pop(uid, None)
		try:
			await m.delete()
		except Exception:
			pass
		added = [await one(x) for x in added]
		def body():
			s = f'{em('ADDED', '➕')} Added <b>{len(added)}</b>'
			if added:
				s += '\n' + '\n'.join((line(r) for r in added))
			if dupes:
				s += '\n\n<i>Skipped duplicates:</i> ' + ', '.join((esc(d) for d in dupes))
			if bad:
				s += '\n<i>Skipped invalid:</i> ' + ', '.join((esc(b) for b in bad))
			return s
		return await rwd(m, body)
	if action in EDITF:
		i = state['id']
		async with db.acquire() as c:
			if action == 'edit_email':
				new = t.lower()
				if not ERE.match(new):
					return await send(m, "That doesn't look like an email. Try again.", lambda: xkb('new email'))
				if await c.fetchval('select 1 from accounts where lower(email)=$1 and id<>$2 and owner_id=$3', new, i, uid):
					return await send(m, 'Another account already uses that email.', lambda: xkb('new email'))
				row = await c.fetchrow('update accounts set email=$1 where id=$2 and owner_id=$3 returning *', new, i, uid)
			elif action == 'edit_pw':
				enc = fernet.encrypt(t.encode()).decode()
				row = await c.fetchrow('update accounts set password=$1 where id=$2 and owner_id=$3 returning *', enc, i, uid)
				try:
					await m.delete()
				except Exception:
					pass
			else:
				note = None if t in ('-', '') else t[:200]
				row = await c.fetchrow('update accounts set note=$1 where id=$2 and owner_id=$3 returning *', note, i, uid)
		pend.pop(uid, None)
		if not row:
			return await send(m, 'Not found.', menu)
		row = await one(i)
		return await rwd(m, lambda: f'{em('SAVED', '💾')} Saved\n\n{card(row)}')
	found = re.match('^#(\\d+)', t)
	if action in PICKA and found:
		rows = await fetch('where num=$1', int(found.group(1)))
		if not rows or not t.endswith(rows[0]['email']):
			pend.pop(uid, None)
			return await send(m, 'The list has changed. Please open it again.', menu)
		row = rows[0]
		i = row['id']
		if action == 'check':
			rows2 = await fetch(state['where'])
			page = state['page']
			png = status_card(row)
			cap = f"{'Unavailable' if row['sold'] else 'Available'} · {esc(row['email'])}"
			await m.answer_photo(BufferedInputFile(png, filename='status.png'), caption=cap, reply_markup=pick(rows2, page, 'Done'))
			return
		if action == 'delete':
			pend[uid] = {'action': 'confirm_delete', 'id': i, 'num': row['num']}
			return await send(m, lambda: f'{em('DELETE', '🗑')} <b>Delete this account?</b>\n\n{card(row)}', ckb)
		if action == 'edit':
			pend[uid] = {'action': 'edit_menu', 'id': i}
			return await send(m, lambda: f'{em('EDIT', '✏️')} <b>Edit account</b>\n\n{card(row)}', ekb)
		if action in ('marksold', 'markavail'):
			async with db.acquire() as c:
				row = await c.fetchrow('update accounts set sold=$1::boolean, sold_at=case when $1::boolean then now() else null end where id=$2 and owner_id=$3 returning *', action == 'marksold', i, uid)
			if not row:
				pend.pop(uid, None)
				return await send(m, 'Not found.', menu)
			row = await one(i)
			rows = await fetch(state['where'])
			if not rows:
				pend.pop(uid, None)
				return await rwd(m, lambda: f'{em('UPDATED', '🔄')} Updated\n\n{card(row)}\n\n<i>Nothing left to mark.</i>')
			total, avail, sold = await cnt()
			pages = max(1, -(-len(rows) // PS))
			state['page'] = min(state['page'], pages - 1)
			page = state['page']
			return await send(m, lambda: f'{em('UPDATED', '🔄')} Updated\n\n{card(row)}\n\n{dash(total, avail, sold)}\n\n<i>Pick another, or tap Done.</i>', lambda: pick(rows, page, 'Done'))
		pend.pop(uid, None)
		try:
			pw = fernet.decrypt(row['password'].encode()).decode()
		except Exception:
			return await send(m, 'Could not decrypt this entry.', menu)
		msg = await send(m, lambda: f'{em('PASSWORD', '🔑')} <code>{esc(row['email'])}</code>\n<tg-spoiler>{esc(pw)}</tg-spoiler>\n<i>This message deletes itself in {PWL}s.</i>', menu)
		if msg:
			sdel(msg, PWL)
		return
	await send(m, 'Pick a tool.', menu)
async def health(request):
	return web.Response(text='ok')
async def main():
	global db
	db = await asyncpg.create_pool(DB_URL, min_size=1, max_size=5, statement_cache_size=0)
	async with db.acquire() as c:
		await c.execute('create table if not exists accounts(\n            id serial primary key, email text not null,\n            password text not null, sold boolean default false)')
		await c.execute('alter table accounts add column if not exists created_at timestamptz default now()')
		await c.execute('alter table accounts add column if not exists sold_at timestamptz')
		await c.execute('alter table accounts add column if not exists note text')
		await c.execute('alter table accounts add column if not exists owner_id bigint')
		await c.execute('update accounts set owner_id=$1 where owner_id is null', LEGACY_OWNER)
		await c.execute('create index if not exists accounts_owner_idx on accounts(owner_id)')
	app = web.Application()
	app.router.add_get('/', health)
	runner = web.AppRunner(app)
	await runner.setup()
	await web.TCPSite(runner, '0.0.0.0', int(os.environ.get('PORT', 8080))).start()
	log.info('Bot started with %d icon IDs and %d owners', len(IC), len(ADM))
	await dp.start_polling(bot)
if __name__ == "__main__":
	asyncio.run(main())
# end of bot.py
