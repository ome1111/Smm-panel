import hmac
"""
features.py — additive feature pack for the SMM panel bot.
Everything here degrades gracefully when its env config is absent.
Existing behaviour is not replaced; new bot commands + admin routes only.
"""
import os, re, json, time, secrets, logging, threading, traceback
from urllib.parse import urlparse
from datetime import datetime, timedelta

import requests
from telebot import types
from pymongo.errors import DuplicateKeyError

from loader import bot, db, users_col, orders_col, config_col, redis_client
from config import ADMIN_ID
import utils
import api

# ---------------------------------------------------------------- env config
def _f(name, default):
    try: return float(os.environ.get(name, default))
    except Exception: return float(default)
def _i(name, default):
    try: return int(os.environ.get(name, default))
    except Exception: return int(default)

VIP_PRICE_USD   = _f('VIP_PRICE_USD', 5)        # 0 disables VIP purchase
VIP_DAYS        = _i('VIP_DAYS', 30)
VIP_DISCOUNT    = _f('VIP_DISCOUNT_PCT', 10)
ADMIN_2FA       = os.environ.get('ADMIN_2FA', '0') == '1'   # off by default
PROVIDER2_URL   = os.environ.get('PROVIDER2_URL', '')
PROVIDER2_KEY   = os.environ.get('PROVIDER2_KEY', '')
LOW_BALANCE_USD = _f('LOW_BALANCE_ALERT_USD', 5)
BACKUP_DIR      = os.environ.get('BACKUP_DIR', 'backups')
ANNOUNCE_CHANNEL_ID = os.environ.get('ANNOUNCE_CHANNEL_ID', '')  # empty = auto-post off
INACTIVE_DAYS   = _i('INACTIVE_DAYS', 7)
INACTIVE_MAX_PER_RUN = _i('INACTIVE_MAX_PER_RUN', 100)
INACTIVE_OFFER_TEXT = os.environ.get('INACTIVE_OFFER_TEXT', '')
PROVIDER_ROUTING = os.environ.get('PROVIDER_ROUTING', '1') == '1'  # cheapest-provider routing
# Payment verification hooks: POST {trx, amount, method} with Bearer token.
# If unset -> verify_payment() returns None and the existing manual/SMS flow stays.
PAY_VERIFY = {
    'bkash': (os.environ.get('BKASH_VERIFY_URL', ''), os.environ.get('BKASH_VERIFY_TOKEN', '')),
    'nagad': (os.environ.get('NAGAD_VERIFY_URL', ''), os.environ.get('NAGAD_VERIFY_TOKEN', '')),
    'usdt':  (os.environ.get('USDT_VERIFY_URL', ''),  os.environ.get('USDT_VERIFY_TOKEN', '')),
}
# Referral tiers: "min_refs:pct,min_refs:pct" e.g. "0:5,10:7,50:10"
REF_TIERS = []
for part in os.environ.get('REF_TIERS', '0:5,10:7,50:10').split(','):
    try:
        a, b = part.split(':'); REF_TIERS.append((int(a), float(b)))
    except Exception: pass
REF_TIERS.sort()

coupons_col     = db['coupons']
used_trx_col    = db['used_trx']
admin_logins_col = db['admin_logins']
try:
    coupons_col.create_index('code', unique=True)
    used_trx_col.create_index('trx', unique=True)
except Exception as e:
    logging.warning(f'features indexes skipped: {e}')

# ---------------------------------------------------------------- i18n (new msgs)
TEXTS = {
    'en': {'coupon_ok': '🎟️ Coupon applied: {pct}% discount until {until}.',
           'coupon_bad': '❌ Invalid, expired or fully-used coupon.',
           'vip_ok': '👑 VIP active until {until} ({pct}% extra discount).',
           'lang_set': '🌐 Language set to English.'},
    'bn': {'coupon_ok': '🎟️ কুপন চালু হয়েছে: {pct}% ছাড়, মেয়াদ {until} পর্যন্ত।',
           'coupon_bad': '❌ কুপনটি ভুল, মেয়াদ শেষ বা ব্যবহার শেষ।',
           'vip_ok': '👑 VIP চালু হয়েছে, মেয়াদ {until} ({pct}% অতিরিক্ত ছাড়)।',
           'lang_set': '🌐 ভাষা বাংলা করা হয়েছে।'},
}
def t(uid, key, **kw):
    lang = 'en'
    try:
        u = users_col.find_one({'_id': uid}, {'lang': 1}) or {}
        lang = u.get('lang', 'en')
    except Exception: pass
    return TEXTS.get(lang, TEXTS['en']).get(key, key).format(**kw)

# ---------------------------------------------------------------- rate limit
def rate_limited(uid, action, limit=10, window=60):
    if str(uid) == str(ADMIN_ID): return False
    try:
        k = f'rl_{action}_{uid}'
        n = redis_client.incr(k)
        if n == 1: redis_client.expire(k, window)
        return n > limit
    except Exception:
        return False

# ---------------------------------------------------------------- payments
def claim_trx(trx, uid, method='', fail_closed=False):
    """Atomically claim a TrxID. False = duplicate (already used).

    Money-crediting callers pass fail_closed=True: a DB error then blocks
    the credit instead of letting a possible duplicate through. The legacy
    default stays fail-open only for non-crediting callers."""
    trx = str(trx).strip().upper()
    if not trx: return False
    try:
        used_trx_col.insert_one({'trx': trx, 'uid': uid, 'method': method,
                                 'date': datetime.now()})
        return True
    except DuplicateKeyError:
        return False
    except Exception as e:
        logging.error(f'claim_trx error: {e}')
        return not fail_closed

