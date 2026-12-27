import sys
import io
import math
import time
import os
import threading
import re
import random
import json
import urllib.parse
import hashlib
import base64
import requests
import hmac
import logging
import traceback
from datetime import datetime, timedelta
from bson import json_util
from pymongo import ReturnDocument # 🔥 NEW: For MongoDB Atomic Lock

# ASCII Encoding Fix for Server Logs
if sys.stdout.encoding != 'utf-8':
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8')

from telebot import types
from loader import bot, users_col, orders_col, config_col, tickets_col, vouchers_col, redis_client, logs_col
from config import *
import api

def update_spy(uid, action_text):
    pass

# ==========================================
# 🔥 GLOBAL CACHE VARIABLES (To save Redis limits)
# ==========================================
local_settings_cache = None
last_settings_update = 0

# ==========================================
# 0. SECURITY: MARKDOWN ESCAPE ENGINE
# ==========================================
def escape_md(text):
    """টেলিগ্রামের Legacy Markdown পার্স এরর ঠেকানোর জন্য স্পেশাল ক্যারেক্টার এস্কেপ করা"""
    if not text: return ""
    text = str(text)
    # 🔥 FIX: Added '_' to prevent Telegram Markdown formatting crashes
    escape_chars = ['*', '_', '`', '['] 
    for char in escape_chars:
        text = text.replace(char, f"\\{char}")
    return text

# ==========================================
# 1. CURRENCY ENGINE & FAST SETTINGS CACHE
# ==========================================
BASE_URL = os.environ.get('RENDER_EXTERNAL_URL', 'https://smm-panel-g8ab.onrender.com')

def get_currency_rates():
    try:
        cached = redis_client.get("currency_rates")
        if cached:
            rates = json.loads(cached)
            if isinstance(rates, dict) and rates:
                return rates
    except Exception as e:
        logging.warning(f"get_currency_rates redis error: {e}")
    return {"BDT": 120, "INR": 83, "USD": 1}

def fmt_curr(usd_amount, curr_code="BDT"):
    rates = get_currency_rates()
    rate = rates.get(curr_code, 120)
    sym = {"BDT": "৳", "INR": "₹", "USD": "$"}.get(curr_code, "৳")
    val = float(usd_amount) * rate
    
    if curr_code == "USD":
        return f"{sym}{val:.3f}"
    else:
        # No decimal if it's a whole number for local currencies
        formatted_val = int(val) if val.is_integer() else round(val, 2)
        return f"{sym}{formatted_val}"

def get_settings():
    global local_settings_cache, last_settings_update
    now = time.time()
    
    # 1. Check local memory first (Zero Cost & Ultra Fast)
    if local_settings_cache and (now - last_settings_update < 60):
        return local_settings_cache
        
    # 2. Check Redis
    try:
        cached = redis_client.get("settings_cache")
        if cached:
            local_settings_cache = json.loads(cached)
            last_settings_update = now
            return local_settings_cache
    except Exception:
        pass
        
    # 3. Check Database
    s = config_col.find_one({"_id": "settings"})
    if not s:
        s = {
            "_id": "settings", "channels": [], "profit_margin": 20.0, 
            "maintenance": False, "maintenance_msg": "Bot is currently upgrading.", 
            "payments": [], "ref_bonus": 0.05, "dep_commission": 5.0, 
            "welcome_bonus_active": False, "welcome_bonus": 0.0, 
            "flash_sale_active": False, "flash_sale_discount": 0.0, 
            "reward_top1": 10.0, "reward_top2": 5.0, "reward_top3": 2.0, 
            "best_choice_sids": [], "points_per_usd": 100, "points_to_usd_rate": 1000,
            "proof_channel": "", "profit_tiers": [], "external_apis": [],
            "cryptomus_merchant": "", "cryptomus_api": "", "coinpayments_pub": "", "coinpayments_priv": "",
            "cryptomus_active": False, "coinpayments_active": False,
            "nowpayments_api": "", "nowpayments_ipn": "", "nowpayments_active": False,
            "payeer_merchant": "", "payeer_secret": "", "payeer_active": False,
            "stars_rate": 50, "stars_active": False
        }
        config_col.insert_one(s)
        
    local_settings_cache = s
    last_settings_update = now
    try: redis_client.setex("settings_cache", 60, json.dumps(s)) 
    except Exception: pass
    return s

def update_settings_cache(key, value):
    global local_settings_cache, last_settings_update
    s = get_settings()
    s[key] = value
    local_settings_cache = s # Update local memory instantly
    last_settings_update = time.time() # 🔥 FIX: Update the timestamp
    try: redis_client.setex("settings_cache", 60, json.dumps(s))
    except Exception: pass

def get_cached_user(uid):
    try:
        cached = redis_client.get(f"user_cache_{uid}")
        if cached:
            return json.loads(cached, object_hook=json_util.object_hook)
    except Exception:
        pass
    
    user = users_col.find_one({"_id": uid})
    if user:
        try: redis_client.setex(f"user_cache_{uid}", 300, json.dumps(user, default=json_util.default)) 
        except Exception: pass
    return user

def clear_cached_user(uid):
    try: redis_client.delete(f"user_cache_{uid}")
    except Exception: pass

