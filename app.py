# gevent monkey-patch removed: caused threading KeyError noise with sync gunicorn worker
import os
import time
import random
import threading
import csv
import json
import hashlib
import base64
import hmac
import math
import traceback
import logging
from io import StringIO
from datetime import datetime
_login_attempts = {}
from flask import Flask, request, render_template, redirect, url_for, session, jsonify, Response
import telebot
from bson.objectid import ObjectId
import re

# Import from loader and config
from loader import bot, users_col, orders_col, config_col, tickets_col, vouchers_col, redis_client, logs_col
from config import BOT_TOKEN, ADMIN_ID, ADMIN_PASSWORD, SECRET_KEY

# Import modular handlers
import utils
import features
import admin
import main_router
import admin_panel
import api
from pymongo import ReturnDocument

app = Flask(__name__)
# 🔥 FIX: Aligned SECRET_KEY with config.py to prevent session decoding mismatches
app.secret_key = SECRET_KEY

# 🔥 ADMIN PANEL SECURITY (Cookie Theft Protection)
features.register_routes(app)
admin_panel.register_admin_panel(app)
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Strict'
app.config['SESSION_COOKIE_SECURE'] = True  # Render serves HTTPS
app.config['PERMANENT_SESSION_LIFETIME'] = 60 * 60 * 12
try:
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
except Exception:
    pass

# ==========================================
# 🚀 RENDER HEALTH CHECK (PORT TIMEOUT FIX)
# ==========================================
@app.route('/health')
def health_check():
    """Render uses this to verify if the app is running properly and bind the port."""
    return "OK", 200


@app.route('/health/services')
def health_services():
    """Counts-only sync diagnostic (no credentials, no catalogue dump).

    Compares provider API count vs stored vs searchable, and whether one
    service ID (default 476) exists at each stage.
    """
    sid = request.args.get('sid', '476')
    if not re.fullmatch(r'[A-Za-z0-9_\-]{1,32}', sid or ''):
        sid = '476'
    return jsonify(utils.service_sync_status(sid)), 200

# ==========================================
# 1. WEBHOOK FAST ENGINE (10x Speed & Memory Leak Fixed)
# ==========================================
@app.route(f"/{BOT_TOKEN}", methods=['POST'])
def webhook():
    if request.headers.get('content-type') == 'application/json':
        json_string = request.get_data().decode('utf-8')
        update = telebot.types.Update.de_json(json_string)
        bot.process_new_updates([update])
        return 'OK', 200
    return 'Forbidden', 403


# Auto-set Telegram webhook on startup (once per process)
def _auto_set_webhook():
    try:
        time.sleep(5)
        _url = os.environ.get('RENDER_EXTERNAL_URL', 'https://smmpanel-m7ud.onrender.com')
        _target = f"{_url.rstrip('/')}/{BOT_TOKEN}"
        _info = bot.get_webhook_info()
        if _info.url != _target:
            bot.remove_webhook()
            time.sleep(1)
            ok = bot.set_webhook(url=_target)
            print(f"Webhook auto-set to service URL: {ok}", flush=True)
        else:
            print("Webhook already correct", flush=True)
    except Exception as e:
        print(f"Webhook auto-set failed: {e}", flush=True)

threading.Thread(target=_auto_set_webhook, daemon=True).start()

@app.route('/set_webhook')
def manual_set_webhook():
    if not session.get('admin'):
        return 'Unauthorized', 401
    bot.remove_webhook()
    time.sleep(1)
    RENDER_URL = os.environ.get('RENDER_EXTERNAL_URL', 'https://smmpanel-m7ud.onrender.com')
    success = bot.set_webhook(url=f"{RENDER_URL.rstrip('/')}/{BOT_TOKEN}")
    if success:
        return "<h1>✅ Webhook Connected Successfully!</h1><p>Your Bot is now LIVE and running fast with Redis Cache & Async Workers!</p>"
    else:
        return "<h1>❌ Webhook Connection Failed!</h1><p>Check Render Logs.</p>"

