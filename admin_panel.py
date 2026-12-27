"""
admin_panel.py — extra TITAN admin-panel features (additive).

Dashboard chart + provider balance, deposits, order search/cancel,
service manager, coupon manager, user detail, broadcast history/schedule,
maintenance toggle, audit log, backup download, security section.
All routes require the existing admin session. Balance changes are atomic
and approve/refund transitions are idempotent (guarded status change).
"""
import os
import json
import time
import logging
import threading
from datetime import datetime, timedelta

from bson.objectid import ObjectId
from pymongo import ReturnDocument

from loader import bot, db, users_col, orders_col, config_col, redis_client
import utils
import api
import features

deposits_col = db['deposits']
broadcasts_col = db['broadcasts']
audit_col = db['audit_log']

LOW_PROVIDER_BALANCE = features._f('LOW_PROVIDER_BALANCE',
                                   os.environ.get('LOW_BALANCE_ALERT_USD', 5))
# partial/completed are terminal for a FULL refund: a partial order has
# already been refunded for its remains, a completed one delivered.
TERMINAL_ORDER = ('refunded', 'canceled', 'cancelled', 'fail', 'failed',
                  'partial', 'completed')


def audit(action, details='', ip=''):
    try:
        audit_col.insert_one({'date': datetime.now(), 'action': str(action)[:80],
                              'details': str(details)[:500], 'ip': str(ip or '')[:60]})
    except Exception:
        pass


def _notify(uid, text):
    try:
        bot.send_message(uid, text, parse_mode='Markdown')
    except Exception:
        pass


# ------------------------------------------------------------------ deposits
def record_deposit_request(uid, amt, method, trx):
    """Called by the bot when a manual deposit request is submitted."""
    try:
        if deposits_col.find_one({'uid': int(uid), 'trx': str(trx)[:80],
                                  'status': 'pending'}):
            return  # duplicate pending request for same TrxID
        deposits_col.insert_one({
            'uid': int(uid), 'amt': float(amt), 'method': str(method)[:60],
            'trx': str(trx)[:80], 'status': 'pending', 'source': 'manual',
            'date': datetime.now()})
    except Exception as e:
        logging.warning(f'record_deposit_request failed: {e}')


def _credit_deposit(dep):
    """Credit an already-transitioned (pending->approved) deposit once."""
    uid, amt = dep['uid'], float(dep['amt'])
    users_col.update_one({'_id': uid}, {'$inc': {'balance': amt}})
    utils.clear_cached_user(uid)
    u = users_col.find_one({'_id': uid}) or {}
    if u.get('ref_by'):
        s = config_col.find_one({'_id': 'settings'}) or {}
        comm = amt * (features.ref_commission_pct(
            u['ref_by'], float(s.get('dep_commission', 5.0))) / 100)
        if comm > 0:
            users_col.update_one({'_id': u['ref_by']},
                                 {'$inc': {'balance': comm, 'ref_earnings': comm}})
            utils.clear_cached_user(u['ref_by'])
            _notify(u['ref_by'],
                    f'💸 **COMMISSION EARNED!**\nYour referral made a deposit. '
                    f'You earned `${comm:.3f}`!')
    _notify(uid, f'✅ **DEPOSIT APPROVED!**\nAmount: `${amt:.2f}` added to '
                 f'your wallet.\nTrxID: `{dep.get("trx", "")}`')