def check_spam(uid):
    if str(uid) == str(ADMIN_ID): return False 
    try:
        if redis_client.get(f"blocked_{uid}"): return True
        key = f"spam_{uid}"
        reqs = redis_client.incr(key)
        if reqs == 1: redis_client.expire(key, 3) 
        if reqs > 5:
            redis_client.setex(f"blocked_{uid}", 300, "1") 
            try: bot.send_message(uid, "🛡 **ANTI-SPAM ACTIVATED!**\nYou are clicking too fast. Please wait 5 minutes.", parse_mode="Markdown")
            except Exception: pass
            return True
    except Exception:
        pass
    return False

def check_maintenance(chat_id):
    s = get_settings()
    if s.get('maintenance', False) and str(chat_id) != str(ADMIN_ID):
        msg = escape_md(s.get('maintenance_msg', "Bot is currently upgrading."))
        bot.send_message(chat_id, f"🚧 **SYSTEM MAINTENANCE**\n━━━━━━━━━━━━━━━━━━━━\n{msg}", parse_mode="Markdown")
        return True
    return False

# ==========================================
# 2. PRO-LEVEL CACHE, SYNC & HYBRID WORKERS
# ==========================================
def auto_sync_services_cron():
    """Hybrid Sync: main provider + Custom External APIs"""
    while True:
        try:
            if not redis_client.set("lock_sync_services_running", "locked", nx=True, ex=3600):
                time.sleep(60)
                continue
        except Exception:
            time.sleep(60)
            continue
            
        try:
            logging.info("🔄 Syncing services from Main API...")
            main_res = api.get_services()
            
            if main_res and isinstance(main_res, list) and len(main_res) > 0: 
                combined_res = main_res.copy()
                s = get_settings()
                ext_apis = s.get("external_apis", [])
                
                for i, ext in enumerate(ext_apis):
                    ext_url = ext.get('url')
                    ext_key = ext.get('key')
                    target_sids = [str(sid).strip() for sid in ext.get('services', []) if str(sid).strip()]
                    
                    if ext_url and ext_key and target_sids:
                        logging.info(f"🔄 Syncing external API {i}...")
                        try:
                            ext_data = api.get_external_services(ext_url, ext_key)
                            if ext_data and isinstance(ext_data, list):
                                for srv in ext_data:
                                    original_id = str(srv.get('service'))
                                    if original_id in target_sids:
                                        new_srv = srv.copy()
                                        new_id = f"ext_{i}_{original_id}"
                                        new_srv['service'] = new_id
                                        new_srv['name'] = f"{new_srv.get('name', 'Unknown')} 🌟"
                                        combined_res.append(new_srv)
                        except Exception as inner_e:
                            logging.error(f"External API {i} Sync Error: {inner_e}")

                # announce genuinely new services (skip first-ever sync)
                try:
                    _old = config_col.find_one({"_id": "api_cache"}) or {}
                    _old_ids = {str(x.get('service')) for x in _old.get('data', [])}
                    if _old_ids:
                        _new = [x.get('name') for x in combined_res
                                if str(x.get('service')) not in _old_ids]
                        if _new:
                            __import__('features').announce_new_services(_new)
                except Exception: pass
                combined_res, _dropped = store_services_cache(
                    combined_res, api_count=len(main_res))
                logging.info(f"✅ Successfully synced {len(combined_res)} services "
                             f"(Hybrid Mode, API returned {len(main_res)}, "
                             f"dropped {_dropped} duplicate/invalid).")
                
                time.sleep(3600)
                continue
            else:
                logging.warning("⚠️ Main API returned empty data. Retrying in 5 minutes...")
                try: redis_client.delete("lock_sync_services_running")
                except Exception: pass
        except Exception as e: 
            logging.error(f"❌ Service Sync Failed: {e}")
            try: logs_col.insert_one({"error": str(traceback.format_exc()), "source": "Service Sync", "date": datetime.now()})
            except Exception: pass
            try: redis_client.delete("lock_sync_services_running")
            except Exception: pass
            
        time.sleep(300)

threading.Thread(target=auto_sync_services_cron, daemon=True).start()

def exchange_rate_sync_cron():
    while True:
        try:
            if not redis_client.set("lock_exchange_running", "locked", nx=True, ex=43200):
                time.sleep(60)
                continue
        except Exception:
            time.sleep(60)
            continue
            
        try:
            rates = api.get_live_exchange_rates()
            if rates:
                try: redis_client.set("currency_rates", json.dumps(rates))
                except Exception: pass
                logging.info(f"✅ Live Exchange Rates Synced: {rates}")
                
                time.sleep(43200)
                continue
            else:
                try: redis_client.delete("lock_exchange_running")
                except Exception: pass
        except Exception as e: 
            logging.error(f"❌ Exchange Rate Sync Failed: {e}")
            try: logs_col.insert_one({"error": str(traceback.format_exc()), "source": "Exchange Rate Sync", "date": datetime.now()})
            except Exception: pass
            try: redis_client.delete("lock_exchange_running")
            except Exception: pass
            
        time.sleep(300)

threading.Thread(target=exchange_rate_sync_cron, daemon=True).start()