# ==========================================
# 2. CYBER BOX AUTO ENGINE (MongoDB Distributed Lock) - SMART TIME SYNC
# ==========================================
def auto_fake_proof_cron():
    while True:
        try:
            # 45 সেকেন্ড পর পর চেক করবে
            time.sleep(45)
            s = config_col.find_one({"_id": "settings"})
            if not s or not s.get('fake_proof_status', False):
                continue

            proof_channel = s.get('proof_channel', '')
            if not proof_channel:
                continue

            # 🔥 MONGODB LOCK FIX: Duplicate Key Error Prevention
            now = time.time()
            
            config_col.update_one(
                {"_id": "sys_locks"}, 
                {"$setOnInsert": {"fake_proof": 0}}, 
                upsert=True
            )
            
            lock_res = config_col.update_one(
                {"_id": "sys_locks", "$or": [{"fake_proof": {"$lt": now}}, {"fake_proof": {"$exists": False}}]},
                {"$set": {"fake_proof": now + 40}}
            )
            
            if lock_res.modified_count == 0:
                continue 

            # বাংলাদেশ সময় বের করা (Asia/Dhaka is set in loader.py)
            hour = datetime.now().hour
            
            # অ্যাডমিন প্যানেল থেকে সেট করা বেস ফ্রিকোয়েন্সি
            base_dep_freq = s.get('fake_dep_freq', 2)
            base_ord_freq = s.get('fake_ord_freq', 3)

            # 🕒 SMART TIME MULTIPLIER (BD TIME)
            if 0 <= hour < 8:
                # রাত ১২টা থেকে সকাল ৮টা: পোস্ট হওয়ার স্পিড মাত্র ১০% করে দেওয়া হলো (খুব রেয়ারলি পোস্ট হবে)
                dep_freq = base_dep_freq * 0.10
                ord_freq = base_ord_freq * 0.10
            else:
                # সকাল ৮টা থেকে রাত ১২টা: নরমাল স্পিড, তবে মানুষের মতো র‍্যান্ডম ভ্যারিয়েশন থাকবে
                dep_freq = base_dep_freq * random.uniform(0.8, 1.2)
                ord_freq = base_ord_freq * random.uniform(0.8, 1.2)

            # 💰 ORIGINAL FORMAT FAKE DEPOSIT GENERATOR
            if random.random() < (dep_freq / 60): 
                gateways = ["bKash Auto", "Nagad Express", "Binance Pay", "USDT TRC20", "PerfectMoney"]
                method = random.choice(gateways)
                
                is_crypto = any(x in method.lower() for x in ['usdt', 'binance', 'crypto', 'btc', 'pm', 'perfect'])
                
                if is_crypto:
                    amt = round(random.uniform(s.get('fake_deposit_min', 2.5), s.get('fake_deposit_max', 30.0)), 2)
                    display_amt = f"${amt}"
                else:
                    amt = random.choice([50, 100, 150, 200, 300, 500, 1000, 1500, 2000, 5000])
                    curr_sym = "৳" if any(x in method.lower() for x in ['bkash', 'nagad']) else random.choice(["৳", "₹"])
                    display_amt = f"{curr_sym}{amt}"
                
                fake_uid = str(random.randint(1000000, 9999999))
                masked_id = f"***{fake_uid[-4:]}"
                
                # EXACT ORIGINAL FORMAT
                msg = f"```text\n╔══ 💰 𝗡𝗘𝗪 𝗗𝗘𝗣𝗢𝗦𝗜𝗧 ══╗\n║ 👤 𝗜𝗗: {masked_id}\n║ 🏦 𝗠𝗲𝘁𝗵𝗼𝗱: {method}\n║ 💵 𝗔𝗺𝗼𝘂𝗻𝘁: {display_amt}\n║ ✅ 𝗦𝘁𝗮𝘁𝘂𝘀: Approved\n╚════════════════════╝\n```"
                bot.send_message(proof_channel, msg, parse_mode="Markdown")

            # 🛒 ORIGINAL FORMAT FAKE ORDER GENERATOR
            if random.random() < (ord_freq / 60):
                qty = random.choice([500, 1000, 2000, 3000, 5000, 10000, 20000, 50000]) 
                
                cached_services = utils.get_cached_services()
                if cached_services:
                    srv = random.choice(cached_services)
                    base_rate = float(srv.get('rate', 0.5))
                    cost_usd = (base_rate / 1000) * qty * 1.2
                    sid = srv.get('service', str(random.randint(10, 500)))
                else:
                    cost_usd = (random.uniform(s.get('fake_order_min', 0.5), s.get('fake_order_max', 10.0)) / 1000) * qty
                    sid = str(random.randint(10, 500))
                    
                if cost_usd < 0.01: cost_usd = 0.12 
                
                curr_choice = random.choices(["USD", "BDT", "INR"], weights=[30, 50, 20])[0]
                if curr_choice == "USD":
                    display_cost = f"${round(cost_usd, 3)}"
                elif curr_choice == "BDT":
                    display_cost = f"৳{round(cost_usd * 120, 2)}"
                else:
                    display_cost = f"₹{round(cost_usd * 83, 2)}"
                
                fake_uid = str(random.randint(1000000, 9999999))
                masked_id = f"***{fake_uid[-4:]}"
                
                # EXACT ORIGINAL FORMAT
                msg = f"```text\n╔════ 🟢 𝗡𝗘𝗪 𝗢𝗥𝗗𝗘𝗥 ════╗\n║ 👤 𝗜𝗗: {masked_id}\n║ 🚀 𝗦𝗲𝗿𝘃𝗶𝗰𝗲 𝗜𝗗: {sid}\n║ 💵 𝗖𝗼𝘀𝘁: {display_cost}\n╚════════════════════╝\n```"
                bot.send_message(proof_channel, msg, parse_mode="Markdown")

        except Exception as e:
            logging.error(f"Fake Proof Error: {e}")
            pass

threading.Thread(target=auto_fake_proof_cron, daemon=True).start()

# ==========================================
# 3. ADMIN WEB PANEL ROUTES (GOD MODE)
# ==========================================
def get_dashboard_stats():
    # Use utils fast cache
    s = utils.get_settings()
    u_count = users_col.count_documents({})
    bal = sum(u.get('balance', 0) for u in users_col.find())
    sales = sum(u.get('spent', 0) for u in users_col.find())
    profit = sales * (s.get('profit_margin', 20.0) / 100)
    return {"u_count": u_count, "bal": f"${bal:.2f}", "sales": f"${sales:.2f}", "profit": f"${profit:.2f}", "s": s}

@app.route('/')
def index():
    if 'admin' not in session: return redirect(url_for('login'))
    
    try: page = max(1, int(request.args.get('page', 1)))
    except Exception: page = 1
    per_page = 50
    
    # 🔥 FIX: Backend Search Logic Added
    search_query = request.args.get('search', '').strip()
    query = {}
    if search_query:
        if search_query.isdigit():
            query = {"_id": int(search_query)}
        else:
            query = {"name": {"$regex": search_query, "$options": "i"}}
            
    total_users = users_col.count_documents(query)
    total_pages = math.ceil(total_users / per_page) if total_users > 0 else 1
    
    users = list(users_col.find(query).sort("spent", -1).skip((page - 1) * per_page).limit(per_page))
        # প্রতিটি ইউজারের রেফারেল সংখ্যা গণনা করার লজিক
    for u in users:
        u['ref_count'] = users_col.count_documents({"ref_by": u["_id"]})
    stats = get_dashboard_stats()
    orders = list(orders_col.find().sort("_id", -1).limit(100))
    tickets = list(tickets_col.find().sort("_id", -1))
    vouchers = list(vouchers_col.find().sort("_id", -1))
    
    system_logs = list(logs_col.find().sort("date", -1).limit(50))
    
    services = utils.get_cached_services()
    unique_categories = sorted(list(set(str(s.get('category', 'Uncategorized')) for s in services))) if services else []
    
    saved_orders_doc = config_col.find_one({"_id": "service_orders"}) or {}
    saved_service_orders = saved_orders_doc.get("orders", {})
    
    services_json = json.dumps(services)
    saved_service_orders_json = json.dumps(saved_service_orders)

    ctx = admin_panel.panel_context(request)
    orders = ctx.pop('orders', orders)  # order search/filter overrides list
    return render_template('admin.html', **stats, users=users, orders=orders, tickets=tickets, vouchers=vouchers,
                           unique_categories=unique_categories, services_json=services_json, saved_service_orders=saved_service_orders_json,
                           page=page, total_pages=total_pages, system_logs=system_logs, search_query=search_query, **ctx)


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        ip = request.remote_addr
        lock_key = f"login_lock_{ip}"
        
        if redis_client.get(lock_key):
            return render_template('login.html', error="Too many failed attempts! Try again in 5 minutes.")
            
        if ADMIN_PASSWORD and hmac.compare_digest(str(request.form.get('password') or ''), str(ADMIN_PASSWORD)):
            redis_client.delete(f"login_fails_{ip}")
            session.clear()
            session.permanent = True
            if features.ADMIN_2FA:
                if not features.send_admin_otp():
                    return render_template('login.html', error="Could not send Telegram code. Try again.")
                session['admin_pending'] = True
                return redirect(url_for('login_otp'))
            session['admin'] = True
            features.log_admin_login(ip, True)
            return redirect(url_for('index'))
            
        features.log_admin_login(ip, False)
        fails = redis_client.incr(f"login_fails_{ip}")
        redis_client.expire(f"login_fails_{ip}", 300)
        
        if fails >= 5:
            redis_client.setex(lock_key, 300, "locked")
            
        return render_template('login.html', error="Wrong Password!")
    return render_template('login.html')

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))