def verify_payment(method, trx, amount):
    """True/False if a gateway verify hook is configured, else None (manual flow)."""
    url, token = PAY_VERIFY.get(str(method).lower(), ('', ''))
    if not url:
        return None
    try:
        r = requests.post(url, json={'trx': trx, 'amount': amount, 'method': method},
                          headers={'Authorization': f'Bearer {token}'}, timeout=15)
        data = r.json()
        return bool(data.get('verified') or data.get('status') == 'success')
    except Exception as e:
        logging.error(f'verify_payment {method} error: {e}')
        return None

# ---------------------------------------------------------------- coupons
def create_coupon(code, pct, days=30, limit=100):
    coupons_col.update_one(
        {'code': code.upper()},
        {'$set': {'pct': float(pct), 'limit': int(limit),
                  'expires': datetime.now() + timedelta(days=int(days))},
         '$setOnInsert': {'used_by': [], 'created': datetime.now()}},
        upsert=True)

def redeem_coupon(uid, code):
    now = datetime.now()
    c = coupons_col.find_one_and_update(
        {'code': code.upper(), 'expires': {'$gt': now},
         'used_by': {'$nin': [uid]},
         '$expr': {'$lt': [{'$size': '$used_by'}, '$limit']}},
        {'$push': {'used_by': uid}})
    if not c:
        return None
    until = min(c['expires'], now + timedelta(days=30))
    users_col.update_one({'_id': uid},
                         {'$set': {'coupon_discount': float(c['pct']),
                                   'coupon_until': until}})
    utils.clear_cached_user(uid)
    return c['pct'], until

# ---------------------------------------------------------------- VIP
def buy_vip(uid):
    if VIP_PRICE_USD <= 0:
        return None, 'VIP purchase is disabled.'
    u = users_col.find_one({'_id': uid}) or {}
    now = datetime.now()
    base = u.get('vip_until') if isinstance(u.get('vip_until'), datetime) and u['vip_until'] > now else now
    until = base + timedelta(days=VIP_DAYS)
    r = users_col.update_one(
        {'_id': uid, 'balance': {'$gte': VIP_PRICE_USD}},
        {'$inc': {'balance': -VIP_PRICE_USD},
         '$set': {'vip_until': until, 'vip_discount': VIP_DISCOUNT}})
    if r.modified_count == 0:
        return None, f'Insufficient balance. VIP costs ${VIP_PRICE_USD:.2f}.'
    utils.clear_cached_user(uid)
    return until, None

def effective_discount(user):
    """custom + active coupon + active VIP discount (percent)."""
    if not user: return 0.0
    now = datetime.now(); total = float(user.get('custom_discount', 0) or 0)
    if isinstance(user.get('coupon_until'), datetime) and user['coupon_until'] > now:
        total += float(user.get('coupon_discount', 0) or 0)
    if isinstance(user.get('vip_until'), datetime) and user['vip_until'] > now:
        total += float(user.get('vip_discount', 0) or 0)
    return total

# ---------------------------------------------------------------- referral tiers
def ref_commission_pct(referrer_id, fallback=5.0):
    try:
        n = users_col.count_documents({'ref_by': referrer_id, 'ref_paid': True})
        pct = fallback
        for min_refs, p in REF_TIERS:
            if n >= min_refs: pct = p
        return pct
    except Exception:
        return fallback

# ---------------------------------------------------------------- multi-provider
def provider2_services():
    if not (PROVIDER2_URL and PROVIDER2_KEY):
        return []
    return api.get_external_services(PROVIDER2_URL, PROVIDER2_KEY) or []

def cheapest_rate(service_name):
    """Compare cached main/external services (+ env provider2) by name; return cheapest."""
    name = str(service_name).lower()
    cands = [s for s in utils.get_cached_services()
             if name in str(s.get('name', '')).lower()]
    for s in provider2_services():
        if name in str(s.get('name', '')).lower():
            s = dict(s); s['provider'] = 'provider2'; cands.append(s)
    if not cands: return None
    return min(cands, key=lambda s: float(s.get('rate', 1e9) or 1e9))

# ---------------------------------------------------------------- mass order
def parse_mass_order(text):
    """Lines: service_id|link|quantity  -> (rows, errors)"""
    rows, errors = [], []
    for i, line in enumerate(str(text).strip().splitlines(), 1):
        if not line.strip(): continue
        parts = [p.strip() for p in line.split('|')]
        if len(parts) != 3 or not parts[2].isdigit():
            errors.append(f'Line {i}: use service_id|link|quantity'); continue
        rows.append({'sid': parts[0], 'link': parts[1], 'qty': int(parts[2])})
    return rows, errors

_mass_drafts = {}

# ---------------------------------------------------------------- admin helpers
def log_admin_login(ip, ok):
    try:
        admin_logins_col.insert_one({'ip': ip, 'ok': bool(ok), 'date': datetime.now()})
    except Exception: pass

def send_admin_otp():
    code = f'{secrets.randbelow(900000) + 100000:06d}'
    try:
        redis_client.setex('admin_otp', 300, code)
        bot.send_message(ADMIN_ID, f'🔐 Admin panel login code: `{code}` (5 min)',
                         parse_mode='Markdown')
        return True
    except Exception as e:
        logging.error(f'admin otp error: {e}')
        return False

def check_admin_otp(code):
    try:
        attempts = redis_client.incr('admin_otp_attempts')
        if attempts == 1:
            redis_client.expire('admin_otp_attempts', 300)
        if attempts > 5:
            redis_client.delete('admin_otp')
            return False
        saved = redis_client.get('admin_otp')
        if saved and hmac.compare_digest(str(code).strip(), str(saved)):
            redis_client.delete('admin_otp')
            redis_client.delete('admin_otp_attempts')
            return True
    except Exception: pass
    return False

def alert_admin(text):
    try: bot.send_message(ADMIN_ID, text, parse_mode='Markdown')
    except Exception: pass