def decide_deposit(dep_id, action):
    """Atomically transition a pending deposit. Returns (ok, dep_or_none).

    Approving first claims the TrxID globally (fail-closed): if the same
    TrxID was already credited via auto-deposit, a gateway, or another
    manual record/user, this approval is refused and nothing is credited;
    the record stays pending so the admin can reject it explicitly."""
    try:
        oid = ObjectId(dep_id)
    except Exception:
        return False, None
    if action == 'approve':
        pending = deposits_col.find_one({'_id': oid, 'status': 'pending'})
        if not pending:
            return False, None
        trx = str(pending.get('trx') or '').strip() or f'DEP-{oid}'
        if not features.claim_trx(trx, pending['uid'],
                                  str(pending.get('method') or 'manual'),
                                  fail_closed=True):
            logging.warning(
                f"deposit approve refused: TrxID already claimed "
                f"(uid={pending['uid']})")
            return False, pending
    new_status = 'approved' if action == 'approve' else 'rejected'
    dep = deposits_col.find_one_and_update(
        {'_id': oid, 'status': 'pending'},
        {'$set': {'status': new_status, 'decided': datetime.now()}},
        return_document=ReturnDocument.AFTER)
    if not dep:
        if action == 'approve':
            # Lost a concurrent decide race after claiming: release the
            # claim so the TrxID is not burned without a credit.
            try:
                features.used_trx_col.delete_one(
                    {'trx': trx.strip().upper(), 'uid': pending['uid']})
            except Exception:
                pass
        return False, None
    if action == 'approve':
        _credit_deposit(dep)
    else:
        _notify(dep['uid'], f'❌ **DEPOSIT REJECTED!**\nYour TrxID '
                            f'`{dep.get("trx", "")}` was invalid. Contact Admin.')
    return True, dep


def decide_deposit_by_trx(uid, trx, action):
    """Telegram approve/reject button path. Returns True if a pending
    deposit record existed (and was decided exactly once)."""
    dep = deposits_col.find_one({'uid': int(uid), 'trx': str(trx),
                                 'status': 'pending'})
    if not dep:
        # Already decided (or unknown): report the actual outcome, False,
        # so the caller never shows a success message for a no-op.
        return False
    ok, _ = decide_deposit(str(dep['_id']), action)
    return ok


# ------------------------------------------------------------------ orders
def refund_order_atomic(oid, new_status='refunded'):
    """Transition a non-terminal order once and refund what is left of its
    cost (cost - refunded_amount already returned, e.g. a partial refund).
    Partial/completed orders are terminal here. Returns the order doc
    (with '_refund_amount'), or None if already terminal/missing/shadow."""
    try:
        oid_val = int(oid)
    except Exception:
        oid_val = oid
    existing = orders_col.find_one({'oid': oid_val,
                                    'is_shadow': {'$ne': True}})
    if not existing:
        return None
    cost = float(existing.get('cost', 0) or 0)
    already = float(existing.get('refunded_amount', 0) or 0)
    refund_amt = max(0.0, cost - already)
    o = orders_col.find_one_and_update(
        {'_id': existing['_id'], 'status': {'$nin': list(TERMINAL_ORDER)},
         'is_shadow': {'$ne': True}},
        {'$set': {'status': new_status, 'refunded_at': datetime.now()},
         '$inc': {'refunded_amount': refund_amt}},
        return_document=ReturnDocument.AFTER)
    if not o:
        return None
    if refund_amt > 0:
        users_col.update_one({'_id': o['uid']},
                             {'$inc': {'balance': refund_amt,
                                       'spent': -refund_amt}})
        utils.clear_cached_user(o['uid'])
    o['_refund_amount'] = refund_amt
    return o


# ------------------------------------------------------------------ services
def service_overrides():
    doc = config_col.find_one({'_id': 'service_overrides'}) or {}
    return doc.get('overrides', {}) or {}


def set_service_override(sid, **fields):
    sid = str(sid)
    update = {f'overrides.{sid}.{k}': v for k, v in fields.items()}
    config_col.update_one({'_id': 'service_overrides'}, {'$set': update},
                          upsert=True)
    try:
        redis_client.delete('service_overrides_cache')
    except Exception:
        pass


# ------------------------------------------------------------------ broadcast
def send_broadcast_now(msg, btn_text='', btn_url='', audience='all'):
    """Send to users; returns recipient count actually delivered."""
    from telebot import types
    mk = None
    if btn_text and btn_url:
        mk = types.InlineKeyboardMarkup()
        mk.add(types.InlineKeyboardButton(btn_text, url=btn_url))
    query = {'is_fake': {'$ne': True}}
    if audience == 'spenders':
        query['spent'] = {'$gt': 0}
    sent = 0
    for u in users_col.find(query):
        try:
            bot.send_message(u['_id'], f'📢 **BROADCAST**\n━━━━━━━━━━━━\n{msg}',
                             reply_markup=mk, parse_mode='Markdown')
            sent += 1
            time.sleep(0.05)
        except Exception:
            pass
    return sent