@app.route('/export_csv')
def export_csv():
    if 'admin' not in session: return redirect(url_for('login'))
    users = list(users_col.find().sort("spent", -1))
    si = StringIO()
    cw = csv.writer(si)
    cw.writerow(['User ID', 'Name', 'Balance ($)', 'Spent ($)', 'Currency', 'Referral Earnings ($)', 'Joined Date', 'Last Active', 'Is Fake User'])
    
    for u in users:
        joined_date = u.get('joined', 'N/A')
        if isinstance(joined_date, datetime): joined_date = joined_date.strftime("%Y-%m-%d %H:%M")
        last_active = u.get('last_active', 'N/A')
        if isinstance(last_active, datetime): last_active = last_active.strftime("%Y-%m-%d %H:%M")
            
        cw.writerow([
            u.get('_id', 'N/A'), str(u.get('name', 'N/A')), round(u.get('balance', 0.0), 3),
            round(u.get('spent', 0.0), 3), u.get('currency', 'USD'), round(u.get('ref_earnings', 0.0), 3),
            joined_date, last_active, "Yes" if u.get('is_fake', False) else "No"
        ])
        
    output = Response(si.getvalue(), mimetype='text/csv')
    output.headers["Content-Disposition"] = f"attachment; filename=nexus_users_{datetime.now().strftime('%Y%m%d')}.csv"
    return output

@app.route('/save_best_choice', methods=['POST'])
def save_best_choice():
    if 'admin' not in session: return redirect(url_for('login'))
    raw_sids = request.form.get('best_choice_sids', '')
    sids = [s.strip() for s in raw_sids.split(',') if s.strip()]
    config_col.update_one({"_id": "settings"}, {"$set": {"best_choice_sids": sids}}, upsert=True)
    utils.update_settings_cache("best_choice_sids", sids)
    return redirect(url_for('index'))

@app.route('/save_service_order', methods=['POST'])
def save_service_order():
    if 'admin' not in session: return jsonify({"status": "error", "msg": "Unauthorized"})
    data = request.json
    cat = data.get('category')
    order = data.get('order')
    if cat and order:
        config_col.update_one({"_id": "service_orders"}, {"$set": {f"orders.{cat}": order}}, upsert=True)
    return jsonify({"status": "success"})

@app.route('/settings', methods=['POST'])
def save_settings():
    if 'admin' not in session: return redirect(url_for('login'))
    
    # 🟢 FIX 1: Fetch existing settings first to prevent overwriting hidden/telegram-configured data
    current_settings = config_col.find_one({"_id": "settings"}) or {}
    _old_flash = (bool(current_settings.get('flash_sale_active')),
                  float(current_settings.get('flash_sale_discount', 0) or 0))

    def _f(v, d=0.0):
        try: return float(v)
        except Exception: return d
    def _i(v, d=0):
        try: return int(float(v))
        except Exception: return d

    # Update with new values from the form
    current_settings.update({
        "profit_margin": _f(request.form.get('profit_margin', 20.0), 20.0),
        "channels": [c.strip() for c in request.form.get('channels', '').split(',') if c.strip()],
        "log_channel": request.form.get('log_channel', ''),
        "maintenance": 'maintenance' in request.form,
        "maintenance_msg": request.form.get('maintenance_msg', 'Bot is upgrading.'),
        "proof_channel": request.form.get('proof_channel', ''),
        "fake_dep_freq": _i(request.form.get('fake_dep_freq', 2), 2),
        "fake_ord_freq": _i(request.form.get('fake_ord_freq', 3), 3),
        "fake_deposit_min": _f(request.form.get('fake_deposit_min', 0.01), 0.01),
        "fake_deposit_max": _f(request.form.get('fake_deposit_max', 20.0), 20.0),
        "fake_order_min": _f(request.form.get('fake_order_min', 0.01), 0.01),
        "fake_order_max": _f(request.form.get('fake_order_max', 10.0), 10.0),
        "fake_proof_status": 'fake_proof_status' in request.form,
        "night_mode": 'night_mode' in request.form,
        "flash_sale_active": 'flash_sale_active' in request.form,
        "flash_sale_discount": _f(request.form.get('flash_sale_discount', 0.0), 0.0),
        "welcome_bonus_active": 'welcome_bonus_active' in request.form,
        "welcome_bonus": _f(request.form.get('welcome_bonus', 0.0), 0.0),
        "ref_bonus": _f(request.form.get('ref_bonus', 0.05), 0.05),
        "dep_commission": _f(request.form.get('dep_commission', 5.0), 5.0),
        "reward_top1": _f(request.form.get('reward_top1', 10.0), 10.0),
        "reward_top2": _f(request.form.get('reward_top2', 5.0), 5.0),
        "reward_top3": _f(request.form.get('reward_top3', 2.0), 2.0),
        
        "cryptomus_merchant": request.form.get('cryptomus_merchant', '').strip(),
        "cryptomus_api": request.form.get('cryptomus_api', '').strip(),
        "cryptomus_active": 'cryptomus_active' in request.form,
        
        "coinpayments_pub": request.form.get('coinpayments_pub', '').strip(),
        "coinpayments_priv": request.form.get('coinpayments_priv', '').strip(),
        "coinpayments_active": 'coinpayments_active' in request.form,
        
        "nowpayments_api": request.form.get('nowpayments_api', '').strip(),
        "nowpayments_ipn": request.form.get('nowpayments_ipn', '').strip(),
        "nowpayments_active": 'nowpayments_active' in request.form,
        
        "payeer_merchant": request.form.get('payeer_merchant', '').strip(),
        "payeer_secret": request.form.get('payeer_secret', '').strip(),
        "payeer_active": 'payeer_active' in request.form,
        
        "monetag_zone": request.form.get('monetag_zone', '').strip(),
        "adsterra_link": request.form.get('adsterra_link', '').strip(),
        "ad_reward_monetag": _f(request.form.get('ad_reward_monetag', 0.005), 0.005),
        "ad_reward_adsterra": _f(request.form.get('ad_reward_adsterra', 0.003), 0.003),
        "ad_cooldown": _i(request.form.get('ad_cooldown', 300), 300),
        "banner_html_top": request.form.get('banner_html_top', ''),
        "banner_html_bottom": request.form.get('banner_html_bottom', ''),
        "stars_rate": _i(request.form.get('stars_rate', 50), 50),
        "stars_active": 'stars_active' in request.form,
    })
    
    # 1. Payment Gateways
    payments = []
    pay_names = request.form.getlist('pay_name[]')
    pay_rates = request.form.getlist('pay_rate[]')
    pay_addrs = request.form.getlist('pay_address[]')
    
    for i in range(len(pay_names)):
        if pay_names[i].strip():
            payments.append({"name": pay_names[i].strip(), "rate": _f(pay_rates[i] if i < len(pay_rates) else 0), "address": pay_addrs[i].strip() if i < len(pay_addrs) else ""})
    current_settings["payments"] = payments

    # 2. Profit Tiers
    profit_tiers = []
    tier_mins = request.form.getlist('tier_min[]')
    tier_maxs = request.form.getlist('tier_max[]')
    tier_margins = request.form.getlist('tier_margin[]')
    
    for i in range(len(tier_mins)):
        if tier_mins[i].strip() and tier_maxs[i].strip() and tier_margins[i].strip():
            profit_tiers.append({
                "min": _f(tier_mins[i]),
                "max": _f(tier_maxs[i]),
                "margin": _f(tier_margins[i])
            })
    if profit_tiers:
        current_settings["profit_tiers"] = profit_tiers

    # 3. External APIs (Hybrid Mode Fix)
    external_apis = []
    ext_urls = request.form.getlist('ext_api_url[]')
    ext_keys = request.form.getlist('ext_api_key[]')
    ext_srvs = request.form.getlist('ext_api_services[]')

    for i in range(len(ext_urls)):
        if ext_urls[i].strip() and ext_keys[i].strip():
            srv_list = [sid.strip() for sid in (ext_srvs[i] if i < len(ext_srvs) else '').split(',') if sid.strip()]
            external_apis.append({
                "url": ext_urls[i].strip(),
                "key": ext_keys[i].strip(),
                "services": srv_list
            })
    current_settings["external_apis"] = external_apis

    # Database Update
    config_col.update_one({"_id": "settings"}, {"$set": current_settings}, upsert=True)
    _new_flash = (bool(current_settings.get('flash_sale_active')),
                  float(current_settings.get('flash_sale_discount', 0) or 0))
    if _new_flash[0] and _new_flash[1] > 0 and _new_flash != _old_flash:
        features.announce_flash_sale(_new_flash[1])
    utils.local_settings_cache = current_settings
    utils.last_settings_update = time.time()
    
    admin_panel.audit('settings_save', f"margin={current_settings.get('profit_margin')} maintenance={current_settings.get('maintenance')}", request.remote_addr)
    try:
        redis_client.setex("settings_cache", 60, json.dumps(current_settings))
        # Clear services cache so external APIs are fetched on the next order request
        redis_client.delete("services_cache")
    except Exception: pass
    
    return redirect(url_for('index'))