def drip_campaign_cron():
    while True:
        try:
            if not redis_client.set("lock_drip", "locked", nx=True, ex=43000):
                time.sleep(60)
                continue
        except Exception:
            time.sleep(60)
            continue
            
        now = datetime.now()
        try:
            users_cursor = users_col.find({"is_fake": {"$ne": True}}, {"joined": 1, "drip_3": 1, "drip_7": 1, "drip_15": 1})
            
            for u in users_cursor:
                try: 
                    time.sleep(0.05) 
                    joined = u.get("joined")
                    if not joined: continue
                    days = (now - joined).days
                    uid = u["_id"]
                    
                    if days >= 3 and not u.get("drip_3"):
                        try: bot.send_message(uid, "🎁 **Hey! It's been 3 Days!**\nHope you're enjoying our lightning-fast services. Deposit today to boost your socials!", parse_mode="Markdown")
                        except Exception: pass
                        users_col.update_one({"_id": uid}, {"$set": {"drip_3": True}})
                        clear_cached_user(uid)
                    elif days >= 7 and not u.get("drip_7"):
                        try: bot.send_message(uid, "🔥 **1 Week Anniversary!**\nYou've been with us for 7 days. Check out our Flash Sales and keep growing!", parse_mode="Markdown")
                        except Exception: pass
                        users_col.update_one({"_id": uid}, {"$set": {"drip_7": True}})
                        clear_cached_user(uid)
                    elif days >= 15 and not u.get("drip_15"):
                        try: bot.send_message(uid, "💎 **VIP Reminder!**\nAs a loyal user, we invite you to check our Best Choice services today!", parse_mode="Markdown")
                        except Exception: pass
                        users_col.update_one({"_id": uid}, {"$set": {"drip_15": True}})
                        clear_cached_user(uid)
                except Exception as e: 
                    logging.error(f"Drip Campaign User Error: {e}")
        except Exception as e: 
            logging.error(f"Drip Campaign Outer Error: {e}")
            try: logs_col.insert_one({"error": str(traceback.format_exc()), "source": "Drip Campaign", "date": datetime.now()})
            except Exception: pass
        time.sleep(43200)

threading.Thread(target=drip_campaign_cron, daemon=True).start()

def auto_sync_orders_cron():
    while True:
        try:
            # 🔥 Order Sync Lock is now 10 minutes (590s) to save massive Redis limit
            if not redis_client.set("lock_orders_sync", "locked", nx=True, ex=590):
                time.sleep(60)
                continue
        except Exception:
            time.sleep(60)
            continue
            
        try:
            active_orders = orders_col.find({"status": {"$nin": ["completed", "canceled", "refunded", "fail", "partial"]}})
            for o in active_orders:
                try:
                    time.sleep(0.1) 
                    if o.get("is_shadow"): continue
                    
                    try: res = api.check_order_status(o['oid'])
                    except Exception: continue
                    
                    if res and 'status' in res:
                        new_status = str(res['status']).strip().lower()
                        # normalise provider spelling variants
                        new_status = {'cancelled': 'canceled',
                                      'failed': 'fail'}.get(new_status, new_status)
                        old_status = str(o.get('status', '')).strip().lower()
                        old_status = {'cancelled': 'canceled',
                                      'failed': 'fail'}.get(old_status, old_status)
                        try:
                            remains = float(res.get('remains', 0) or 0)
                        except Exception:
                            remains = 0.0
                        # Subscription remains is against posts*qty.
                        _qty0 = float(o.get('qty_total') or o.get('qty', 0) or 0)
                        remains = max(0.0, min(remains, _qty0)) if _qty0 > 0 else 0.0
                        if new_status == old_status:
                            # Persist fresh remains even if status unchanged.
                            orders_col.update_one(
                                {"_id": o["_id"]},
                                {"$set": {"remains": remains}})
                            continue
                        _cost0 = float(o.get('cost', 0) or 0)
                        _already = float(o.get('refunded_amount', 0) or 0)
                        _refund_due = 0.0
                        if new_status in ('canceled', 'refunded', 'fail') \
                                and old_status not in ('canceled', 'refunded',
                                                       'fail', 'partial'):
                            _refund_due = max(0.0, _cost0 - _already)
                        elif new_status == 'partial' and old_status != 'partial' \
                                and remains > 0 and _qty0 > 0:
                            _refund_due = max(0.0, min(
                                _cost0 - _already,
                                (remains / _qty0) * _cost0))
                        # Atomic claim: only the worker that transitions the
                        # order may refund it (no double-refund race), and
                        # refunded_amount is tracked in the same update.
                        _claimed = orders_col.find_one_and_update(
                            {"_id": o["_id"], "status": o.get('status')},
                            {"$set": {"status": new_status, "remains": remains},
                             "$inc": {"refunded_amount": _refund_due}},
                            return_document=ReturnDocument.AFTER)
                        if not _claimed:
                            continue
                        o = _claimed
                        
                        if new_status != old_status and new_status != 'error':
                            # ডাবল রিফান্ড ব্লক করা হলো

                            if old_status in ['canceled', 'refunded', 'fail'] and new_status in ['canceled', 'refunded', 'fail']:
                                continue
                                
                            st_emoji = "⏳"
                            if new_status == "completed": st_emoji = "✅"
                            elif new_status in ["canceled", "refunded", "fail"]: st_emoji = "❌"
                            elif new_status in ["in progress", "processing"]: st_emoji = "🔄"
                            elif new_status == "partial": st_emoji = "⚠️"

                            try:
                                safe_link = escape_md(str(o.get('link', 'N/A'))[:25])
                                msg = f"🔔 **ORDER UPDATE!**\n━━━━━━━━━━━━━━━━━━━━\n🆔 Order ID: `{o['oid']}`\n🔗 Link: {safe_link}...\n📦 Status: {st_emoji} **{new_status.upper()}**"
                                bot.send_message(o['uid'], msg, parse_mode="Markdown")
                            except Exception: pass
                            
                            u = get_cached_user(o['uid'])
                            curr = u.get("currency", "BDT") if u else "BDT"
                            
                            # Refund exactly _refund_due (cost minus any
                            # amount already refunded), computed pre-claim.
                            if _refund_due > 0:
                                users_col.update_one({"_id": o['uid']}, {"$inc": {"balance": _refund_due, "spent": -_refund_due}})
                                clear_cached_user(o['uid'])
                                try:
                                    if new_status == "partial":
                                        bot.send_message(o['uid'], f"⚠️ **PARTIAL REFUND!**\nOrder `{o['oid']}` was partially completed. `{fmt_curr(_refund_due, curr)}` refunded for {int(remains)} remaining quantity.", parse_mode="Markdown")
                                    else:
                                        bot.send_message(o['uid'], f"💰 **ORDER CANCELLED!**\nOrder `{o['oid']}` failed. `{fmt_curr(_refund_due, curr)}` has been refunded.", parse_mode="Markdown")
                                except Exception: pass

                except Exception as e:
                    logging.error(f"Orders Sync Inner Error: {e}")
        except Exception as e: 
            logging.error(f"Orders Sync Outer Error: {e}")
            try: logs_col.insert_one({"error": str(traceback.format_exc()), "source": "Order Sync", "date": datetime.now()})
            except Exception: pass
            
        # 🔥 Sleep for 10 minutes (Huge Optimization)
        time.sleep(600)

