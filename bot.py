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
PICKA = {'marksold', 'markavail', 'password', 'delete', 'edit'}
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
def rk(g, j):
	return ReplyKeyboardMarkup(keyboard=g, resize_keyboard=True, is_persistent=True, input_field_placeholder=j)
def clr(u):
	pend.pop(u, None)
def isadm(m: Message) -> bool:
	return m.from_user is not None and m.from_user.id in ADM and (m.chat.type == 'private')
def eid(g):
	return IC.get(g) if UI else None
def em(j, g):
	i = eid(j)
	if i:
		return f'<tg-emoji emoji-id="{i}">{g}</tg-emoji>'
	return g
def btn(text, g, j):
	l = {'style': g}
	i = eid(j)
	if i:
		l['icon_custom_emoji_id'] = i
	return KeyboardButton(text=text, **l)
def menu():
	s = ST.get(CUR.get(), {'total': 0, 'avail': 0, 'sold': 0})
	return rk([[btn(f'Available · {s['avail']}', 'primary', 'AVAILABLE'), btn(f'Sold · {s['sold']}', 'danger', 'SOLD'), btn(f'All · {s['total']}', 'success', 'ALL')], [btn('Add', 'primary', 'ADD'), btn('Mark Sold', 'danger', 'MARKSOLD'), btn('Mark Available', 'success', 'MARKAVAIL')], [btn('Password', 'primary', 'PASSWORD'), btn('Edit', 'primary', 'EDIT'), btn('Delete', 'danger', 'DELETE')], [btn('Search', 'primary', 'SEARCH'), btn('Stats', 'success', 'STATS'), btn('Export', 'success', 'EXPORT')]], 'Pick a tool...')
def xkb(g='Type here...'):
	return rk([[btn('Cancel', 'success', 'CANCEL')]], g)
def ckb():
	return rk([[btn('Confirm Delete', 'danger', 'CONFIRM'), btn('Keep', 'success', 'KEEP')]], 'Sure?')
def ekb():
	return rk([[btn('Edit Email', 'primary', 'EMAIL'), btn('Edit Password', 'primary', 'PASSWORD')], [btn('Edit Note', 'primary', 'NOTE'), btn('Cancel', 'success', 'CANCEL')]], 'What to change?')
def rbtn(r):
	text = f'#{r['num']} {r['email']}'
	i = eid('CROSS' if r['sold'] else 'TICK')
	if i:
		return KeyboardButton(text=text, icon_custom_emoji_id=i)
	g = '❌' if r['sold'] else '✅'
	return KeyboardButton(text=f'#{r['num']} {g} {r['email']}')