# ---------------------------------------------------------------- stats / reports
def today_stats():
    start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    orders = list(orders_col.find({'date': {'$gte': start}}))
    sales = sum(float(o.get('cost', 0) or 0) for o in orders
                if o.get('status') not in ('canceled', 'refunded', 'fail'))
    margin = float(utils.get_settings().get('profit_margin', 20) or 20)
    return {'date': start.strftime('%Y-%m-%d'), 'orders': len(orders),
            'sales_usd': round(sales, 2),
            'est_profit_usd': round(sales * margin / (100 + margin), 2),
            'users_total': users_col.count_documents({})}

def backup_mongo(keep=7):
    os.makedirs(BACKUP_DIR, exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    path = os.path.join(BACKUP_DIR, f'backup_{stamp}.json')
    data = {}
    for name in db.list_collection_names():
        data[name] = [{k: (str(v) if not isinstance(v, (str, int, float, bool, list, dict, type(None))) else v)
                       for k, v in doc.items()} for doc in db[name].find()]
    with open(path, 'w') as fh:
        json.dump(data, fh, default=str)
    files = sorted(f for f in os.listdir(BACKUP_DIR) if f.startswith('backup_'))
    for old in files[:-keep]:
        try: os.remove(os.path.join(BACKUP_DIR, old))
        except Exception: pass
    return path

# ================================================================ batch 2
# 7 cheapest-provider routing | 9 link validator | 10 quantity suggestion
# 17 channel auto-post | 18 inactive reminders | 23 maintenance helpers

# ---------------------------------------------------------------- 9. links
PLATFORM_HOSTS = {
    'instagram': ('instagram.com', 'ig.me', 'instagr.am'),
    'tiktok':    ('tiktok.com', 'vm.tiktok.com', 'vt.tiktok.com'),
    'youtube':   ('youtube.com', 'youtu.be', 'music.youtube.com', 'm.youtube.com'),
    'facebook':  ('facebook.com', 'fb.com', 'fb.watch', 'm.facebook.com', 'fb.me'),
    'telegram':  ('t.me', 'telegram.me', 'telegram.dog', 'telegram.org'),
    'twitter':   ('twitter.com', 'x.com', 'mobile.twitter.com'),
    'threads':   ('threads.net', 'threads.com'),
    'spotify':   ('spotify.com', 'open.spotify.com'),
    'twitch':    ('twitch.tv',),
    'discord':   ('discord.gg', 'discord.com'),
    'snapchat':  ('snapchat.com',),
    'pinterest': ('pinterest.com', 'pin.it'),
    'linkedin':  ('linkedin.com',),
    'reddit':    ('reddit.com', 'redd.it'),
    'whatsapp':  ('whatsapp.com', 'wa.me'),
}
_PLATFORM_KEYWORDS = [
    ('instagram', ('instagram', ' insta', 'ig ')), ('tiktok', ('tiktok', 'tik tok')),
    ('youtube', ('youtube', 'yt ')), ('facebook', ('facebook', 'fb ')),
    ('telegram', ('telegram', 'tg ')), ('twitter', ('twitter', ' x ', 'x.com')),
    ('threads', ('threads',)), ('spotify', ('spotify',)), ('twitch', ('twitch',)),
    ('discord', ('discord',)), ('snapchat', ('snapchat',)),
    ('pinterest', ('pinterest',)), ('linkedin', ('linkedin',)),
    ('reddit', ('reddit',)), ('whatsapp', ('whatsapp',)),
]
PLATFORM_EXAMPLE = {
    'instagram': 'https://instagram.com/username', 'tiktok': 'https://tiktok.com/@username',
    'youtube': 'https://youtube.com/watch?v=...', 'facebook': 'https://facebook.com/page',
    'telegram': 'https://t.me/channel', 'twitter': 'https://x.com/username',
}

def service_platform(service):
    """Platform key from a service dict, or None if undetectable.

    Category wins over name: provider names often mention other platforms
    (e.g. a Telegram service whose name contains "Instagram"), and checking
    keywords in list order misclassified those as Instagram. Within one
    field, the earliest keyword in the text wins.
    """
    if not service:
        return None
    for field in (service.get('category', ''), service.get('name', '')):
        text = f" {field} ".lower()
        best = None
        for plat, keys in _PLATFORM_KEYWORDS:
            for k in keys:
                i = text.find(k)
                if i >= 0 and (best is None or i < best[0]):
                    best = (i, plat)
        if best:
            return best[1]
    return None

def link_platform(link):
    host = urlparse(link if '://' in link else 'https://' + link).netloc.lower()
    host = host.split('@')[-1].split(':')[0]
    if host.startswith('www.'):
        host = host[4:]
    for plat, hosts in PLATFORM_HOSTS.items():
        if host in hosts or any(host.endswith('.' + h) for h in hosts):
            return plat
    return None

def validate_link(link, service=None):
    """(ok, platform, error). Blocks empty/non-URL links and clear platform
    mismatches; allows @username targets and any valid URL when the service
    platform is unknown. Never raises."""
    text = str(link or '').strip()
    if not text:
        return False, None, 'Link is empty. Please paste the target link.'
    if any(c.isspace() for c in text):
        return False, None, 'Link contains spaces. Paste one link only, without extra text.'
    want = service_platform(service)
    if re.fullmatch(r'@?[A-Za-z0-9_.]{3,64}', text) and not text.startswith('http'):
        # bare username target (common for follower/member services)
        if want in (None, 'instagram', 'telegram', 'tiktok', 'twitter', 'youtube', 'facebook'):
            return True, want, ''
        return False, None, (f'This service needs a full {want} link, '
                             f'e.g. {PLATFORM_EXAMPLE.get(want, "https://...")}')
    candidate = text if '://' in text else 'https://' + text
    parsed = urlparse(candidate)
    host = parsed.netloc.lower().split('@')[-1].split(':')[0]
    if parsed.scheme not in ('http', 'https') or '.' not in host or \
            not re.fullmatch(r'[a-z0-9.-]+\.[a-z]{2,}', host):
        return False, None, ('That does not look like a valid link. '
                             'Example: https://instagram.com/username')
    got = link_platform(text)
    if want and got and got != want:
        return False, got, (f'This looks like a {got} link, but the selected service '
                            f'is for {want}. Please send a {want} link, '
                            f'e.g. {PLATFORM_EXAMPLE.get(want, "https://...")}')
    if want and not got:
        return False, None, (f'This link is not a recognised {want} link. '
                             f'Please send e.g. {PLATFORM_EXAMPLE.get(want, "https://...")}')
    return True, got or want, ''

# ---------------------------------------------------------------- 10. quantity
def quantity_suggestions(min_q, max_q, qty=None):
    """Round-pack suggestions inside [min,max]; nearest valid qty if qty given."""
    try:
        min_q, max_q = int(min_q), int(max_q)
    except Exception:
        return []
    if max_q < min_q:
        min_q, max_q = max_q, min_q
    packs = [100, 250, 500, 1000, 2000, 2500, 5000, 10000, 25000, 50000, 100000]
    out = [q for q in packs if min_q <= q <= max_q]
    if min_q not in out:
        out.insert(0, min_q)
    if qty is not None:
        try:
            qty = int(qty)
            nearest = min_q if qty < min_q else max_q
            if nearest not in out:
                out.insert(0, nearest)
        except Exception:
            pass
    return out[:5]

def quantity_help(min_q, max_q, rate_per_1000=None, qty=None):
    sug = quantity_suggestions(min_q, max_q, qty)
    lines = [f'Quantity must be between **{int(min_q)}** and **{int(max_q)}**.']
    if qty is not None and not (int(min_q) <= int(qty) <= int(max_q)):
        nearest = int(min_q) if int(qty) < int(min_q) else int(max_q)
        lines.append(f'Nearest valid quantity: **{nearest}**')
    if sug:
        label = 'Popular packs: ' + ', '.join(str(q) for q in sug)
        if rate_per_1000:
            label += '  (' + ', '.join(
                f'{q}=${float(rate_per_1000) * q / 1000:.3f}' for q in sug[:3]) + ')'
        lines.append(label)
    return '\n'.join(lines)

# ---------------------------------------------------------------- 7. routing
def _norm_service_name(name):
    n = str(name or '').lower().replace('🌟', ' ')
    n = re.sub(r'[^a-z0-9]+', ' ', n)
    return ' '.join(n.split())

def provider_label(sid):
    sid = str(sid)
    if sid.startswith('ext_'):
        return f"external_{sid.split('_')[1]}"
    if sid.startswith('p2_'):
        return 'provider2'
    return 'main'

_p2_cache = {'ts': 0, 'data': []}
def _provider2_services_cached():
    if time.time() - _p2_cache['ts'] < 3600 and _p2_cache['data']:
        return _p2_cache['data']
    data = provider2_services()
    if data:
        _p2_cache.update(ts=time.time(), data=data)
    return data

def routing_candidates(service, quantity=None):
    """Same-service candidates across providers. A candidate only counts when
    its normalised name EXACTLY matches the chosen service (provider service
    IDs are not portable, so name is the only safe join key) and, when a
    quantity is known, its min/max accepts it."""
    if not service:
        return []
    target = _norm_service_name(service.get('name'))
    if not target:
        return []
    cands = []
    pool = list(utils.get_cached_services() or [])
    for s in _provider2_services_cached():
        s2 = dict(s); s2['service'] = f"p2_{s.get('service')}"
        pool.append(s2)
    for s in pool:
        if _norm_service_name(s.get('name')) != target:
            continue
        try:
            rate = float(s.get('rate'))
        except Exception:
            continue
        if quantity is not None:
            try:
                if not (int(s.get('min', 0)) <= int(quantity) <= int(s.get('max', 10**9))):
                    continue
            except Exception:
                continue
        cands.append({'sid': str(s.get('service')), 'rate': rate,
                      'provider': provider_label(s.get('service')),
                      'name': s.get('name')})
    return cands

def choose_cheapest(candidates, original_sid):
    """Pure selection: cheapest candidate, ties keep the original provider."""
    if not candidates:
        return None
    best = min(candidates, key=lambda c: c['rate'])
    orig = next((c for c in candidates if c['sid'] == str(original_sid)), None)
    if orig and orig['rate'] <= best['rate']:
        return orig
    return best

def place_order_routed(sid, **kwargs):
    """Place via cheapest matching provider. Returns (result, provider, routed_sid).
    Single-provider / no exact match / routing disabled -> original behaviour."""
    original = str(sid)
    if not PROVIDER_ROUTING:
        return api.place_order(sid, **kwargs), provider_label(sid), original
    try:
        service = next((s for s in (utils.get_cached_services() or [])
                        if str(s.get('service')) == original), None)
        chosen = choose_cheapest(
            routing_candidates(service, kwargs.get('quantity')), original)
    except Exception as e:
        logging.error(f'routing lookup failed, using original provider: {e}')
        chosen = None
    if not chosen or chosen['sid'] == original:
        return api.place_order(sid, **kwargs), provider_label(sid), original
    logging.info(f"Routing order sid {original} -> {chosen['sid']} "
                 f"({chosen['provider']}, rate {chosen['rate']})")
    res = api.place_order(chosen['sid'], **kwargs)
    if isinstance(res, dict) and res.get('order'):
        return res, chosen['provider'], chosen['sid']
    err = str(res.get('error', '')) if isinstance(res, dict) else 'invalid provider response'
    if 'timeout' in err.lower():
        # ambiguous: order may exist on the cheap provider; do not double-place
        return res, chosen['provider'], chosen['sid']
    logging.warning(f"Routed provider rejected ({err}); retrying original {original}")
    return api.place_order(sid, **kwargs), provider_label(sid), original

# ---------------------------------------------------------------- 17. announce
def announce(text):
    """Post to ANNOUNCE_CHANNEL_ID if configured. Returns True if sent."""
    if not ANNOUNCE_CHANNEL_ID:
        return False
    try:
        bot.send_message(ANNOUNCE_CHANNEL_ID, text, parse_mode='Markdown',
                         disable_web_page_preview=True)
        return True
    except Exception as e:
        logging.error(f'announce failed: {e}')
        return False

def announce_coupon(code, pct, days):
    return announce(f'🎟️ **NEW COUPON!**\nUse code `{str(code).upper()}` for '
                    f'**{pct}% discount** (valid {days} days).\n'
                    f'Send /coupon {str(code).upper()} in the bot to activate.')

def announce_flash_sale(pct):
    return announce(f'⚡ **FLASH SALE!**\n**{pct}% discount** on orders for a '
                    f'limited time. Order now before it ends!')

def announce_new_services(names):
    names = [str(n)[:80] for n in names if n][:5]
    if not names:
        return False
    body = '\n'.join(f'• {utils.escape_md(n)}' for n in names)
    return announce(f'🆕 **NEW SERVICES ADDED!**\n{body}\nOpen the bot to order.')

@bot.message_handler(commands=['announce'])
def cmd_announce(message):
    if str(message.chat.id) != str(ADMIN_ID):
        return
    text = (message.text or '').split(None, 1)
    if len(text) < 2:
        return bot.send_message(message.chat.id, 'Usage: /announce your message')
    if not ANNOUNCE_CHANNEL_ID:
        return bot.send_message(message.chat.id,
                                '⚠️ ANNOUNCE_CHANNEL_ID env is not set; auto-post is off.')
    ok = announce(f'📢 **ANNOUNCEMENT**\n{text[1]}')
    bot.send_message(message.chat.id, '✅ Posted to channel.' if ok else '❌ Post failed (check bot is channel admin).')

# ---------------------------------------------------------------- 18. inactive
def select_inactive(users, now=None, days=None, limit=None):
    """Pure selection from user dicts: inactive >= days, has balance or past
    spend, not banned/shadow/fake/blocked, not reminded in last 7 days."""
    now = now or datetime.now()
    days = INACTIVE_DAYS if days is None else days
    limit = INACTIVE_MAX_PER_RUN if limit is None else limit
    cutoff = now - timedelta(days=days)
    remind_cutoff = now - timedelta(days=7)
    out = []
    for u in users:
        if u.get('is_fake') or u.get('banned') or u.get('shadow_banned') or u.get('bot_blocked'):
            continue
        if not (float(u.get('balance', 0) or 0) > 0 or float(u.get('spent', 0) or 0) > 0):
            continue
        last = u.get('last_active') or u.get('joined')
        if not isinstance(last, datetime) or last > cutoff:
            continue
        reminded = u.get('last_inactive_reminder')
        if isinstance(reminded, datetime) and reminded > remind_cutoff:
            continue
        out.append(u)
    out.sort(key=lambda u: u.get('last_active') or u.get('joined'))
    return out[:limit]

def run_inactive_reminders(limit=None):
    """Daily job + admin trigger. Returns summary dict; never raises."""
    summary = {'selected': 0, 'sent': 0, 'blocked': 0, 'failed': 0}
    try:
        users = list(users_col.find({'is_fake': {'$ne': True}}))
        targets = select_inactive(users, limit=limit)
        summary['selected'] = len(targets)
        for u in targets:
            uid = u['_id']
            bal = float(u.get('balance', 0) or 0)
            text = ('👋 **We miss you!**\nYou have not used the bot for a while.'
                    + (f'\n💰 Your balance: **${bal:.2f}** — use it before offers change!'
                       if bal > 0 else '\nNew services and offers are waiting for you.')
                    + (f'\n🎁 {INACTIVE_OFFER_TEXT}' if INACTIVE_OFFER_TEXT else '')
                    + '\nTap 🚀 New Order to continue.')
            try:
                bot.send_message(uid, text, parse_mode='Markdown',
                                 reply_markup=utils.main_menu())
                users_col.update_one({'_id': uid}, {'$set': {
                    'last_inactive_reminder': datetime.now()}})
                summary['sent'] += 1
            except Exception as e:
                if '403' in str(e) or 'blocked' in str(e).lower() or \
                        'deactivated' in str(e).lower():
                    users_col.update_one({'_id': uid}, {'$set': {'bot_blocked': True}})
                    summary['blocked'] += 1
                else:
                    summary['failed'] += 1
                    logging.error(f'inactive reminder to {uid}: {e}')
            time.sleep(0.05)
    except Exception as e:
        logging.error(f'run_inactive_reminders: {e}')
    return summary

def touch_last_active(uid):
    """Throttled last_active update (max once/hour/user via Redis)."""
    try:
        if redis_client.set(f'active_touch_{uid}', '1', nx=True, ex=3600):
            users_col.update_one({'_id': uid},
                                 {'$set': {'last_active': datetime.now(), 'bot_blocked': False}})
    except Exception:
        pass

@bot.message_handler(commands=['send_inactive'])
def cmd_send_inactive(message):
    if str(message.chat.id) != str(ADMIN_ID):
        return
    s = run_inactive_reminders()
    bot.send_message(message.chat.id,
                     f"📨 Inactive reminders: selected {s['selected']}, sent {s['sent']}, "
                     f"blocked {s['blocked']}, failed {s['failed']}.")

# ---------------------------------------------------------------- 23. maintenance
def maintenance_blocks(settings, uid):
    """Pure: True when maintenance is on and uid is not the admin."""
    return bool((settings or {}).get('maintenance')) and str(uid) != str(ADMIN_ID)

def maintenance_block(uid):
    """Send maintenance notice + True if blocked (for feature commands)."""
    try:
        if maintenance_blocks(utils.get_settings(), uid):
            msg = utils.escape_md(utils.get_settings().get(
                'maintenance_msg', 'Bot is currently upgrading.'))
            bot.send_message(uid, f'🚧 **SYSTEM MAINTENANCE**\n{msg}',
                             parse_mode='Markdown')
            return True
    except Exception:
        pass
    return False

@bot.message_handler(commands=['maintenance'])
def cmd_maintenance(message):
    if str(message.chat.id) != str(ADMIN_ID):
        return
    parts = (message.text or '').split()
    s = utils.get_settings()
    if len(parts) < 2:
        return bot.send_message(
            message.chat.id,
            f"🛠 Maintenance is currently **{'ON 🔴' if s.get('maintenance') else 'OFF 🟢'}**.\n"
            'Usage: /maintenance on|off', parse_mode='Markdown')
    new = parts[1].lower() in ('on', '1', 'true', 'yes')
    config_col.update_one({'_id': 'settings'}, {'$set': {'maintenance': new}}, upsert=True)
    utils.update_settings_cache('maintenance', new)
    bot.send_message(message.chat.id,
                     f"🛠 Maintenance **{'ENABLED 🔴' if new else 'DISABLED 🟢'}**.",
                     parse_mode='Markdown')


# ---------------------------------------------------------------- background jobs
def _daily_jobs():
    last_report = last_backup = None
    while True:
        try:
            now = datetime.now()
            if now.hour == 23 and last_report != now.date():
                last_report = now.date()
                s = today_stats()
                alert_admin(f"📊 **DAILY REPORT {s['date']}**\nOrders: {s['orders']}\n"
                            f"Sales: ${s['sales_usd']}\nEst. profit: ${s['est_profit_usd']}")
            if now.hour == 12 and globals().get('_last_inactive') != now.date():
                globals()['_last_inactive'] = now.date()
                logging.info(f"Inactive reminders: {run_inactive_reminders()}")
            if now.hour == 3 and last_backup != now.date():
                last_backup = now.date()
                logging.info(f"Mongo backup: {backup_mongo()}")
            # Low provider balance, checked hourly but alerted at most once
            # per provider per 24h (cooldown persisted in MongoDB so restarts
            # do not re-alert). Re-alert early only if the balance drops
            # another $1+; reset once it recovers above the threshold.
            # Provider2 is checked only when separately configured — an
            # unconfigured Provider2 must never fall back to the main account.
            _providers = [('Main', None, None)]
            if PROVIDER2_URL and PROVIDER2_KEY:
                _providers.append(('Provider2', PROVIDER2_URL, PROVIDER2_KEY))
            _alert_state = (config_col.find_one({'_id': 'low_balance_alerts'})
                            or {}).get('providers', {})
            _state_changed = False
            for label, url, key in _providers:
                bal = api.get_provider_balance(url, key)
                if bal is None:
                    continue
                if bal >= LOW_BALANCE_USD:
                    if label in _alert_state:
                        del _alert_state[label]
                        _state_changed = True
                    continue
                _prev = _alert_state.get(label) or {}
                _last_at = _prev.get('at') or 0
                _last_bal = _prev.get('bal')
                _due = (time.time() - _last_at >= 86400
                        or _last_bal is None
                        or bal <= _last_bal - 1)
                if _due:
                    alert_admin(f'⚠️ **LOW PROVIDER BALANCE** ({label}): ${bal:.2f}')
                    _alert_state[label] = {'at': time.time(), 'bal': bal}
                    _state_changed = True
            if _state_changed:
                config_col.update_one(
                    {'_id': 'low_balance_alerts'},
                    {'$set': {'providers': _alert_state}}, upsert=True)
        except Exception as e:
            logging.error(f'features daily jobs: {e}')
        time.sleep(3600)

threading.Thread(target=_daily_jobs, daemon=True).start()

# ---------------------------------------------------------------- bot commands
@bot.message_handler(commands=['coupon'])
def cmd_coupon(message):
    uid = message.chat.id
    if maintenance_block(uid): return
    if rate_limited(uid, 'coupon', 5, 60): return
    parts = (message.text or '').split()
    if len(parts) < 2:
        return bot.send_message(uid, '🎟️ Usage: /coupon CODE')
    res = redeem_coupon(uid, parts[1])
    if not res:
        return bot.send_message(uid, t(uid, 'coupon_bad'))
    pct, until = res
    bot.send_message(uid, t(uid, 'coupon_ok', pct=pct, until=until.strftime('%Y-%m-%d')))

@bot.message_handler(commands=['vip'])
def cmd_vip(message):
    uid = message.chat.id
    if maintenance_block(uid): return
    if rate_limited(uid, 'vip', 5, 60): return
    u = users_col.find_one({'_id': uid}) or {}
    if isinstance(u.get('vip_until'), datetime) and u['vip_until'] > datetime.now():
        return bot.send_message(uid, t(uid, 'vip_ok', pct=u.get('vip_discount', VIP_DISCOUNT),
                                       until=u['vip_until'].strftime('%Y-%m-%d')))
    mk = types.InlineKeyboardMarkup()
    mk.add(types.InlineKeyboardButton(
        f'👑 Buy VIP ${VIP_PRICE_USD:.2f} / {VIP_DAYS} days', callback_data='BUY_VIP'))
    bot.send_message(uid, f'👑 **VIP** — {VIP_DISCOUNT}% extra discount on every order.',
                     reply_markup=mk, parse_mode='Markdown')

@bot.callback_query_handler(func=lambda c: c.data == 'BUY_VIP')
def cb_buy_vip(call):
    if maintenance_block(call.message.chat.id):
        return bot.answer_callback_query(call.id, '🚧 Maintenance mode is ON.')
    if not utils.check_sub(call.message.chat.id):
        return bot.answer_callback_query(
            call.id, '🛑 Join the required channel(s) first, then tap VERIFY.',
            show_alert=True)
    until, err = buy_vip(call.message.chat.id)
    bot.answer_callback_query(call.id, err or 'VIP activated!')
    if until:
        bot.send_message(call.message.chat.id,
                         t(call.message.chat.id, 'vip_ok', pct=VIP_DISCOUNT,
                           until=until.strftime('%Y-%m-%d')))

@bot.message_handler(commands=['language'])
def cmd_language(message):
    uid = message.chat.id
    mk = types.InlineKeyboardMarkup()
    mk.add(types.InlineKeyboardButton('🇬🇧 English', callback_data='LANG|en'),
           types.InlineKeyboardButton('🇧🇩 বাংলা', callback_data='LANG|bn'))
    bot.send_message(uid, '🌐 Choose language / ভাষা বেছে নিন:', reply_markup=mk)

@bot.callback_query_handler(func=lambda c: c.data.startswith('LANG|'))
def cb_lang(call):
    uid = call.message.chat.id
    lang = call.data.split('|')[1]
    users_col.update_one({'_id': uid}, {'$set': {'lang': lang}})
    utils.clear_cached_user(uid)
    bot.answer_callback_query(call.id)
    bot.send_message(uid, t(uid, 'lang_set'), reply_markup=utils.main_menu())

@bot.message_handler(commands=['calc'])
def cmd_calc(message):
    uid = message.chat.id
    if maintenance_block(uid): return
    parts = (message.text or '').split()
    if len(parts) < 3 or not parts[2].isdigit():
        return bot.send_message(uid, '🧮 Usage: /calc service_id quantity')
    srv = next((s for s in utils.get_cached_services()
                if str(s.get('service')) == parts[1]), None)
    if not srv:
        return bot.send_message(uid, '❌ Service not found. Check the service ID.')
    u = utils.get_cached_user(uid) or {}
    rate = utils.calculate_price(srv.get('rate', 0), u.get('spent', 0),
                                 effective_discount(u), sid=srv.get('service'))
    qty = int(parts[2]); cost = rate * qty / 1000
    try:
        mn, mx = int(srv.get('min', 0)), int(srv.get('max', 9999999))
    except Exception:
        mn, mx = 0, 9999999
    bot.send_message(uid, f"🧮 **{utils.escape_md(str(srv.get('name',''))[:60])}**\n"
                          f"Qty: {qty}\nRate/1000: ${rate:.4f}\n**Total: ${cost:.4f}**\n"
                          + quantity_help(mn, mx, rate, qty),
                     parse_mode='Markdown')

@bot.message_handler(commands=['cancelorder'])
def cmd_cancel_order(message):
    uid = message.chat.id
    if maintenance_block(uid): return
    if rate_limited(uid, 'cancel', 5, 60): return
    parts = (message.text or '').split()
    if len(parts) < 2:
        return bot.send_message(uid, 'Usage: /cancelorder ORDER_ID')
    oid = int(parts[1]) if parts[1].isdigit() else parts[1]
    order = orders_col.find_one({'oid': oid, 'uid': uid,
                                 'is_shadow': {'$ne': True}})
    if not order:
        return bot.send_message(uid, '❌ Order not found.')
    res = api.cancel_order(oid)
    if res and not res.get('error'):
        orders_col.update_one({'_id': order['_id']}, {'$set': {'cancel_requested': True}})
        bot.send_message(uid, '✅ Cancel requested. Refund is automatic once the '
                              'provider confirms cancellation.')
    else:
        bot.send_message(uid, f"❌ Provider cannot cancel this order: "
                              f"{(res or {}).get('error', 'unknown')}")

@bot.message_handler(commands=['massorder'])
def cmd_mass_order(message):
    uid = message.chat.id
    if maintenance_block(uid): return
    lines = (message.text or '').split('\n', 1)
    if len(lines) < 2:
        return bot.send_message(uid, '📝 Send:\n/massorder\nservice_id|link|quantity\n'
                                     'service_id|link|quantity', parse_mode='Markdown')
    rows, errors = parse_mass_order(lines[1])
    if errors or not rows:
        return bot.send_message(uid, '❌ ' + '\n'.join(errors or ['No valid lines.']))
    services = {str(s.get('service')): s for s in utils.get_cached_services()}
    u = utils.get_cached_user(uid) or {}
    total, priced = 0.0, []
    for r in rows:
        srv = services.get(r['sid'])
        if not srv:
            return bot.send_message(uid, f"❌ Service {r['sid']} not found.")
        ok, _plat, err = validate_link(r['link'], srv)
        if not ok:
            return bot.send_message(uid, f"❌ Service {r['sid']}: {err}")
        try:
            mn, mx = int(srv.get('min', 0)), int(srv.get('max', 9999999))
        except Exception:
            mn, mx = 0, 9999999
        if not (mn <= r['qty'] <= mx):
            return bot.send_message(uid, f"❌ Service {r['sid']}: " +
                                    quantity_help(mn, mx, qty=r['qty']))
        rate = utils.calculate_price(srv.get('rate', 0), u.get('spent', 0),
                                     effective_discount(u), sid=srv.get('service'))
        r['cost'] = rate * r['qty'] / 1000; total += r['cost']; priced.append(r)
    _mass_drafts[uid] = {'rows': priced, 'total': total, 'ts': time.time()}
    mk = types.InlineKeyboardMarkup()
    mk.add(types.InlineKeyboardButton(f'✅ Place {len(priced)} orders (${total:.4f})',
                                      callback_data='MASS_CONFIRM'))
    bot.send_message(uid, f'📝 {len(priced)} orders, total **${total:.4f}**. Confirm?',
                     reply_markup=mk, parse_mode='Markdown')

@bot.callback_query_handler(func=lambda c: c.data == 'MASS_CONFIRM')
def cb_mass_confirm(call):
    uid = call.message.chat.id
    if maintenance_block(uid):
        return bot.answer_callback_query(call.id, '🚧 Maintenance mode is ON.')
    if not utils.check_sub(uid):
        return bot.answer_callback_query(
            call.id, '🛑 Join the required channel(s) first, then tap VERIFY.',
            show_alert=True)
    draft = _mass_drafts.pop(uid, None)
    if not draft or time.time() - draft['ts'] > 600:
        return bot.answer_callback_query(call.id, 'Expired. Send /massorder again.')
    # Hidden/disabled services must not be orderable via a stale draft.
    _hidden = {str(h) for h in utils.get_settings().get('hidden_services', [])}
    _overrides = utils.get_service_overrides()
    if any(str(r['sid']) in _hidden
           or (_overrides.get(str(r['sid'])) or {}).get('disabled')
           for r in draft['rows']):
        return bot.answer_callback_query(
            call.id, '❌ One of these services is no longer available.',
            show_alert=True)
    total = draft['total']
    r = users_col.update_one({'_id': uid, 'balance': {'$gte': total}},
                             {'$inc': {'balance': -total, 'spent': total}})
    if r.modified_count == 0:
        return bot.answer_callback_query(call.id, 'Insufficient balance.')
    utils.clear_cached_user(uid)
    placed, placed_cost, settled = 0, 0.0, False
    try:
        for row in draft['rows']:
            try:
                res, provider, routed_sid = place_order_routed(
                    row['sid'], link=row['link'], quantity=row['qty'])
            except Exception as e:
                logging.error(f'mass order row failed: {e}')
                continue
            if isinstance(res, dict) and res.get('order'):
                orders_col.insert_one(
                    {'oid': res['order'], 'uid': uid, 'sid': routed_sid,
                     'provider': provider, 'link': row['link'],
                     'qty': row['qty'], 'cost': row['cost'],
                     'status': 'pending', 'date': datetime.now()})
                # Counted placed only after the order row is recorded.
                placed += 1
                placed_cost += row['cost']
    except Exception as e:
        logging.error(f'mass order loop failed: {e}')
    finally:
        # Refund exactly the unplaced remainder, once, whatever happened
        # above (exception, non-dict provider reply, notification error).
        refund = round(total - placed_cost, 10)
        if refund > 0 and not settled:
            settled = True
            try:
                users_col.update_one({'_id': uid},
                                     {'$inc': {'balance': refund, 'spent': -refund}})
                utils.clear_cached_user(uid)
            except Exception as e:
                logging.error(f'mass order refund failed uid={uid}: {e}')
    refund = round(total - placed_cost, 10)
    try:
        bot.answer_callback_query(call.id, f'{placed} orders placed.')
    except Exception:
        pass
    try:
        bot.send_message(uid, f'✅ Mass order done: {placed}/{len(draft["rows"])} placed'
                              + (f', ${refund:.4f} refunded.' if refund > 0 else '.'))
    except Exception:
        pass

# ---------------------------------------------------------------- flask routes
def register_routes(app):
    from flask import request, session, redirect, url_for, jsonify, render_template_string

    @app.errorhandler(Exception)
    def _alert_unhandled(e):
        # Only alert on real 500s; re-raise HTTP errors untouched.
        from werkzeug.exceptions import HTTPException
        if isinstance(e, HTTPException):
            return e
        logging.error(traceback.format_exc())
        alert_admin(f'🚨 **SERVER ERROR**\n`{str(e)[:300]}`')
        return 'Internal Server Error', 500

    @app.route('/api/stats')
    def api_stats():
        if 'admin' not in session: return jsonify({'error': 'unauthorized'}), 401
        return jsonify(today_stats())

    @app.route('/create_coupon', methods=['POST'])
    def create_coupon_route():
        if 'admin' not in session: return redirect(url_for('login'))
        create_coupon(request.form.get('code', ''), request.form.get('pct', 0),
                      request.form.get('days', 30), request.form.get('limit', 100))
        announce_coupon(request.form.get('code', ''), request.form.get('pct', 0),
                        request.form.get('days', 30))
        return redirect(url_for('index'))

    @app.route('/send_broadcast_buttons', methods=['POST'])
    def broadcast_buttons():
        if 'admin' not in session: return redirect(url_for('login'))
        msg = request.form.get('msg', '')
        btn_text, btn_url = request.form.get('btn_text', ''), request.form.get('btn_url', '')
        def task():
            mk = None
            if btn_text and btn_url:
                mk = types.InlineKeyboardMarkup()
                mk.add(types.InlineKeyboardButton(btn_text, url=btn_url))
            for u in users_col.find({'is_fake': {'$ne': True}}):
                try:
                    bot.send_message(u['_id'], f'📢 **BROADCAST**\n━━━━━━━━━━━━\n{msg}',
                                     reply_markup=mk, parse_mode='Markdown')
                    time.sleep(0.05)
                except Exception: pass
        threading.Thread(target=task, daemon=True).start()
        return redirect(url_for('index'))

    @app.route('/admin_logins')
    def admin_logins():
        if 'admin' not in session: return redirect(url_for('login'))
        from markupsafe import escape as _esc
        rows = list(admin_logins_col.find().sort('date', -1).limit(100))
        html = '<h2>Admin login log</h2>' + ''.join(
            f"<p>{_esc(r.get('date'))} — {_esc(r.get('ip'))} — "
            f"{'OK' if r.get('ok') else 'FAILED'}</p>"
            for r in rows)
        return render_template_string(html)

    @app.route('/login_otp', methods=['GET', 'POST'])
    def login_otp():
        if not session.get('admin_pending'):
            return redirect(url_for('login'))
        if request.method == 'POST':
            if check_admin_otp(request.form.get('otp', '')):
                session.pop('admin_pending', None)
                session['admin'] = True
                log_admin_login(request.remote_addr, True)
                return redirect(url_for('index'))
            log_admin_login(request.remote_addr, False)
            return 'Wrong code. <a href="/login_otp">Try again</a>', 401
        return ('<form method="post"><h3>Enter the code sent to your Telegram</h3>'
                '<input name="otp" inputmode="numeric"><button>Verify</button></form>')

    @app.route('/backup_now')
    def backup_now():
        if 'admin' not in session: return redirect(url_for('login'))
        return f'Backup saved: {backup_mongo()}'