@app.route('/edit_user', methods=['POST'])
def edit_user():
    if 'admin' not in session: return redirect(url_for('login'))
    try: uid = int(request.form.get('user_id'))
    except Exception: return redirect(url_for('index'))
    def _f(v, d=0.0):
        try: return float(v)
        except Exception: return d
    bal_action = request.form.get('bal_action')
    bal_val = _f(request.form.get('balance_val', 0))
    spent = _f(request.form.get('spent', 0))
    ref_earn = _f(request.form.get('ref_earnings', 0))
    points = int(_f(request.form.get('points', 0)))
    discount = _f(request.form.get('custom_discount', 0))
    tier = request.form.get('tier_override')
    if tier == 'none': tier = None

    update_query = {"spent": spent, "ref_earnings": ref_earn, "points": points, "custom_discount": discount, "tier_override": tier}
    
    if bal_action == "set":
        update_query["balance"] = bal_val
        users_col.update_one({"_id": uid}, {"$set": update_query})
    elif bal_action == "add":
        users_col.update_one({"_id": uid}, {"$set": update_query, "$inc": {"balance": bal_val}})
    elif bal_action == "sub":
        users_col.update_one({"_id": uid}, {"$set": update_query, "$inc": {"balance": -bal_val}})
        
    utils.clear_cached_user(uid)
    admin_panel.audit('edit_user', f'uid={uid} bal_action={bal_action} bal_val={bal_val}', request.remote_addr)
    return redirect(url_for('index'))

@app.route('/add_fake_user', methods=['POST'])
def add_fake_user():
    if 'admin' not in session: return redirect(url_for('login'))
    fake_id = random.randint(1000000, 9999999)
    name = request.form.get('fake_name')
    spent = float(request.form.get('fake_spent', 0))
    ref = float(request.form.get('fake_ref', 0))
    
    users_col.insert_one({"_id": fake_id, "name": name, "balance": 0.0, "spent": spent, "currency": "USD", "ref_earnings": ref, "points": 0, "is_fake": True, "joined": datetime.now()})
    return redirect(url_for('index'))

@app.route('/remove_fake_users')
def remove_fake_users():
    if 'admin' not in session: return redirect(url_for('login'))
    users_col.delete_many({"is_fake": True})
    return redirect(url_for('index'))

@app.route('/smart_cleanup')
def smart_cleanup():
    if 'admin' not in session: return redirect(url_for('login'))
    
    t_del = tickets_col.delete_many({"status": "closed"}).deleted_count
    o_del = orders_col.delete_many({"status": {"$in": ["canceled", "fail", "refunded"]}}).deleted_count
    
    v_del = 0
    for v in vouchers_col.find():
        if len(v.get('used_by', [])) >= v.get('limit', 1):
            vouchers_col.delete_one({"_id": v["_id"]})
            v_del += 1
            
    try:
        report = f"🧹 **SMART CLEANUP COMPLETE**\n━━━━━━━━━━━━━━━━━━━━\n🗑️ Closed Tickets Deleted: `{t_del}`\n🗑️ Failed/Canceled Orders: `{o_del}`\n🗑️ Used Vouchers Removed: `{v_del}`\n\n✅ Database is now fresh, fast & optimized!"
        bot.send_message(ADMIN_ID, report, parse_mode="Markdown")
    except Exception: pass
    
    return redirect(url_for('index'))

@app.route('/delete_user/<int:uid>')
def delete_user(uid):
    if 'admin' not in session: return redirect(url_for('login'))
    users_col.delete_one({"_id": uid})
    redis_client.delete(f"session_{uid}")
    utils.clear_cached_user(uid)
    return redirect(url_for('index'))

@app.route('/toggle_shadow_ban/<int:uid>')
def toggle_shadow_ban(uid):
    if 'admin' not in session: return redirect(url_for('login'))
    u = users_col.find_one({"_id": uid})
    if u: 
        users_col.update_one({"_id": uid}, {"$set": {"shadow_banned": not u.get('shadow_banned', False)}})
        utils.clear_cached_user(uid)
    return redirect(url_for('index'))

@app.route('/ban_user/<int:uid>')
def ban_user(uid):
    if 'admin' not in session: return redirect(url_for('login'))
    users_col.update_one({"_id": uid}, {"$set": {"banned": True}})
    utils.clear_cached_user(uid)
    admin_panel.audit('ban_user', f'uid={uid}', request.remote_addr)
    return redirect(url_for('index'))