threading.Thread(target=auto_sync_orders_cron, daemon=True).start()

# ==========================================
# 🔥 1 HOUR AUTO REDIS CLEANUP CRON (NEW)
# ==========================================
def auto_redis_cleanup_cron():
    while True:
        try:
            time.sleep(3600) # 1 Hour interval
            
            # 1. Clear Cache
            cache_keys = redis_client.keys("*cache*")
            if cache_keys: 
                redis_client.delete(*cache_keys)
            
            # Locks/spam keys expire by TTL. Deleting them here defeated
            # sync locks (double-sync/double-refund) and anti-spam blocks.
                
            logging.info("🧹 Auto Redis Cleanup Executed: Cache, Locks & Spam Cleared!")
            
        except Exception as e:
            logging.error(f"Auto Redis Cleanup Error: {e}")

threading.Thread(target=auto_redis_cleanup_cron, daemon=True).start()

def get_service_overrides():
    """Admin per-service overrides {sid: {disabled, margin}} (60s cache)."""
    try:
        cached = redis_client.get("service_overrides_cache")
        if cached:
            return json.loads(cached)
    except Exception: pass
    try:
        doc = config_col.find_one({"_id": "service_overrides"}) or {}
        overrides = doc.get('overrides', {}) or {}
    except Exception:
        overrides = {}
    try: redis_client.setex("service_overrides_cache", 60, json.dumps(overrides))
    except Exception: pass
    return overrides

def get_cached_services(include_disabled=False):
    data = None
    try:
        cached = redis_client.get("services_cache")
        if cached:
            data = json.loads(cached)
    except Exception: pass
    if not data:
        # An empty cached list is a miss, not a real catalogue: fall
        # through to MongoDB instead of hiding every service.
        cache = config_col.find_one({"_id": "api_cache"})
        data = cache.get('data', []) if cache else []
        if data:
            try: redis_client.setex("services_cache", 43200, json.dumps(data))
            except Exception: pass
    if include_disabled:
        return data
    # Admin-disabled services disappear from the bot (listing + ordering).
    try:
        overrides = get_service_overrides()
        disabled = {str(k) for k, v in overrides.items() if v.get('disabled')}
        if disabled:
            return [s for s in data if str(s.get('service')) not in disabled]
    except Exception: pass
    return data

def _service_id_key(value):
    """Normalise a service ID for comparison (476, '476', '0476', 476.0)."""
    text = str(value).strip().lower()
    if text.endswith('.0') and text[:-2].isdigit():
        text = text[:-2]
    if text.isdigit():
        return str(int(text))
    return text


def search_services(query, services, hidden=None, limit=10):
    """Search services by exact ID first, then keyword.

    Returns (exact_service_or_None, [keyword_results]).
    IDs may be stored as int or str and hidden IDs may be either type,
    so every comparison is normalised instead of relying on raw types.
    """
    q = str(query or '').strip().lower()
    q = re.sub(r'^(?:#|id\s*[:#]?\s*)', '', q).strip()
    if not q:
        return None, []
    hidden_keys = {_service_id_key(h) for h in (hidden or [])}
    visible = [s for s in (services or [])
               if _service_id_key(s.get('service', '')) not in hidden_keys]
    q_key = _service_id_key(q)
    for s in visible:
        if _service_id_key(s.get('service', '')) == q_key:
            return s, []
    words = [w for w in re.split(r'\s+', q) if w]
    scored = []
    for s in visible:
        sid = str(s.get('service', '')).lower()
        name = str(s.get('name', '')).lower()
        cat = str(s.get('category', '')).lower()
        hay = f"{sid} {name} {cat}"
        if all(w in hay for w in words):
            score = 0
            if q in name:
                score += 4
            if name.startswith(q):
                score += 2
            if q in cat:
                score += 1
            if q.isdigit() and q in sid:
                score += 3
            scored.append((-score, sid, s))
    scored.sort(key=lambda x: (x[0], x[1]))
    return None, [s for _, _, s in scored[:limit]]