def log_broadcast(msg, recipients=None, status='sent', scheduled_for=None,
                  btn_text='', btn_url='', audience='all'):
    doc = {'msg': str(msg)[:4000], 'btn_text': btn_text, 'btn_url': btn_url,
           'audience': audience, 'status': status,
           'recipients': recipients, 'created': datetime.now(),
           'scheduled_for': scheduled_for,
           'sent_at': datetime.now() if status == 'sent' else None}
    try:
        return broadcasts_col.insert_one(doc).inserted_id
    except Exception:
        return None


def _broadcast_scheduler():
    while True:
        try:
            time.sleep(60)
            due = broadcasts_col.find_one_and_update(
                {'status': 'scheduled',
                 'scheduled_for': {'$lte': datetime.now()}},
                {'$set': {'status': 'sending'}},
                return_document=ReturnDocument.AFTER)
            if due:
                sent = send_broadcast_now(due.get('msg', ''),
                                          due.get('btn_text', ''),
                                          due.get('btn_url', ''),
                                          due.get('audience', 'all'))
                broadcasts_col.update_one(
                    {'_id': due['_id']},
                    {'$set': {'status': 'sent', 'recipients': sent,
                              'sent_at': datetime.now()}})
                audit('broadcast_scheduled_sent',
                      f'recipients={sent} msg={str(due.get("msg", ""))[:120]}')
        except Exception as e:
            logging.warning(f'broadcast scheduler: {e}')


_scheduler_started = False


def _start_scheduler():
    global _scheduler_started
    if not _scheduler_started:
        _scheduler_started = True
        threading.Thread(target=_broadcast_scheduler, daemon=True).start()


# ------------------------------------------------------------------ context
def _provider_balance():
    try:
        cached = redis_client.get('provider_balance_cache')
        if cached is not None:
            return float(cached)
    except Exception:
        pass
    bal = api.get_provider_balance()
    if bal is not None:
        try:
            redis_client.setex('provider_balance_cache', 300, str(bal))
        except Exception:
            pass
    return bal


def _chart_data():
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    labels, orders_n, sales, deposits, profit = [], [], [], [], []
    margin = float(utils.get_settings().get('profit_margin', 20) or 20)
    for i in range(6, -1, -1):
        start = today - timedelta(days=i)
        end = start + timedelta(days=1)
        day_orders = list(orders_col.find(
            {'date': {'$gte': start, '$lt': end}}))
        day_sales = sum(float(o.get('cost', 0) or 0) for o in day_orders
                        if o.get('status') not in TERMINAL_ORDER)
        day_dep = sum(float(d.get('amt', 0) or 0) for d in deposits_col.find(
            {'status': 'approved', 'decided': {'$gte': start, '$lt': end}}))
        labels.append(start.strftime('%d %b'))
        orders_n.append(len(day_orders))
        sales.append(round(day_sales, 2))
        deposits.append(round(day_dep, 2))
        profit.append(round(day_sales * margin / (100 + margin), 2))
    return {'labels': labels, 'orders': orders_n, 'sales': sales,
            'deposits': deposits, 'profit': profit}