@app.route('/unban_user/<int:uid>')
def unban_user(uid):
    if 'admin' not in session: return redirect(url_for('login'))
    users_col.update_one({"_id": uid}, {"$set": {"banned": False}})
    utils.clear_cached_user(uid)
    admin_panel.audit('unban_user', f'uid={uid}', request.remote_addr)
    return redirect(url_for('index'))

@app.route('/distribute_rewards')
def distribute_rewards():
    if 'admin' not in session: return redirect(url_for('login'))
    s = config_col.find_one({"_id": "settings"}) or {}
    r1, r2, r3 = s.get('reward_top1', 10.0), s.get('reward_top2', 5.0), s.get('reward_top3', 2.0)
    
    top_spenders = list(users_col.find({"spent": {"$gt": 0}}).sort("spent", -1).limit(3))
    rewards = [r1, r2, r3]
    for i, u in enumerate(top_spenders):
        if not u.get('is_fake'):
            users_col.update_one({"_id": u["_id"]}, {"$inc": {"balance": rewards[i]}})
            utils.clear_cached_user(u["_id"]) 
            try: bot.send_message(u["_id"], f"🎉 **CONGRATULATIONS!**\nYou ranked #{i+1} Top Spender! Reward `${rewards[i]}` added.", parse_mode="Markdown")
            except Exception: pass
        
    top_refs = list(users_col.find({"ref_earnings": {"$gt": 0}}).sort("ref_earnings", -1).limit(3))
    for i, u in enumerate(top_refs):
        if not u.get('is_fake'):
            users_col.update_one({"_id": u["_id"]}, {"$inc": {"balance": rewards[i]}})
            utils.clear_cached_user(u["_id"])
            try: bot.send_message(u["_id"], f"🎉 **CONGRATULATIONS!**\nYou ranked #{i+1} Top Affiliate! Reward `${rewards[i]}` added.", parse_mode="Markdown")
            except Exception: pass
        
    return redirect(url_for('index'))

@app.route('/reset_monthly')
def reset_monthly():
    if 'admin' not in session: return redirect(url_for('login'))
    users_col.update_many({}, {"$set": {"spent": 0.0, "ref_earnings": 0.0}})
    return redirect(url_for('index'))

def _deposit_link_authorised(uid, tid, action):
    """The HMAC token the bot put in the Telegram link is ALWAYS required.

    No session-only shortcut: these are GET links, so a logged-in admin
    browser could otherwise be tricked into approving a deposit by
    visiting an attacker-supplied URL (CSRF). Deciding from the panel
    itself uses the POST /deposit_decide route instead."""
    return utils.verify_deposit_action_token(
        uid, tid, action, request.args.get('t', ''))


@app.route('/approve_dep/<int:uid>/<amt>/<tid>')
def approve_dep(uid, amt, tid):
    # Amount always comes from the pending deposit record, never the URL,
    # and the link must be admin-session or bot-signed. (Previously any
    # user could approve their own deposit by opening this URL.)
    if not _deposit_link_authorised(uid, tid, 'approve'):
        return "⛔ Unauthorized. Open this link from the admin Telegram message.", 403
    if admin_panel.decide_deposit_by_trx(uid, tid, 'approve'):
        admin_panel.audit('deposit_approve_telegram', f'uid={uid} trx={tid}', request.remote_addr)
        return "✅ Deposit Approved and user notified. You can close this window."
    return "⚠️ Not approved: no pending deposit for this TrxID, already decided, or TrxID already credited. Check the admin panel.", 404


@app.route('/reject_dep/<int:uid>/<tid>')
def reject_dep(uid, tid):
    if not _deposit_link_authorised(uid, tid, 'reject'):
        return "⛔ Unauthorized. Open this link from the admin Telegram message.", 403
    if admin_panel.decide_deposit_by_trx(uid, tid, 'reject'):
        admin_panel.audit('deposit_reject_telegram', f'uid={uid} trx={tid}', request.remote_addr)
        return "❌ Deposit Rejected. User notified."
    return "⚠️ Not rejected: no pending deposit for this TrxID (already decided?).", 404


@app.route('/send_broadcast', methods=['POST'])
def send_bc():
    if 'admin' not in session: return redirect(url_for('login'))
    msg = request.form.get('msg')
    admin_panel.audit('broadcast', f'msg={str(msg)[:120]}', request.remote_addr)
    threading.Thread(target=bc_task, args=(msg,), daemon=True).start()
    return redirect(url_for('index'))

def bc_task(msg):
    sent = admin_panel.send_broadcast_now(msg)
    admin_panel.log_broadcast(msg, recipients=sent)

@app.route('/smart_cast', methods=['POST'])
def smart_cast():
    if 'admin' not in session: return redirect(url_for('login'))
    msg = request.form.get('msg')
    admin_panel.audit('broadcast_vip', f'msg={str(msg)[:120]}', request.remote_addr)
    threading.Thread(target=smart_bc_task, args=(msg,), daemon=True).start()
    return redirect(url_for('index'))

def smart_bc_task(msg):
    sent = admin_panel.send_broadcast_now(msg, audience='spenders')
    admin_panel.log_broadcast(msg, recipients=sent, audience='spenders')

@app.route('/create_voucher', methods=['POST'])
def create_voucher():
    if 'admin' not in session: return redirect(url_for('login'))
    code = (request.form.get('code') or '').strip().upper()
    if not code: return redirect(url_for('index'))
    try: amt = float(request.form.get('amount', 0))
    except Exception: amt = 0.0
    try: limit = int(float(request.form.get('limit', 1)))
    except Exception: limit = 1
    vouchers_col.insert_one({"code": code, "amount": amt, "limit": limit, "used_by": []})
    admin_panel.audit('voucher_create', f'code={code} amt={amt} limit={limit}', request.remote_addr)
    features.announce(f'🎟️ **NEW VOUCHER!**\nRedeem code `{code}` in the bot '
                      f'for **${amt:.2f}** balance. Limited quantity!')
    return redirect(url_for('index'))

@app.route('/reply_ticket', methods=['POST'])
def reply_ticket():
    if 'admin' not in session: return redirect(url_for('login'))
    tid = request.form.get('ticket_id')
    uid = int(request.form.get('uid'))
    msg = request.form.get('reply_msg')
    tickets_col.update_one({"_id": ObjectId(tid)}, {"$set": {"status": "closed", "reply": msg}})
    try: bot.send_message(uid, f"🎧 **TICKET UPDATE**\nAdmin Replied: {msg}", parse_mode="Markdown")
    except Exception: pass
    return redirect(url_for('index'))

@app.route('/delete_ticket/<tid>')
def delete_ticket(tid):
    if 'admin' not in session: return redirect(url_for('login'))
    tickets_col.delete_one({"_id": ObjectId(tid)})
    return redirect(url_for('index'))

