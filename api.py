import os
import requests
import logging
from config import API_URL, API_KEY
from loader import config_col, orders_col

# 🔥 Global Session for faster API calls (Reuses TCP connections)
session = requests.Session()


def _provider2():
    url, key = os.environ.get('PROVIDER2_URL', ''), os.environ.get('PROVIDER2_KEY', '')
    return (url, key) if url and key else (None, None)

def _p2_call(action, order_id):
    url, key = _provider2()
    if not url:
        return {"error": "Provider2 not configured"}
    r = session.post(url, data={'key': key, 'action': action, 'order': order_id}, timeout=10)
    return r.json()

def get_api_settings():
    s = config_col.find_one({"_id": "settings"})
    return s if s else {}

def get_services():
    try:
        payload = {'key': API_KEY, 'action': 'services'}
        r = session.post(API_URL, data=payload, timeout=15)
        return r.json()
    except Exception as e:
        logging.error(f"Main API Sync Error: {e}")
        return []

def get_external_services(url, key):
    try:
        payload = {'key': key, 'action': 'services'}
        r = session.post(url, data=payload, timeout=15)
        return r.json()
    except Exception as e:
        logging.error(f"Ext API Sync Error: {e}")
        return []

def get_live_exchange_rates():
    """Live rates, or None on any failure. Returning fallback defaults here
    made the sync cron overwrite good stored live rates with 120/83."""
    try:
        r = session.get("https://api.exchangerate-api.com/v4/latest/USD", timeout=10)
        rates = r.json().get('rates', {})
        bdt, inr = float(rates["BDT"]), float(rates["INR"])
        if bdt <= 0 or inr <= 0:
            return None
        return {"BDT": bdt, "INR": inr, "USD": 1}
    except Exception as e:
        logging.error(f"Exchange rate fetch failed: {e}")
        return None


def _lookup_order(order_id):
    """Stored order for an OID (int/str tolerant), or None.

    Status/refill/cancel must never default an unknown OID to the main
    panel: provider OIDs are not namespaced, so an unknown/shadow OID
    could hit somebody else's real provider order."""
    variants = [order_id, str(order_id)]
    if str(order_id).isdigit():
        variants.append(int(order_id))
    return orders_col.find_one({"oid": {"$in": variants}})

def place_order(service, link=None, quantity=None, username=None, min=None, max=None, posts=None, delay=None, runs=None, interval=None):
    str_sid = str(service)
    
    # 🚀 SMART ROUTING: EXTERNAL PANELS (FAST)
    if str_sid.startswith("ext_"):
        try:
            parts = str_sid.split("_")
            ext_idx = int(parts[1])
            real_sid = parts[2]
            
            s = get_api_settings()
            ext_apis = s.get("external_apis", [])
            
            if 0 <= ext_idx < len(ext_apis):
                ext_panel = ext_apis[ext_idx]
                url = ext_panel.get("url")
                key = ext_panel.get("key")
                
                payload = {'key': key, 'action': 'add', 'service': real_sid}
                if link: payload['link'] = link
                if quantity: payload['quantity'] = quantity
                if username: payload['username'] = username
                if min: payload['min'] = min
                if max: payload['max'] = max
                if posts: payload['posts'] = posts
                if delay: payload['delay'] = delay
                if runs: payload['runs'] = runs
                if interval: payload['interval'] = interval
                
                r = session.post(url, data=payload, timeout=10)
                return r.json()
            return {"error": "External panel not configured"}
        except Exception as e:
            logging.error(f"Ext API Order Error: {e}")
            return {"error": "External API Timeout"}

    if str_sid.startswith("p2_"):
        url, key = _provider2()
        if not url:
            return {"error": "Provider2 not configured"}
        try:
            payload = {'key': key, 'action': 'add', 'service': str_sid[3:]}
            for k, v in [('link',link),('quantity',quantity),('username',username),
                         ('min',min),('max',max),('posts',posts),('delay',delay),
                         ('runs',runs),('interval',interval)]:
                if v: payload[k] = v
            return session.post(url, data=payload, timeout=10).json()
        except Exception as e:
            logging.error(f"Provider2 Order Error: {e}")
            return {"error": "Provider2 Timeout"}

    # 🚀 MAIN PANEL ROUTING
    try:
        payload = {'key': API_KEY, 'action': 'add', 'service': service}
        if link: payload['link'] = link
        if quantity: payload['quantity'] = quantity
        if username: payload['username'] = username
        if min: payload['min'] = min
        if max: payload['max'] = max
        if posts: payload['posts'] = posts
        if delay: payload['delay'] = delay
        if runs: payload['runs'] = runs
        if interval: payload['interval'] = interval
        
        r = session.post(API_URL, data=payload, timeout=10)
        return r.json()
    except Exception as e:
        logging.error(f"Main API Order Error: {e}")
        return {"error": "Main API Timeout"}