def panel_context(request):
    """Extra template context for the admin index page. Never raises."""
    ctx = {}
    try:
        ctx['chart_json'] = json.dumps(_chart_data())
    except Exception:
        ctx['chart_json'] = json.dumps({'labels': [], 'orders': [],
                                        'sales': [], 'deposits': [],
                                        'profit': []})
    try:
        bal = _provider_balance()
    except Exception:
        bal = None
    ctx['provider_balance'] = bal
    ctx['provider_balance_low'] = bal is not None and bal < LOW_PROVIDER_BALANCE
    ctx['low_balance_threshold'] = LOW_PROVIDER_BALANCE

    # deposits: panel records + auto-deposit (SMS) transaction list
    try:
        ctx['deposits'] = list(deposits_col.find().sort('date', -1).limit(100))
        ctx['pending_deposits'] = deposits_col.count_documents(
            {'status': 'pending'})
    except Exception:
        ctx['deposits'], ctx['pending_deposits'] = [], 0
    try:
        trx_doc = config_col.find_one({'_id': 'transactions'}) or {}
        ctx['auto_deposits'] = list(reversed(
            trx_doc.get('valid_list', [])[-50:]))
    except Exception:
        ctx['auto_deposits'] = []

    # order search / filter
    oq = (request.args.get('oq') or '').strip()
    ostatus = (request.args.get('ostatus') or '').strip().lower()
    ctx['oq'], ctx['ostatus'] = oq, ostatus
    if oq or ostatus:
        query = {}
        if ostatus:
            query['status'] = ostatus
        if oq:
            if oq.isdigit():
                query['$or'] = [{'oid': int(oq)}, {'oid': oq},
                                {'uid': int(oq)}, {'uid': oq},
                                {'user_id': int(oq)}, {'user_id': oq}]
            else:
                query['link'] = {'$regex': oq, '$options': 'i'}
        try:
            ctx['orders'] = list(orders_col.find(query).sort('_id', -1)
                                 .limit(100))
        except Exception:
            pass

    # service manager (search + cap; full catalogue can be thousands)
    sq = (request.args.get('sq') or '').strip().lower()
    ctx['sq'] = request.args.get('sq') or ''
    overrides = {}
    try:
        overrides = service_overrides()
        all_services = utils.get_cached_services(include_disabled=True) or []
        ctx['services_total'] = len(all_services)
        if sq:
            shown = [s for s in all_services
                     if sq in str(s.get('name', '')).lower()
                     or sq == str(s.get('service', '')).lower()
                     or sq in str(s.get('category', '')).lower()][:100]
        else:
            shown = all_services[:100]
        for s in shown:
            ov = overrides.get(str(s.get('service')), {})
            s['_display_name'] = utils.strip_provider_brand(s.get('name', '')) or 'Premium Service'
            s['_display_category'] = utils.strip_provider_brand(s.get('category', ''))
            s['_disabled'] = bool(ov.get('disabled'))
            s['_margin'] = ov.get('margin')
            try:
                s['_sell_rate'] = round(utils.calculate_price(
                    s.get('rate', 0), 0, 0, sid=s.get('service')), 4)
            except Exception:
                s['_sell_rate'] = s.get('rate')
        ctx['panel_services'] = shown
        ctx['services_disabled_count'] = sum(
            1 for v in overrides.values() if v.get('disabled'))
    except Exception:
        ctx['panel_services'], ctx['services_total'] = [], 0
        ctx['services_disabled_count'] = 0

    try:
        ctx['coupons'] = list(features.coupons_col.find()
                              .sort('created', -1).limit(100))
    except Exception:
        ctx['coupons'] = []
    try:
        ctx['broadcasts'] = list(broadcasts_col.find()
                                 .sort('created', -1).limit(50))
    except Exception:
        ctx['broadcasts'] = []
    try:
        ctx['audit_logs'] = list(audit_col.find().sort('date', -1).limit(100))
    except Exception:
        ctx['audit_logs'] = []
    try:
        ctx['admin_logins'] = list(features.admin_logins_col.find()
                                   .sort('date', -1).limit(50))
        ctx['failed_logins'] = features.admin_logins_col.count_documents(
            {'ok': False})
        ctx['failed_logins_24h'] = features.admin_logins_col.count_documents(
            {'ok': False, 'date': {'$gte': datetime.now() - timedelta(days=1)}})
    except Exception:
        ctx['admin_logins'], ctx['failed_logins'] = [], 0
        ctx['failed_logins_24h'] = 0
    ctx['admin_2fa_on'] = bool(features.ADMIN_2FA)
    return ctx