@app.route('/delete_order/<oid>')
def delete_order(oid):
    if 'admin' not in session: return redirect(url_for('login'))
    try: oid_val = int(oid)
    except Exception: oid_val = oid
    orders_col.delete_one({"oid": oid_val})
    return redirect(url_for('index'))

@app.route('/override_order/<int:oid>/<status>')
def override_order(oid, status):
    if 'admin' not in session: return redirect(url_for('login'))
    orders_col.update_one({"oid": oid}, {"$set": {"status": status}})
    return redirect(url_for('index'))
    
@app.route('/refund_order/<int:oid>')
def refund_order(oid):
    if 'admin' not in session: return redirect(url_for('login'))
    o = admin_panel.refund_order_atomic(oid)
    if o:
        admin_panel.audit('order_refund', f"oid={oid} uid={o['uid']} cost={o.get('cost')}", request.remote_addr)
        try: bot.send_message(o['uid'], f"💰 **ORDER REFUNDED!**\nOrder `{oid}` was refunded. `${o.get('_refund_amount', o['cost'])}` returned to your wallet.", parse_mode="Markdown")
        except Exception: pass
    return redirect(url_for('index'))

@app.route('/clear_logs')
def clear_logs():
    if 'admin' not in session: return redirect(url_for('login'))
    logs_col.delete_many({})
    return redirect(url_for('index'))


# ==========================================
# 🔥 ADDED: REDIS ACTION ROUTES (FIX FOR PRO TOOLS 404)
# ==========================================
@app.route('/redis_action/<action>')
def redis_action(action):
    if 'admin' not in session: return redirect(url_for('login'))
    
    msg = ""
    try:
        if action == 'clear_cache':
            # Clear all cached API and user data
            keys = redis_client.keys("*cache*")
            if keys: redis_client.delete(*keys)
            msg = "✅ Redis Cache Cleared Successfully! The bot will fetch fresh API data."
            
        elif action == 'release_locks':
            # Release cron job and background process locks
            keys = redis_client.keys("*lock*")
            if keys: redis_client.delete(*keys)
            msg = "🔓 All Background Locks Released! Stuck tasks will resume now."
            
        elif action == 'reset_spam':
            # Clear Anti-spam blocks
            keys = redis_client.keys("spam_*") + redis_client.keys("blocked_*")
            if keys: redis_client.delete(*keys)
            msg = "🛡️ Anti-Spam Blocks Reset! All users can use the bot normally."
            
        elif action == 'clear_sessions':
            # Clear user current state/sessions in telegram bot
            keys = redis_client.keys("session_*")
            if keys: redis_client.delete(*keys)
            msg = "🚪 All Active Bot Sessions Cleared! Users will be sent back to main menu."
            
        else:
            msg = "❌ Invalid Redis Action!"
            
        # Send confirmation to admin telegram
        bot.send_message(ADMIN_ID, f"🛠 **PRO TOOL EXECUTED**\n━━━━━━━━━━━━━━━━━━━━\n**Action:** `{action}`\n**Status:** {msg}", parse_mode="Markdown")
        
    except Exception as e:
        logging.error(f"Redis Action Error ({action}): {e}")
        try: bot.send_message(ADMIN_ID, f"❌ **Redis Error:** `{e}`", parse_mode="Markdown")
        except Exception: pass
        
    return redirect(url_for('index'))


# ==========================================
# 8. LOCAL AUTO PAYMENT WEBHOOK API (For MacroDroid)
# ==========================================
@app.route('/api/add_transaction', methods=['POST'])
def add_transaction():
    # 🔥 FIX: Crash protection added by checking if request.json is actually present
    secret = request.args.get('secret') or (request.json.get('secret') if request.is_json and request.json else None)
    
    auto_pay_secret = os.environ.get('AUTO_PAY_SECRET', '')
    
    if not auto_pay_secret or not secret or not hmac.compare_digest(str(secret), str(auto_pay_secret)):
        return jsonify({"status": "error", "msg": "Wrong Secret Key!"}), 403

    sms_text = request.args.get('sms') or (request.json.get('sms') if request.is_json and request.json else "")

    if not sms_text:
        return jsonify({"status": "error", "msg": "No SMS text provided"}), 400

    try:
        # 🔥 Ultra-Flexible Regex for bKash/Nagad/Rocket/Upay SMS
        # Catches: TrxID, TxnID, Txn Id, Trx ID, Txn, Trans ID, etc.
        trx_match = re.search(r'(?i)(?:TrxID|TxnID|Txn\s*Id|Trx\s*ID|Trx|Txn|Trans\s*ID|ID)\s*[:\-\.]?\s*([A-Z0-9]{7,15})', sms_text)
        
        # Catches: Tk 50, Tk. 50.00, Tk50, Amount: 50, Amount: Tk 50.00
        # Retrieves the *first* matched amount (which is almost always the received amount, not the fee/balance)
        amt_match = re.search(r'(?i)(?:Tk[\s\.]*|Amount[\s:]*(?:Tk[\s\.]*)?|Received[\s:]*(?:Tk[\s\.]*)?)([\d,]+(?:\.\d{1,2})?)', sms_text)
        
        if trx_match and amt_match:
            trx = trx_match.group(1).upper()
            amt = float(amt_match.group(1).replace(',', ''))
            
            if config_col.find_one({"_id": "transactions", "valid_list.trx": trx}):
                return jsonify({"status": "duplicate", "msg": f"Trx {trx} already recorded"})
            config_col.update_one(
                {"_id": "transactions"},
                {"$push": {"valid_list": {"trx": trx, "amt": amt, "status": "unused"}}},
                upsert=True
            )
            return jsonify({"status": "success", "msg": f"Auto Added: Trx {trx}, Amt {amt}"})
        else:
            # 🔥 FIX: Added Admin Alert for Unrecognized SMS Formats
            try:
                bot.send_message(ADMIN_ID, f"⚠️ **Unrecognized SMS Received:**\n`{sms_text}`\n_Could not extract TrxID or Amount. Check your local payment app format._", parse_mode="Markdown")
            except Exception: pass
            
            return jsonify({"status": "ignored", "msg": "TrxID or Amount not found in SMS"}), 200
            
    except Exception as e:
        logging.error(f"Local Auto Pay Error: {e}")
        logs_col.insert_one({"error": str(traceback.format_exc()), "source": "Local Auto Pay", "date": datetime.now()})
        return jsonify({"status": "error", "msg": "Internal error"}), 500