def dedupe_services(services):
    """Drop entries without a service ID and duplicate IDs (int/str safe).

    Returns (unique_services, dropped_count). Nothing else is filtered:
    no category/platform/disabled filtering happens during sync.
    """
    seen, unique, dropped = set(), [], 0
    for srv in services or []:
        if not isinstance(srv, dict) or srv.get('service') in (None, ''):
            dropped += 1
            continue
        key = _service_id_key(srv.get('service'))
        if key in seen:
            dropped += 1
            continue
        seen.add(key)
        unique.append(srv)
    return unique, dropped


def _catalogue_shrink_blocked(new_count, prev_count):
    """Pure guard: a sync returning <50% of a >100-service catalogue is
    almost certainly a partial/provider error, not a real shrink."""
    return prev_count > 100 and new_count < prev_count * 0.5


def store_services_cache(services, api_count=None):
    services, dropped = dedupe_services(services)
    try:
        _prev = (config_col.find_one({"_id": "api_cache"}) or {}).get('data', [])
    except Exception:
        _prev = []
    if _catalogue_shrink_blocked(len(services), len(_prev)):
        logging.warning(
            f"Service sync shrink guard: refusing to replace "
            f"{len(_prev)} stored services with {len(services)} "
            f"(<50%); keeping previous catalogue.")
        return _prev, dropped
    try:
        redis_client.setex("services_cache", 43200, json.dumps(services))
    except Exception:
        pass
    config_col.update_one({"_id": "api_cache"},
                          {"$set": {"data": services, "time": time.time()}},
                          upsert=True)
    try:
        config_col.update_one(
            {"_id": "service_sync_meta"},
            {"$set": {"api_count": api_count, "stored_count": len(services),
                      "dropped_duplicates_or_invalid": dropped,
                      "synced_at": time.time()}},
            upsert=True)
    except Exception:
        pass
    return services, dropped


def refresh_services_from_api(existing=None):
    """Fetch the full provider catalogue now and store it.

    External-panel services already in the store (ext_* IDs) are kept.
    Returns the stored list, or [] if the provider returned nothing usable
    (the previous store is left untouched in that case).
    """
    live = api.get_services()
    if not isinstance(live, list) or not live:
        return []
    ext = [s for s in (existing or [])
           if str(s.get('service', '')).startswith('ext_')]
    stored, _ = store_services_cache(list(live) + ext, api_count=len(live))
    return stored


def service_sync_status(sid='476'):
    """Counts-only diagnostic: provider API vs stored vs searchable.

    Never returns credentials or the full catalogue. Result cached 5 min
    so repeated checks do not hammer the provider API.
    """
    cache_key = f"services_diag_cache_{sid}"
    try:
        cached = redis_client.get(cache_key)
        if cached:
            return json.loads(cached)
    except Exception:
        pass
    stored = get_cached_services(include_disabled=True) or []
    searchable_all = get_cached_services() or []
    hidden = {_service_id_key(h)
              for h in get_settings().get("hidden_services", [])}
    searchable = [s for s in searchable_all
                  if _service_id_key(s.get('service', '')) not in hidden]
    key = _service_id_key(sid)
    api_count, api_has = None, None
    try:
        live = api.get_services()
        if isinstance(live, list):
            api_count = len(live)
            api_has = any(_service_id_key(s.get('service', '')) == key
                          for s in live if isinstance(s, dict))
    except Exception:
        pass
    meta = {}
    try:
        meta = config_col.find_one({"_id": "service_sync_meta"}) or {}
    except Exception:
        pass
    result = {
        "sid_checked": str(sid),
        "api_count": api_count,
        "api_has_sid": api_has,
        "stored_count": len(stored),
        "stored_has_sid": any(_service_id_key(s.get('service', '')) == key
                              for s in stored),
        "searchable_count": len(searchable),
        "searchable_has_sid": any(
            _service_id_key(s.get('service', '')) == key for s in searchable),
        "hidden_count": len(hidden),
        "disabled_count": max(0, len(stored) - len(searchable_all)),
        "last_sync_api_count": meta.get("api_count"),
        "last_sync_stored_count": meta.get("stored_count"),
        "last_sync_dropped": meta.get("dropped_duplicates_or_invalid"),
        "last_synced_at": meta.get("synced_at"),
    }
    try:
        redis_client.setex(cache_key, 300, json.dumps(result))
    except Exception:
        pass
    return result


def deposit_action_token(uid, tid, action):
    """HMAC token for Telegram deposit approve/reject links.

    Signed with the bot token (server-side secret) so only links the bot
    itself generated for the admin can decide a deposit. Without this,
    any user could approve their own manual deposit by guessing the URL.
    """
    msg = f"dep|{action}|{int(uid)}|{tid}".encode()
    return hmac.new(str(BOT_TOKEN).encode(), msg, hashlib.sha256).hexdigest()[:40]