# ------------------------------------------------------------------ routes
def register_admin_panel(app):
    from flask import request, session, redirect, url_for, jsonify, send_file
    _start_scheduler()

    def _admin():
        return 'admin' in session

    def _back(tab):
        return redirect(url_for('index') + f'#{tab}')

    @app.route('/deposit_decide/<dep_id>/<action>', methods=['POST'])
    def deposit_decide(dep_id, action):
        if not _admin():
            return redirect(url_for('login'))
        if action not in ('approve', 'reject'):
            return _back('deposits')
        ok, dep = decide_deposit(dep_id, action)
        if ok:
            audit(f'deposit_{action}',
                  f"uid={dep['uid']} amt={dep['amt']} trx={dep.get('trx')}",
                  request.remote_addr)
        elif action == 'approve' and dep:
            # Refused: TrxID already claimed/credited elsewhere.
            audit('deposit_approve_refused_duplicate_trx',
                  f"uid={dep['uid']} trx={dep.get('trx')}",
                  request.remote_addr)
        return _back('deposits')

    @app.route('/cancel_order_admin/<int:oid>', methods=['POST'])
    def cancel_order_admin(oid):
        if not _admin():
            return redirect(url_for('login'))
        provider_note = ''
        existing = orders_col.find_one({'oid': oid})
        if not existing or existing.get('is_shadow') or \
                str(existing.get('status', '')).strip().lower() in TERMINAL_ORDER:
            # Never send a shadow/unknown OID to the provider: it could
            # collide with a real provider order.
            return _back('orders')
        try:
            res = api.cancel_order(oid)
            provider_note = 'provider accepted' if not (
                isinstance(res, dict) and res.get('error')) else \
                f"provider: {str(res.get('error'))[:80]}"
        except Exception as e:
            provider_note = f'provider error: {e}'
        # Refund locally exactly once regardless of provider reply; the
        # status webhook cannot double-refund a terminal order.
        o = refund_order_atomic(oid, new_status='canceled')
        if o:
            audit('order_cancel',
                  f"oid={oid} uid={o['uid']} cost={o.get('cost')} {provider_note}",
                  request.remote_addr)
            _notify(o['uid'], f'❌ **ORDER CANCELLED!**\nOrder `{oid}` was '
                              f'cancelled by admin. '
                              f'`${float(o.get("_refund_amount", o.get("cost", 0))):.3f}` '
                              f'refunded to your wallet.')
        return _back('orders')

    @app.route('/service_toggle/<sid>', methods=['POST'])
    def service_toggle(sid):
        if not _admin():
            return redirect(url_for('login'))
        ov = service_overrides().get(str(sid), {})
        new_state = not bool(ov.get('disabled'))
        set_service_override(sid, disabled=new_state)
        audit('service_toggle', f'sid={sid} disabled={new_state}',
              request.remote_addr)
        sq = request.form.get('sq', '')
        return redirect(url_for('index') + (f'?sq={sq}' if sq else '')
                        + '#services')

    @app.route('/service_margin/<sid>', methods=['POST'])
    def service_margin(sid):
        if not _admin():
            return redirect(url_for('login'))
        raw = (request.form.get('margin') or '').strip()
        if raw == '':
            # clear override -> back to global margin
            config_col.update_one(
                {'_id': 'service_overrides'},
                {'$unset': {f'overrides.{sid}.margin': ''}})
            try: redis_client.delete('service_overrides_cache')
            except Exception: pass
            audit('service_margin_clear', f'sid={sid}', request.remote_addr)
        else:
            try:
                margin = max(0.0, min(1000.0, float(raw)))
            except Exception:
                return _back('services')
            set_service_override(sid, margin=margin)
            audit('service_margin', f'sid={sid} margin={margin}%',
                  request.remote_addr)
        sq = request.form.get('sq', '')
        return redirect(url_for('index') + (f'?sq={sq}' if sq else '')
                        + '#services')

    @app.route('/coupon_disable/<code>', methods=['POST'])
    def coupon_disable(code):
        if not _admin():
            return redirect(url_for('login'))
        features.coupons_col.update_one(
            {'code': code.upper()},
            {'$set': {'disabled': True, 'expires': datetime.now()}})
        audit('coupon_disable', f'code={code.upper()}', request.remote_addr)
        return _back('coupons')

    @app.route('/coupon_delete/<code>', methods=['POST'])
    def coupon_delete(code):
        if not _admin():
            return redirect(url_for('login'))
        features.coupons_col.delete_one({'code': code.upper()})
        audit('coupon_delete', f'code={code.upper()}', request.remote_addr)
        return _back('coupons')

    @app.route('/user_detail/<int:uid>')
    def user_detail(uid):
        if not _admin():
            return jsonify({'error': 'unauthorized'}), 401
        u = users_col.find_one({'_id': uid})
        if not u:
            return jsonify({'error': 'user not found'}), 404

        def clean(doc):
            return {k: (v.strftime('%Y-%m-%d %H:%M')
                        if isinstance(v, datetime) else str(v)
                        if isinstance(v, ObjectId) else v)
                    for k, v in doc.items()}
        orders = [clean(o) for o in orders_col.find(
            {'$or': [{'uid': uid}, {'uid': str(uid)},
                     {'user_id': uid}, {'user_id': str(uid)}]})
                  .sort('_id', -1).limit(20)]
        deps = [clean(d) for d in deposits_col.find({'uid': uid})
                .sort('date', -1).limit(20)]
        refs = users_col.count_documents({'ref_by': uid})
        return jsonify({'user': clean(u), 'orders': orders,
                        'deposits': deps, 'ref_count': refs})

    @app.route('/broadcast_schedule', methods=['POST'])
    def broadcast_schedule():
        if not _admin():
            return redirect(url_for('login'))
        msg = (request.form.get('msg') or '').strip()
        when_raw = request.form.get('scheduled_for') or ''
        try:
            when = datetime.fromisoformat(when_raw)
        except Exception:
            return _back('broadcasts')
        if not msg or when <= datetime.now():
            return _back('broadcasts')
        log_broadcast(msg, status='scheduled', scheduled_for=when,
                      btn_text=request.form.get('btn_text', ''),
                      btn_url=request.form.get('btn_url', ''),
                      audience=request.form.get('audience', 'all'))
        audit('broadcast_schedule', f'at={when} msg={msg[:120]}',
              request.remote_addr)
        return _back('broadcasts')

    @app.route('/broadcast_cancel/<bid>', methods=['POST'])
    def broadcast_cancel(bid):
        if not _admin():
            return redirect(url_for('login'))
        try:
            broadcasts_col.update_one(
                {'_id': ObjectId(bid), 'status': 'scheduled'},
                {'$set': {'status': 'cancelled'}})
            audit('broadcast_cancel', f'id={bid}', request.remote_addr)
        except Exception:
            pass
        return _back('broadcasts')

    @app.route('/maintenance_toggle', methods=['POST'])
    def maintenance_toggle():
        if not _admin():
            return redirect(url_for('login'))
        on = request.form.get('maintenance') == 'on'
        msg = (request.form.get('maintenance_msg') or
               'Bot is currently upgrading.').strip()[:300]
        config_col.update_one(
            {'_id': 'settings'},
            {'$set': {'maintenance': on, 'maintenance_msg': msg}},
            upsert=True)
        # refresh settings caches like save_settings does
        try:
            fresh = config_col.find_one({'_id': 'settings'}) or {}
            utils.local_settings_cache = fresh
            utils.last_settings_update = time.time()
            redis_client.setex('settings_cache', 60, json.dumps(fresh,
                                                                 default=str))
        except Exception:
            pass
        audit('maintenance_toggle', f'on={on} msg={msg}', request.remote_addr)
        return _back('security')

    @app.route('/backup_download')
    def backup_download():
        if not _admin():
            return redirect(url_for('login'))
        path = features.backup_mongo()
        audit('backup_download', f'file={os.path.basename(path)}',
              request.remote_addr)
        return send_file(os.path.abspath(path), as_attachment=True,
                         download_name=os.path.basename(path),
                         mimetype='application/json')