# ==========================================
# 🔥 9. NEW: SMM PANEL WEBHOOK (Instant Status Sync)
# ==========================================
@app.route('/smm_webhook', methods=['POST'])
def smm_webhook():
    """Order status webhook. The caller's claimed status is NEVER trusted:
    the real status/remains are fetched from the provider API, so a forged
    POST cannot cancel/refund an order. Transitions are atomic and a
    terminal order can never be refunded twice."""
    try:
        data = request.json if request.is_json else request.form
        if not data:
            return "No Data", 400
        order_id = data.get('order') or data.get('id')
        if not order_id:
            return "OK", 200
        try:
            oid_val = int(order_id)
        except Exception:
            oid_val = order_id
        o = orders_col.find_one({"oid": oid_val})
        if not o or o.get('is_shadow'):
            return "OK", 200
        # Verify with provider; ignore caller-supplied status/remains.
        res = api.check_order_status(oid_val)
        if not isinstance(res, dict) or not res.get('status'):
            return "OK", 200
        new_status = str(res['status']).strip().lower()
        new_status = {'cancelled': 'canceled',
                      'failed': 'fail'}.get(new_status, new_status)
        try:
            remains = float(res.get('remains', 0) or 0)
        except Exception:
            remains = 0.0
        # Subscription orders: remains is against posts*qty (qty_total).
        qty = float(o.get('qty_total') or o.get('qty', 0) or 0)
        remains = max(0.0, min(remains, qty)) if qty > 0 else 0.0
        old_status = str(o.get('status', 'pending')).strip().lower()
        old_status = {'cancelled': 'canceled',
                      'failed': 'fail'}.get(old_status, old_status)
        if old_status == new_status:
            # Persist fresh remains even when the status is unchanged.
            orders_col.update_one({"_id": o["_id"]},
                                  {"$set": {"remains": remains}})
            return "OK", 200
        if old_status in ('canceled', 'refunded', 'fail', 'completed', 'partial'):
            return "OK", 200  # terminal: never resurrect / re-refund
        cost = float(o.get('cost', 0) or 0)
        already_refunded = float(o.get('refunded_amount', 0) or 0)
        refund_due = 0.0
        if new_status in ('canceled', 'refunded', 'fail'):
            refund_due = max(0.0, cost - already_refunded)
        elif new_status == 'partial' and remains > 0 and qty > 0:
            refund_due = max(0.0, min(cost - already_refunded,
                                      (remains / qty) * cost))
        # Atomic transition guarded on the status we read; refunded_amount
        # is tracked in the same update so no path can refund twice.
        o2 = orders_col.find_one_and_update(
            {"_id": o["_id"], "status": o.get('status')},
            {"$set": {"status": new_status, "remains": remains},
             "$inc": {"refunded_amount": refund_due}},
            return_document=ReturnDocument.AFTER)
        if not o2:
            return "OK", 200
        o = o2
        st_emoji = {"completed": "✅", "canceled": "❌", "refunded": "❌",
                    "fail": "❌", "partial": "⚠️"}.get(new_status, "🔄")
        try:
            msg = f"🔔 **ORDER UPDATE!**\n━━━━━━━━━━━━━━━━━━━━\n🆔 Order ID: `{o['oid']}`\n🔗 Link: {str(o.get('link', 'N/A'))[:25]}...\n📦 Status: {st_emoji} **{new_status.upper()}**"
            bot.send_message(o['uid'], msg, parse_mode="Markdown")
        except Exception:
            pass
        u = utils.get_cached_user(o['uid'])
        curr = u.get("currency", "BDT") if u else "BDT"
        if refund_due > 0:
            users_col.update_one({"_id": o['uid']},
                                 {"$inc": {"balance": refund_due,
                                           "spent": -refund_due}})
            utils.clear_cached_user(o['uid'])
            try:
                if new_status == "partial":
                    bot.send_message(o['uid'], f"⚠️ **PARTIAL REFUND!**\nOrder `{o['oid']}` was partially completed. `{utils.fmt_curr(refund_due, curr)}` refunded for {int(remains)} remaining quantity.", parse_mode="Markdown")
                else:
                    bot.send_message(o['uid'], f"💰 **ORDER CANCELLED!**\nOrder `{o['oid']}` failed or canceled. `{utils.fmt_curr(refund_due, curr)}` has been added back to your balance.", parse_mode="Markdown")
            except Exception:
                pass
        return "OK", 200
    except Exception as e:
        logging.error(f"SMM Webhook Error: {e}")
        return "Error", 500


# ==========================================
# 10. GLOBAL CRYPTO PAYMENT WEBHOOKS
# ==========================================
def _credit_gateway_deposit(gateway, trx, uid, amt):
    """Atomically dedupe + credit a gateway IPN. False = duplicate.

    The gateway-prefixed TrxID is claimed in used_trx (unique index,
    fail-closed) BEFORE crediting, replacing the old check-then-push on
    valid_list which two concurrent IPNs could both pass. The valid_list
    push is kept afterwards purely as the admin-panel record."""
    if not trx or amt <= 0:
        return False
    if not features.claim_trx(f"{gateway}:{trx}", uid, gateway,
                              fail_closed=True):
        return False
    config_col.update_one(
        {"_id": "transactions"},
        {"$push": {"valid_list": {"trx": trx, "amt": amt,
                                  "status": "used", "user": uid}}},
        upsert=True)
    users_col.update_one({"_id": uid}, {"$inc": {"balance": amt}})
    utils.clear_cached_user(uid)
    return True


@app.route('/cryptomus_webhook', methods=['POST'])
def cryptomus_webhook():
    """Cryptomus Auto-Payment IPN Listener"""
    try:
        raw_data = request.get_data()
        if not raw_data: return "No data", 400
        
        try: dict_data = json.loads(raw_data)
        except Exception: return "Invalid JSON", 400
        
        s = utils.get_settings()
        if not s.get('cryptomus_active'):
            return "Cryptomus disabled", 403
        api_key = s.get('cryptomus_api', '')
        if not api_key: return "Cryptomus not configured", 400
        
        sign = dict_data.get('sign')
        if not sign: return "No signature", 400
        
        dict_data.pop('sign', None)
        
        # Cryptomus Strict Hash Validation
        encoded_data = base64.b64encode(json.dumps(dict_data, separators=(',', ':'), ensure_ascii=False).encode('utf-8')).decode('utf-8')
        expected_sign = hashlib.md5((encoded_data + api_key).encode('utf-8')).hexdigest()
        
        if not hmac.compare_digest(str(sign), expected_sign):
            return "Invalid signature", 400
        
        if dict_data.get('status') in ['paid', 'paid_over']:
            if str(dict_data.get('currency', '')).upper() != 'USD':
                return "Invalid currency", 400
            uid = int(str(dict_data.get('order_id', '0')).split('_')[0])
            amt = float(dict_data.get('amount'))
            trx = dict_data.get('uuid')
            if not _credit_gateway_deposit('cryptomus', trx, uid, amt):
                return "Already processed", 200

            try: bot.send_message(uid, f"✅ **CRYPTOMUS DEPOSIT SUCCESS!**\nAmount: `${amt}` added to your wallet.", parse_mode="Markdown")
            except Exception: pass
            
            # 🔥 NEW: Admin Notification for Cryptomus Deposit
            try: bot.send_message(ADMIN_ID, f"🔔 **CRYPTO DEPOSIT:** User `{uid}` added `${amt}` via Cryptomus!", parse_mode="Markdown")
            except Exception: pass
            
        return "OK", 200
    except Exception as e:
        logging.error(f"Cryptomus Webhook Error: {e}")
        logs_col.insert_one({"error": str(traceback.format_exc()), "source": "Cryptomus", "date": datetime.now()})
        return "Error", 500