def verify_deposit_action_token(uid, tid, action, token):
    if not token:
        return False
    return hmac.compare_digest(str(token), deposit_action_token(uid, tid, action))


def calculate_price(base_rate, user_spent, user_custom_discount=0.0, sid=None):
    s = get_settings()
    base = float(base_rate)
    profit = float(s.get('profit_margin', 20.0))
    if sid is not None:
        _ov = get_service_overrides().get(str(sid), {})
        if _ov.get('margin') is not None:
            profit = float(_ov['margin'])  # per-service override wins

    profit_tiers = s.get('profit_tiers', [])
    _has_override = sid is not None and get_service_overrides().get(str(sid), {}).get('margin') is not None
    if profit_tiers and not _has_override:
        for tier in profit_tiers:
            try:
                t_min = float(tier.get('min', 0))
                t_max = float(tier.get('max', 999999))
                t_margin = float(tier.get('margin', profit))
                if t_min <= base <= t_max:
                    profit = t_margin
                    break
            except Exception: pass

    fs = float(s.get('flash_sale_discount', 0.0)) if s.get('flash_sale_active', False) else 0.0
    if fs:  # optional flash-sale window: settings flash_sale_start/end (ISO datetime)
        try:
            from datetime import datetime as _dt
            _now = _dt.now()
            _st, _en = s.get('flash_sale_start'), s.get('flash_sale_end')
            if _st and _now < _dt.fromisoformat(str(_st)): fs = 0.0
            if _en and _now > _dt.fromisoformat(str(_en)): fs = 0.0
        except Exception: pass
    _, tier_discount = get_user_tier(user_spent)
    total_disc = min(90.0, max(0.0, float(tier_discount) + fs + float(user_custom_discount)))
    
    rate_w_profit = base * (1 + (profit / 100))
    final_rate = rate_w_profit * (1 - (total_disc / 100))

    # Floor: never sell below 10% of the provider rate, whatever the
    # discount stack / margin settings say. (Discount is already capped
    # at 90%, so this only bites on a negative margin.) A non-positive
    # base rate cannot be floored; keep the display-safe minimum rather
    # than raising into listing/sort callers.
    if base > 0:
        return max(final_rate, base * 0.1, 0.001)
    return 0.001


_PROVIDER_BRAND_RE = re.compile(
    r'(?i)[\[\(\{]?\s*1x[\s\-_.]*panel(?:\.com)?\s*[\]\)\}]?\s*[-|:\u2013\u2014]?\s*')

def strip_provider_brand(text):
    """Remove the upstream provider's brand name (all variants) from any
    user/admin-visible text: plain, spaced, hyphenated, bracketed, domain."""
    if not text:
        return text
    out = _PROVIDER_BRAND_RE.sub(' ', str(text))
    out = re.sub(r'\s{2,}', ' ', out).strip(' -|:')
    return out.strip()

def clean_service_name(raw_name):
    if not raw_name: return "Premium Service ⚡"
    try:
        n = strip_provider_brand(str(raw_name))
        emojis = ""
        n_lower = n.lower()
        
        if "instant" in n_lower or "fast" in n_lower: emojis += "⚡"
        if "non drop" in n_lower or "norefill" in n_lower or "no refill" in n_lower: emojis += "💎"
        elif "refill" in n_lower: emojis += "♻️"
        if "stable" in n_lower: emojis += "🛡️"
        if "real" in n_lower: emojis += "👤"
        
        n = re.sub(r'(?i)speed\s*[:\-]?\s*', '', n)
        n = re.sub(r'📍?\s*\d+(-\d+)?[KkMm]?/[Dd]\s*', '', n)
        
        n = re.sub(r'(?i)\bTelegram\b', 'TG', n)
        n = re.sub(r'(?i)\bInstagram\b|\bInsta\b', 'IG', n)
        n = re.sub(r'(?i)\bFacebook\b', 'FB', n)
        n = re.sub(r'(?i)\bYouTube\b', 'YT', n)
        n = re.sub(r'(?i)\bTwitter\b', 'X', n)
        
        n = re.sub(r'\[(TG|IG|FB|YT|X|TikTok)\]', r'\1', n, flags=re.IGNORECASE)
        n = re.sub(r'\((TG|IG|FB|YT|X|TikTok)\)', r'\1', n, flags=re.IGNORECASE)
        
        words = ["Instant", "fast", "NoRefill", "No refill", "Refill", "Stable", "price", "Non drop", "real"]
        for w in words: 
            n = re.sub(r'(?i)\b' + re.escape(w) + r'\b', '', n)
            
        n = re.sub(r'[-|:._/]+', ' ', n)
        n = " ".join(n.split()).strip()
        
        return f"{n[:45]} {emojis}".strip() if n else f"Premium Service {emojis}"
    except Exception: return strip_provider_brand(str(raw_name))[:50] or "Premium Service"

def identify_platform(cat_name):
    if not cat_name: return "🌐 Other Services"
    cat = str(cat_name).lower()
    if 'instagram' in cat or 'ig' in cat: return "📸 Instagram"
    if 'facebook' in cat or 'fb' in cat: return "📘 Facebook"
    if 'youtube' in cat or 'yt' in cat: return "▶️ YouTube"
    if 'telegram' in cat or 'tg' in cat: return "✈️ Telegram"
    if 'tiktok' in cat: return "🎵 TikTok"
    if 'twitter' in cat or ' x ' in cat: return "🐦 Twitter"
    return "🌐 Other Services"