def check_order_status(order_id):
    try:
        order = _lookup_order(order_id)
        if not order or order.get("is_shadow"):
            return {"error": "Order not found"}
        sid = str(order.get("sid", ""))
        if sid.startswith("p2_"):
            return _p2_call('status', order_id)
        if sid.startswith("ext_"):
            parts = sid.split("_")
            ext_idx = int(parts[1])
            s = get_api_settings()
            ext_apis = s.get("external_apis", [])
            
            if 0 <= ext_idx < len(ext_apis):
                ext_panel = ext_apis[ext_idx]
                url = ext_panel.get("url")
                key = ext_panel.get("key")
                
                payload = {'key': key, 'action': 'status', 'order': order_id}
                r = session.post(url, data=payload, timeout=10)
                return r.json()
            return {"error": "External panel not configured"}

        payload = {'key': API_KEY, 'action': 'status', 'order': order_id}
        r = session.post(API_URL, data=payload, timeout=10)
        return r.json()
    except Exception as e:
        return {"error": str(e)}

def send_refill(order_id):
    try:
        order = _lookup_order(order_id)
        if not order or order.get("is_shadow"):
            return {"error": "Order not found"}
        sid = str(order.get("sid", ""))
        if sid.startswith("p2_"):
            return _p2_call('refill', order_id)
        if sid.startswith("ext_"):
            parts = sid.split("_")
            ext_idx = int(parts[1])
            s = get_api_settings()
            ext_apis = s.get("external_apis", [])
            
            if 0 <= ext_idx < len(ext_apis):
                ext_panel = ext_apis[ext_idx]
                url = ext_panel.get("url")
                key = ext_panel.get("key")
                
                payload = {'key': key, 'action': 'refill', 'order': order_id}
                r = session.post(url, data=payload, timeout=10)
                return r.json()
            return {"error": "External panel not configured"}

        payload = {'key': API_KEY, 'action': 'refill', 'order': order_id}
        r = session.post(API_URL, data=payload, timeout=10)
        return r.json()
    except Exception as e:
        return {"error": str(e)}

def get_provider_balance(url=None, key=None):
    """Provider balance in USD, or None if not configured / unreachable."""
    if url and not key:
        return None  # never send the main API key to another panel's URL
    url = url or API_URL
    key = key or API_KEY
    if not url or not key or key == 'YOUR_API_KEY':
        return None
    try:
        r = session.post(url, data={'key': key, 'action': 'balance'}, timeout=10)
        data = r.json()
        return float(data['balance']) if 'balance' in data else None
    except Exception as e:
        logging.error(f"Provider balance error: {e}")
        return None

def cancel_order(order_id):
    """Ask provider to cancel. Refund happens via order-status sync on 'canceled'."""
    try:
        order = _lookup_order(order_id)
        if not order or order.get("is_shadow"):
            return {"error": "Order not found"}
        sid = str(order.get("sid", ""))
        if sid.startswith("p2_"):
            return _p2_call('cancel', order_id)
        if sid.startswith("ext_"):
            parts = sid.split("_")
            ext_idx = int(parts[1])
            ext_apis = get_api_settings().get("external_apis", [])
            if 0 <= ext_idx < len(ext_apis):
                ext = ext_apis[ext_idx]
                r = session.post(ext.get("url"),
                                 data={'key': ext.get("key"), 'action': 'cancel',
                                       'order': order_id}, timeout=10)
                return r.json()
            return {"error": "External panel not configured"}
        r = session.post(API_URL, data={'key': API_KEY, 'action': 'cancel',
                                        'order': order_id}, timeout=10)
        return r.json()
    except Exception as e:
        return {"error": str(e)}