@app.route('/coinpayments_ipn', methods=['POST'])
def coinpayments_ipn():
    """CoinPayments Auto-Payment IPN Listener"""
    try:
        s = utils.get_settings()
        if not s.get('coinpayments_active'):
            return "CoinPayments disabled", 403
        ipn_secret = s.get('coinpayments_priv', '')
        if not ipn_secret: return "CoinPayments not configured", 400
        
        hmac_header = request.headers.get('HMAC')
        if not hmac_header: return "No HMAC signature", 400
        
        request_data = request.get_data()
        calculated_hmac = hmac.new(ipn_secret.encode('utf-8'), request_data, hashlib.sha512).hexdigest()
        
        if not hmac.compare_digest(str(hmac_header), calculated_hmac):
            return "Invalid HMAC", 400
        
        status = int(request.form.get('status', -1))
        if status >= 100 or status == 2:
            if str(request.form.get('currency1', '')).upper() != 'USD':
                return "Invalid currency", 400
            uid = int(request.form.get('custom', 0))
            amt = float(request.form.get('amount1', 0))
            trx = request.form.get('txn_id')
            if not _credit_gateway_deposit('coinpayments', trx, uid, amt):
                return "Already processed", 200

            try: bot.send_message(uid, f"✅ **COINPAYMENTS DEPOSIT SUCCESS!**\nAmount: `${amt}` added to your wallet.", parse_mode="Markdown")
            except Exception: pass
            
            # 🔥 NEW: Admin Notification for CoinPayments Deposit
            try: bot.send_message(ADMIN_ID, f"🔔 **CRYPTO DEPOSIT:** User `{uid}` added `${amt}` via CoinPayments!", parse_mode="Markdown")
            except Exception: pass
            
        return "OK", 200
    except Exception as e:
        logging.error(f"CoinPayments Webhook Error: {e}")
        logs_col.insert_one({"error": str(traceback.format_exc()), "source": "CoinPayments", "date": datetime.now()})
        return "Error", 500

@app.route('/nowpayments_ipn', methods=['POST'])
def nowpayments_ipn():
    """NowPayments Auto-Payment IPN Listener"""
    try:
        s = utils.get_settings()
        if not s.get('nowpayments_active'):
            return "NowPayments disabled", 403
        ipn_secret = s.get('nowpayments_ipn', '')
        if not ipn_secret: return "NowPayments IPN not configured", 400
        
        sig = request.headers.get('x-nowpayments-sig')
        if not sig: return "No signature", 400
        
        request_data = request.get_data()
        hmac_obj = hmac.new(ipn_secret.encode('utf-8'), request_data, hashlib.sha512)
        if not hmac.compare_digest(hmac_obj.hexdigest(), str(sig)):
            return "Invalid signature", 400
        
        data = request.json or {}
        if data.get('payment_status') == 'finished':
            if str(data.get('price_currency', '')).lower() != 'usd':
                return "Invalid currency", 400
            order_id = data.get('order_id')
            uid = int(str(order_id).split('_')[0])
            amt = float(data.get('price_amount'))
            trx = str(data.get('payment_id'))
            if not _credit_gateway_deposit('nowpayments', trx, uid, amt):
                return "Already processed", 200

            try: bot.send_message(uid, f"✅ **NOWPAYMENTS DEPOSIT SUCCESS!**\nAmount: `${amt}` added to your wallet.", parse_mode="Markdown")
            except Exception: pass
            
            # 🔥 NEW: Admin Notification for NowPayments Deposit
            try: bot.send_message(ADMIN_ID, f"🔔 **CRYPTO DEPOSIT:** User `{uid}` added `${amt}` via NowPayments!", parse_mode="Markdown")
            except Exception: pass
            
        return "OK", 200
    except Exception as e:
        logging.error(f"NowPayments Webhook Error: {e}")
        logs_col.insert_one({"error": str(traceback.format_exc()), "source": "NowPayments", "date": datetime.now()})
        return "Error", 500

@app.route('/payeer_ipn', methods=['POST'])
def payeer_ipn():
    """Payeer Auto-Payment IPN Listener"""
    try:
        s = utils.get_settings()
        if not s.get('payeer_active'):
            return "Payeer disabled", 403
        secret = s.get('payeer_secret', '')
        if not secret: return "Payeer not configured", 400
        
        if request.form.get('m_operation_id') and request.form.get('m_sign'):
            arHash = [
                request.form.get('m_operation_id'),
                request.form.get('m_operation_ps'),
                request.form.get('m_operation_date'),
                request.form.get('m_operation_pay_date'),
                request.form.get('m_shop'),
                request.form.get('m_orderid'),
                request.form.get('m_amount'),
                request.form.get('m_curr'),
                request.form.get('m_desc'),
                request.form.get('m_status'),
                secret
            ]
            sign_hash = hashlib.sha256(':'.join(arHash).encode('utf-8')).hexdigest().upper()
            
            if hmac.compare_digest(str(request.form.get('m_sign')), sign_hash) \
                    and request.form.get('m_status') == 'success':
                if str(request.form.get('m_curr', '')).upper() != 'USD':
                    return "error", 400
                order_id = request.form.get('m_orderid')
                
                # 🔥 Fix: Payeer User ID Extraction using Split instead of -3 index for better safety
                uid = int(str(order_id).split('_')[0]) 
                
                amt = float(request.form.get('m_amount'))
                trx = request.form.get('m_operation_id')
                if not _credit_gateway_deposit('payeer', trx, uid, amt):
                    return "success", 200  # duplicate IPN: already credited

                try: bot.send_message(uid, f"✅ **PAYEER DEPOSIT SUCCESS!**\nAmount: `${amt}` added to your wallet.", parse_mode="Markdown")
                except Exception: pass
                
                # 🔥 NEW: Admin Notification for Payeer Deposit
                try: bot.send_message(ADMIN_ID, f"🔔 **CRYPTO DEPOSIT:** User `{uid}` added `${amt}` via Payeer!", parse_mode="Markdown")
                except Exception: pass
                
                return "success", 200
        return "error", 400
    except Exception as e:
        logging.error(f"Payeer Webhook Error: {e}")
        logs_col.insert_one({"error": str(traceback.format_exc()), "source": "Payeer", "date": datetime.now()})
        return "Error", 500

if __name__ == '__main__':
    # Render assigns dynamic port on runtime
    port = int(os.environ.get('PORT', 10000))
    app.run(host='0.0.0.0', port=port)