def detect_platform_from_link(link):
    if not link: return None
    link = str(link).lower()
    if 'instagram.com' in link or 'ig.me' in link: return "📸 Instagram"
    if 'facebook.com' in link or 'fb.com' in link or 'fb.watch' in link: return "📘 Facebook"
    if 'youtube.com' in link or 'youtu.be' in link: return "▶️ YouTube"
    if 't.me' in link or 'telegram.me' in link or 'telegram.dog' in link: return "✈️ Telegram"
    if 'tiktok.com' in link: return "🎵 TikTok"
    if 'twitter.com' in link or 'x.com' in link: return "🐦 Twitter"
    return None

def generate_progress_bar(remains, quantity):
    try:
        if remains is None or remains == "": remains = quantity
        remains = int(remains)
        quantity = int(quantity)
        
        if remains <= 0: return "[██████████] 100%", quantity
        if remains >= quantity: return "[░░░░░░░░░░] 0%", 0
        
        delivered = quantity - remains
        percent = int((delivered / quantity) * 100)
        filled = int(percent / 10)
        bar = "█" * filled + "░" * (10 - filled)
        return f"[{bar}] {percent}%", delivered
    except Exception:
        return "[░░░░░░░░░░] 0%", 0

def get_user_tier(spent):
    if spent >= 50: return "🥇 Gold VIP", 5 
    elif spent >= 10: return "🥈 Silver VIP", 2 
    else: return "🥉 Bronze", 0

def main_menu():
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    markup.add("🚀 New Order", "⭐ Favorites")
    markup.add("🔍 Smart Search", "📦 Orders")
    markup.add("💰 Deposit", "📝 Bulk Order") 
    markup.add("👤 Profile", "🤝 Affiliate")
    markup.add("🎟️ Voucher", "💬 Live Chat")
    markup.add("🏆 Leaderboard")
    return markup

def check_sub(chat_id):
    channels = get_settings().get("channels", [])
    if not channels: return True
    for ch in channels:
        try:
            member = bot.get_chat_member(ch, chat_id)
            if member.status in ['left', 'kicked']: return False
        except Exception as e:
            logging.warning(f'check_sub error for {ch}: {e}')
            continue  # API/channel error must not lock out every user
    return True

# ==========================================
# 3. AUTO CRYPTO PAYMENT GATEWAYS
# ==========================================
def create_cryptomus_payment(amount, order_id, merchant, api_key):
    url = "https://api.cryptomus.com/v1/payment"
    payload = {
        "amount": str(amount),
        "currency": "USD",
        "order_id": str(order_id),
        "url_callback": f"{BASE_URL.rstrip('/')}/cryptomus_webhook" 
    }
    json_payload = json.dumps(payload)
    sign = hashlib.md5((base64.b64encode(json_payload.encode('utf-8')).decode('utf-8') + api_key).encode('utf-8')).hexdigest()
    
    headers = {'merchant': merchant, 'sign': sign, 'Content-Type': 'application/json'}
    try:
        r = requests.post(url, data=json_payload, headers=headers, timeout=15)
        res = r.json()
        if res.get('state') == 0: 
            return res['result']['url']
    except Exception as e: 
        logging.error(f"Cryptomus URL Error: {e}")
    return None

def create_coinpayments_payment(amount, custom_uid, pub_key, priv_key):
    url = "https://www.coinpayments.net/api.php"
    params = {
        "version": 1, 
        "cmd": "create_transaction",
        "amount": amount, 
        "currency1": "USD", 
        "currency2": "USDT.TRC20",
        "buyer_email": "user@nexusbot.com",
        "custom": str(custom_uid),
        "key": pub_key, 
        "format": "json"
    }
    encoded = urllib.parse.urlencode(params)
    sign = hmac.new(priv_key.encode('utf-8'), encoded.encode('utf-8'), hashlib.sha512).hexdigest()
    headers = {'HMAC': sign}
    try:
        r = requests.post(url, data=params, headers=headers, timeout=15)
        res = r.json()
        if res.get('error') == 'ok': 
            return res['result']['checkout_url']
    except Exception as e: 
        logging.error(f"CoinPayments URL Error: {e}")
    return None

def create_nowpayments_payment(amount, order_id, api_key, ipn_url):
    url = "https://api.nowpayments.io/v1/invoice"
    headers = {
        "x-api-key": api_key,
        "Content-Type": "application/json"
    }
    payload = {
        "price_amount": amount,
        "price_currency": "usd",
        "order_id": str(order_id),
        "ipn_callback_url": ipn_url,
        "success_url": "https://t.me/nexusbot", 
        "cancel_url": "https://t.me/nexusbot"
    }
    try:
        r = requests.post(url, json=payload, headers=headers, timeout=15)
        if r.status_code == 200:
            return r.json().get("invoice_url")
    except Exception as e:
        logging.error(f"NowPayments URL Error: {e}")
    return None