def pick(o, g, p='Cancel'):
	l = max(1, -(-len(o) // PS))
	g = min(max(g, 0), l - 1)
	q = o[g * PS:(g + 1) * PS]
	keyboard = [[rbtn(r)] for r in q]
	j = []
	if g > 0:
		j.append(btn('Prev', 'primary', 'PREV'))
	if g < l - 1:
		j.append(btn('Next', 'primary', 'NEXT'))
	if j:
		keyboard.append(j)
	keyboard.append([btn(p, 'success', 'DONE' if p == 'Done' else 'CANCEL')])
	return rk(keyboard, 'Choose an account...')
def ago(l):
	if not l:
		return ''
	g = int((datetime.now(timezone.utc) - l).total_seconds())
	for j, n in (('d', 86400), ('h', 3600), ('m', 60)):
		if g >= n:
			return f'{g // n}{j} ago'
	return 'just now'
def greet(j):
	h = datetime.now(TZ).hour
	g = 'morning' if h < 12 else 'afternoon' if h < 17 else 'evening'
	return f'Good {g}, {esc(j or 'Sir')}'
def line(r, age=False):
	g = em('CROSS', '❌') if r['sold'] else em('TICK', '✅')
	s = f'{g} <b>#{r['num']}</b> <code>{esc(r['email'])}</code>'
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
	return f'<blockquote>{s}</blockquote>'
def bar(l, j, g=10):
	f = round(g * l / j) if j else 0
	if eid('BARON') and eid('BAROFF'):
		return em('BARON', '🟩') * f + em('BAROFF', '⬜') * (g - f)
	return '▰' * f + '▱' * (g - f)
def dash(j, g, o):
	s = f'{em('STATS', '📊')} <b>{j}</b> total  ·  {em('TICK', '✅')} <b>{g}</b> available  ·  {em('CROSS', '❌')} <b>{o}</b> sold'
	if j:
		p = round(100 * g / j)
		s += f'\n{em('STOCK', '📦')} {bar(g, j)} <b>{p}%</b> in stock'
	if j and g <= LOWS:
		l = '<b>Out of stock</b>' if g == 0 else f'<b>Low stock:</b> {g} left'
		s += f'\n{em('WARN', '⚠️')} {l}'
	return f'<blockquote>{s}</blockquote>'
def chk(o, limit=3500):
	l, g, j = ([], [], 0)
	for p in o:
		if j + len(p) + 1 > limit and g:
			l.append('\n'.join(g))
			g, j = ([], 0)
		g.append(p)
		j += len(p) + 1
	if g:
		l.append('\n'.join(g))
	return l
def scell(v):
	v = '' if v is None else str(v)
	return "'" + v if v[:1] in ('=', '+', '-', '@') else v
def sdel(l, g):
	async def j():
		await asyncio.sleep(g)
		try:
			await l.delete()
		except Exception:
			pass
	t = asyncio.create_task(j())
	tasks.add(t)
	t.add_done_callback(tasks.discard)
async def send(m, text, l=None, j=None):
	global UI
	for g in (1, 2):
		try:
			t = text() if callable(text) else text
			k = l() if l else None
			if j:
				return await m.answer_document(j, caption=t, reply_markup=k)
			return await m.answer(t, reply_markup=k)
		except TelegramBadRequest as e:
			if g == 2 or not UI:
				raise
			log.warning('Custom emoji rejected, switching to plain emoji: %s', e)
			UI = False
async def fetch(j='', *g, order='id', limit=None):
	l = CUR.get()
	p = f'select *, row_number() over (order by id) as num from accounts where owner_id=${len(g) + 1}'
	g = (*g, l)
	o = f'select * from ({p}) a {j} order by {order}'
	if limit:
		o += f' limit {int(limit)}'
	async with db.acquire() as c:
		return await c.fetch(o, *g)
async def one(g):
	j = await fetch('where id=$1', g)
	return j[0] if j else None
async def cnt():
	async with db.acquire() as c:
		r = await c.fetchrow('select count(*) as total, count(*) filter (where sold) as sold from accounts where owner_id=$1', CUR.get())
	g, j = (r['total'], r['sold'])
	ST[CUR.get()] = {'total': g, 'avail': g - j, 'sold': j}
	return (g, g - j, j)
async def rwd(m, g):
	t, a, s = await cnt()
	await send(m, lambda: f'{g()}\n\n{dash(t, a, s)}', menu)
async def show(m, g, o, age=False):
	t, a, s = await cnt()
	if not g:
		return await send(m, lambda: f'{em('EMPTY', '📭')} Nothing here.\n\n{dash(t, a, s)}', menu)
	j = chk([line(r, age) for r in g])
	y = len(j) - 1
	for i, l in enumerate(j):
		def z(l=l, i=i):
			q = f'<b>{o}</b> · {len(g)}\n\n' if i == 0 else ''
			p = f'\n\n{dash(t, a, s)}' if i == y else ''
			if len(g) > 10:
				l = f'<blockquote expandable>{l}</blockquote>'
			return q + l + p
		await send(m, z, menu)
async def spick(m, l, j):
	g = max(1, -(-len(j) // PS))
	l['page'] = min(max(l['page'], 0), g - 1)
	o = l['page']
	p = 'Done' if l['action'] in ('marksold', 'markavail') else 'Cancel'
	await send(m, lambda: f'{l['prompt']()}\n<i>Page {o + 1} of {g}</i>', lambda: pick(j, o, p))
async def choose(m, q, j, g, o):
	l = await fetch(g)
	if not l:
		return await send(m, lambda: f'{em('EMPTY', '📭')} Nothing to choose.', menu)
	p = {'action': j, 'where': g, 'page': 0, 'prompt': o}
	pend[q] = p
	await spick(m, p, l)
EDIT_PROMPTS = {'Edit Email': ('edit_email', 'new email', lambda: f'{em('EMAIL', '✉️')} Send the new email.'), 'Edit Password': ('edit_pw', 'new password', lambda: f'{em('PASSWORD', '🔑')} Send the new password.'), 'Edit Note': ('edit_note', 'note', lambda: f'{em('NOTE', '📝')} Send a note (a buyer name, say), or - to clear it.')}
@dp.message(Command('start'))
async def start(m: Message):
	if not isadm(m):
		return
	CUR.set(m.from_user.id)
	clr(m.from_user.id)
	g = m.from_user.first_name
	await rwd(m, lambda: f'{em('READY', '⚡')} <b>{greet(g)}.</b>\nInventory ready.')
@dp.message(F.text)
async def router(m: Message):
	if m.chat.type != 'private':
		if m.from_user is not None and m.from_user.id in ADM:
			await m.answer(f'{em('LOCK', '🔒')} Please use me in a private chat.')
		return
	if not isadm(m):
		return
	g = m.from_user.id
	CUR.set(g)
	t = m.text.strip()
	p = re.sub('\\s*·\\s*\\d+$', '', t)
	l = pend.get(g) or {}
	j = l.get('action')
	if p == 'Cancel' or (p == 'Keep' and j == 'confirm_delete'):
		clr(g)
		return await send(m, lambda: f'{em('CANCELLED', '🚫')} Cancelled.', menu)
	if p == 'Done' and j in ('marksold', 'markavail'):
		clr(g)
		return await rwd(m, lambda: f'{em('DONE', '🎉')} Done.')
	if p == 'Available':
		clr(g)
		return await show(m, await fetch('where sold=false'), 'Available')
	if p == 'Sold':
		clr(g)
		return await show(m, await fetch('where sold=true'), 'Sold', age=True)
	if p == 'All':
		clr(g)
		return await show(m, await fetch(), 'All accounts', age=True)
	if p == 'Stats':
		clr(g)
		C, E, I = await cnt()
		H = await fetch('where sold=true and sold_at is not null', order='sold_at desc', limit=3)
		def V():
			s = dash(C, E, I)
			if H:
				s += '\n\n<b>Recently sold</b>\n' + '\n'.join((line(r, age=True) for r in H))
			return s
		return await send(m, V, menu)
	if p == 'Search':
		pend[g] = {'action': 'search'}
		return await send(m, lambda: f'{em('SEARCH', '🔎')} Type part of an email.', lambda: xkb('part of an email'))
	if p == 'Export':
		clr(g)
		q = await fetch()
		if not q:
			return await send(m, lambda: f'{em('EMPTY', '📭')} Nothing to export.', menu)
		R = io.StringIO()
		w = csv.writer(R)
		w.writerow(['no', 'email', 'status', 'added_utc', 'sold_utc', 'note'])
		for r in q:
			w.writerow([r['num'], scell(r['email']), 'sold' if r['sold'] else 'available', r['created_at'].strftime('%Y-%m-%d %H:%M') if r['created_at'] else '', r['sold_at'].strftime('%Y-%m-%d %H:%M') if r['sold_at'] else '', scell(r['note'])])
		X = R.getvalue().encode('utf-8-sig')
		return await send(m, lambda: f'{em('EXPORT', '📤')} {len(q)} accounts · passwords are never exported', menu, BufferedInputFile(X, filename='inventory.csv'))
	if p == 'Add':
		pend[g] = {'action': 'add'}
		return await send(m, lambda: f'{em('ADD', '➕')} Send: email password\n<i>Send several lines to add many at once.</i>', lambda: xkb('email password'))
	if p == 'Mark Sold':
		return await choose(m, g, 'marksold', 'where sold=false', lambda: f'{em('MARKSOLD', '❌')} Which one is sold?')
	if p == 'Mark Available':
		return await choose(m, g, 'markavail', 'where sold=true', lambda: f'{em('MARKAVAIL', '✅')} Which one is available again?')
	if p == 'Password':
		return await choose(m, g, 'password', '', lambda: f'{em('PASSWORD', '🔑')} Show which password?')
	if p == 'Edit':
		return await choose(m, g, 'edit', '', lambda: f'{em('EDIT', '✏️')} Edit which one?')
	if p == 'Delete':
		return await choose(m, g, 'delete', '', lambda: f'{em('DELETE', '🗑')} Delete which one?')
	if t in ('Prev', 'Next') and j in PICKA:
		l['page'] += 1 if t.startswith('Next') else -1
		return await spick(m, l, await fetch(l['where']))
	if p == 'Confirm Delete' and j == 'confirm_delete':
		i = l['id']
		Y = l['num']
		clr(g)
		async with db.acquire() as c:
			await c.execute('delete from accounts where id=$1 and owner_id=$2', i, g)
		return await rwd(m, lambda: f'{em('DELETED', '🗑')} Deleted #{Y}')
	if p in EDIT_PROMPTS and j == 'edit_menu':
		Z, B, M = EDIT_PROMPTS[p]
		pend[g] = {'action': Z, 'id': l['id']}
		return await send(m, M, lambda: xkb(B))
	if j == 'search':
		clr(g)
		O = t.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
		q = await fetch('where email ilike $1', f'%{O}%')
		return await show(m, q, f'Search: {esc(t[:40])}', age=True)
	if j == 'add':
		A, P = ([], [])
		for J in t.splitlines():
			J = J.strip()
			if not J:
				continue
			z = J.split(maxsplit=1)
			if len(z) != 2 or not ERE.match(z[0]):
				P.append(z[0][:40])
				continue
			A.append((z[0].lower(), z[1]))
		if not A:
			return await send(m, 'Send: email password (one per line)', lambda: xkb('email password'))
		y, G = ([], [])
		async with db.acquire() as c:
			for D, W in A:
				if await c.fetchval('select 1 from accounts where lower(email)=$1 and owner_id=$2', D, g):
					G.append(D)
					continue
				L = fernet.encrypt(W.encode()).decode()
				o = await c.fetchrow('insert into accounts(email, password, sold, owner_id) values($1, $2, false, $3) returning *', D, L, g)
				y.append(o['id'])
		clr(g)
		try:
			await m.delete()
		except Exception:
			pass
		y = [await one(x) for x in y]
		def V():
			s = f'{em('ADDED', '➕')} Added <b>{len(y)}</b>'
			if y:
				s += '\n' + '\n'.join((line(r) for r in y))
			if G:
				s += '\n\n<i>Skipped duplicates:</i> ' + ', '.join((esc(d) for d in G))
			if P:
				s += '\n<i>Skipped invalid:</i> ' + ', '.join((esc(b) for b in P))
			return s
		return await rwd(m, V)
	if j in EDITF:
		i = l['id']
		async with db.acquire() as c:
			if j == 'edit_email':
				N = t.lower()
				if not ERE.match(N):
					return await send(m, "That doesn't look like an email. Try again.", lambda: xkb('new email'))
				if await c.fetchval('select 1 from accounts where lower(email)=$1 and id<>$2 and owner_id=$3', N, i, g):
					return await send(m, 'Another account already uses that email.', lambda: xkb('new email'))
				o = await c.fetchrow('update accounts set email=$1 where id=$2 and owner_id=$3 returning *', N, i, g)
			elif j == 'edit_pw':
				L = fernet.encrypt(t.encode()).decode()
				o = await c.fetchrow('update accounts set password=$1 where id=$2 and owner_id=$3 returning *', L, i, g)
				try:
					await m.delete()
				except Exception:
					pass
			else:
				T = None if t in ('-', '') else t[:200]
				o = await c.fetchrow('update accounts set note=$1 where id=$2 and owner_id=$3 returning *', T, i, g)
		clr(g)
		if not o:
			return await send(m, 'Not found.', menu)
		o = await one(i)
		return await rwd(m, lambda: f'{em('SAVED', '💾')} Saved\n\n{card(o)}')
	K = re.match('^#(\\d+)', t)
	if j in PICKA and K:
		q = await fetch('where num=$1', int(K.group(1)))
		if not q or not t.endswith(q[0]['email']):
			clr(g)
			return await send(m, 'The list has changed. Please open it again.', menu)
		o = q[0]
		i = o['id']
		if j == 'delete':
			pend[g] = {'action': 'confirm_delete', 'id': i, 'num': o['num']}
			return await send(m, lambda: f'{em('DELETE', '🗑')} <b>Delete this account?</b>\n\n{card(o)}', ckb)
		if j == 'edit':
			pend[g] = {'action': 'edit_menu', 'id': i}
			return await send(m, lambda: f'{em('EDIT', '✏️')} <b>Edit account</b>\n\n{card(o)}', ekb)
		if j in ('marksold', 'markavail'):
			async with db.acquire() as c:
				o = await c.fetchrow('update accounts set sold=$1::boolean, sold_at=case when $1::boolean then now() else null end where id=$2 and owner_id=$3 returning *', j == 'marksold', i, g)
			if not o:
				clr(g)
				return await send(m, 'Not found.', menu)
			o = await one(i)
			q = await fetch(l['where'])
			if not q:
				clr(g)
				return await rwd(m, lambda: f'{em('UPDATED', '🔄')} Updated\n\n{card(o)}\n\n<i>Nothing left to mark.</i>')
			C, E, I = await cnt()
			Q = max(1, -(-len(q) // PS))
			l['page'] = min(l['page'], Q - 1)
			U = l['page']
			return await send(m, lambda: f'{em('UPDATED', '🔄')} Updated\n\n{card(o)}\n\n{dash(C, E, I)}\n\n<i>Pick another, or tap Done.</i>', lambda: pick(q, U, 'Done'))
		clr(g)
		try:
			W = fernet.decrypt(o['password'].encode()).decode()
		except Exception:
			return await send(m, 'Could not decrypt this entry.', menu)
		S = await send(m, lambda: f'{em('PASSWORD', '🔑')} <code>{esc(o['email'])}</code>\n<tg-spoiler>{esc(W)}</tg-spoiler>\n<i>This message deletes itself in {PWL}s.</i>', menu)
		if S:
			sdel(S, PWL)
		return
	await send(m, 'Pick a tool.', menu)
async def health(g):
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
	j = web.Application()
	j.router.add_get('/', health)
	g = web.AppRunner(j)
	await g.setup()
	await web.TCPSite(g, '0.0.0.0', int(os.environ.get('PORT', 8080))).start()
	log.info('Bot started with %d icon IDs and %d owners', len(IC), len(ADM))
	await dp.start_polling(bot)
if __name__ == '__main__':
	asyncio.run(main())
# end of bot.py