def create_payeer_payment(amount, order_id, merchant_id, secret_key):
    amount_str = f"{float(amount):.2f}"
    desc = base64.b64encode(f"Deposit_{order_id}".encode('utf-8')).decode('utf-8')
    sign_str = f"{merchant_id}:{order_id}:{amount_str}:USD:{desc}:{secret_key}"
    sign = hashlib.sha256(sign_str.encode('utf-8')).hexdigest().upper()
    
    url = f"https://payeer.com/merchant/?m_shop={merchant_id}&m_orderid={order_id}&m_amount={amount_str}&m_curr=USD&m_desc={desc}&m_sign={sign}"
    return url

# ==========================================
# 🔥 CUSTOM DRIP-FEED ENGINE (MONGODB ATOMIC LOCKING)
# ==========================================
DRIP_MAX_ATTEMPTS = 10


def custom_drip_feed_cron():
    """
    প্রতি ১ মিনিট পরপর ডাটাবেস চেক করে। MongoDB Atomic Lock ব্যবহার করা
    হয়েছে, তাই একাধিক ওয়ার্কার ডুপ্লিকেট অর্ডার প্লেস করবে না।
    A failing run retries with backoff (attempts*5 min) up to
    DRIP_MAX_ATTEMPTS, then stops and refunds the remaining runs instead
    of retrying every minute forever with the user's money held.
    """
    from loader import scheduled_col, orders_col, bot
    import api

    time.sleep(10)

    while True:
        try:
            now = datetime.now()
            # Oldest-due first; atomic lock so two workers never share a task.
            task = scheduled_col.find_one_and_update(
                {
                    "status": "active",
                    "next_run": {"$lte": now},
                    "$or": [
                        {"locked": {"$ne": True}},
                        {"lock_expire": {"$lt": now}}
                    ]
                },
                {"$set": {"locked": True, "lock_expire": now + timedelta(minutes=2)}},
                sort=[("next_run", 1)],
                return_document=ReturnDocument.AFTER
            )

            if not task:
                time.sleep(60)
                continue

            uid = task["uid"]
            sid = task["sid"]
            link = task["link"]
            qty = task["qty_per_run"]

            try:
                res, _provider, _routed_sid = __import__('features').place_order_routed(
                    sid, link=link, quantity=qty)
            except Exception as e:
                logging.error(f"Drip place_order error: {e}")
                res = None

            if isinstance(res, dict) and res.get('order'):
                try:
                    orders_col.insert_one({
                        "oid": res['order'],
                        "uid": uid,
                        # Routed sid/provider, so status/refill/cancel go
                        # to the panel that actually holds the order.
                        "sid": _routed_sid,
                        "provider": _provider,
                        "link": link,
                        "qty": qty,
                        "cost": task.get('cost_per_run', 0),
                        "status": "pending",
                        "date": datetime.now(),
                        "is_drip_child": True
                    })
                except Exception as e:
                    logging.error(f"Drip child insert failed: {e}")

                runs_left = task.get("runs_left", 1) - 1
                if runs_left > 0:
                    interval = int(task.get("interval", 15))
                    scheduled_col.update_one(
                        {"_id": task["_id"]},
                        {"$set": {"runs_left": runs_left,
                                  "next_run": now + timedelta(minutes=interval),
                                  "attempts": 0, "locked": False}}
                    )
                else:
                    scheduled_col.update_one(
                        {"_id": task["_id"]},
                        {"$set": {"runs_left": 0, "status": "completed",
                                  "attempts": 0, "locked": False}}
                    )
                    try:
                        bot.send_message(
                            uid,
                            f"✅ **AUTO-ORDER COMPLETED!**\nআপনার `{link}` লিংকের সবগুলো ({task.get('runs_total', 1)} বার) অর্ডার সফলভাবে পাঠানো শেষ হয়েছে।",
                            parse_mode="Markdown"
                        )
                    except Exception:
                        pass
            else:
                attempts = int(task.get("attempts", 0) or 0) + 1
                if attempts >= DRIP_MAX_ATTEMPTS:
                    runs_left = int(task.get("runs_left", 0) or 0)
                    refund = runs_left * float(task.get('cost_per_run', 0) or 0)
                    scheduled_col.update_one(
                        {"_id": task["_id"]},
                        {"$set": {"status": "stopped", "runs_left": 0,
                                  "attempts": attempts, "locked": False}})
                    if refund > 0:
                        users_col.update_one(
                            {"_id": uid},
                            {"$inc": {"balance": refund, "spent": -refund}})
                        clear_cached_user(uid)
                    try:
                        bot.send_message(
                            uid,
                            f"❌ **DRIP-FEED STOPPED!**\nThe provider kept rejecting "
                            f"this order ({attempts} attempts). Remaining "
                            f"{runs_left} run(s) cancelled"
                            + (f" and `${refund:.3f}` refunded." if refund > 0 else "."),
                            parse_mode="Markdown")
                    except Exception:
                        pass
                else:
                    scheduled_col.update_one(
                        {"_id": task["_id"]},
                        {"$set": {"attempts": attempts, "locked": False,
                                  "next_run": now + timedelta(minutes=attempts * 5)}})

        except Exception as e:
            logging.error(f"Custom Drip Feed Error: {e}")
            time.sleep(30)

# থ্রেড চালু করা (Daemon=True দেওয়ার কারণে মেইন সার্ভার বন্ধ হলে এটিও নিজে থেকে বন্ধ হয়ে যাবে)
threading.Thread(target=custom_drip_feed_cron, daemon=True).start()

