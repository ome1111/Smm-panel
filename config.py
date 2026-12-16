import os, secrets

def _require(name, val):
    if not val:
        raise RuntimeError(f'Missing required env var: {name}')
    return val


# --- SECRET KEYS (Render Env Variables) ---
# Render ড্যাশবোর্ডে Environment Variables সেকশনে এই ভ্যালুগুলো সেট করবেন।
BOT_TOKEN = os.environ.get('BOT_TOKEN', '')  # REQUIRED: set in Render env
API_KEY = os.environ.get('API_KEY', 'YOUR_API_KEY')
API_URL = os.environ.get('API_URL', 'https://1xpanel.com/api/v2')

# --- DATABASE URLS ---
MONGO_URL = os.environ.get('MONGO_URL', 'YOUR_MONGO_URL')

# 🔥 Redis URL (Hardcoded সরানো হয়েছে সিকিউরিটির জন্য)
REDIS_URL = os.environ.get('REDIS_URL', 'rediss://default:YOUR_PASSWORD@YOUR_HOST:6379')

# --- ADMIN PANEL SECURITY ---
ADMIN_PASSWORD = os.environ.get('ADMIN_PASSWORD', '')  # REQUIRED: set in Render env
SECRET_KEY = os.environ.get('SECRET_KEY', '')

# --- BUSINESS SETTINGS ---
# Render Environment এ ADMIN_ID অবশ্যই দিতে হবে
try:
    ADMIN_ID = int(os.environ.get('ADMIN_ID', '0'))
except ValueError:
    ADMIN_ID = 0

FORCE_SUB_CHANNEL = os.environ.get('FORCE_SUB_CHANNEL', '') 
PROOF_CHANNEL_ID = os.environ.get('PROOF_CHANNEL_ID', '')   

try:
    PROFIT_MARGIN = int(os.environ.get('PROFIT_MARGIN', '20'))  
    EXCHANGE_RATE = int(os.environ.get('EXCHANGE_RATE', '120')) 
except ValueError:
    PROFIT_MARGIN = 20
    EXCHANGE_RATE = 120

PAYMENT_NUMBER = os.environ.get('PAYMENT_NUMBER', '01700000000') 

# --- RENDER URL ---
RENDER_URL = os.environ.get('RENDER_EXTERNAL_URL', 'https://smm-panel-g8ab.onrender.com')

# --- BONUS SETTINGS ---
REF_BONUS = float(os.environ.get('REF_BONUS', '0.05'))
DAILY_BONUS = float(os.environ.get('DAILY_BONUS', '0.01'))
SUPPORT_USER = os.environ.get('SUPPORT_USER', '@YourAdminUsername')

# --- validate required secrets at startup ---
_require('BOT_TOKEN', BOT_TOKEN)
_require('ADMIN_PASSWORD', ADMIN_PASSWORD)
if not SECRET_KEY:
    SECRET_KEY = secrets.token_hex(32)  # random per restart if not set in env

# --- FEATURE PACK (features.py) — all optional, safe defaults ---
# VIP_PRICE_USD=5 VIP_DAYS=30 VIP_DISCOUNT_PCT=10
# ADMIN_2FA=0            (1 = Telegram OTP after admin password; off by default)
# PROVIDER2_URL= PROVIDER2_KEY=        (second SMM provider for price compare/balance alert)
# LOW_PROVIDER_BALANCE=5   (low-balance alert threshold; max 1 alert/24h/provider)
# REF_TIERS=0:5,10:7,50:10             (min verified refs : commission %)
# BKASH_VERIFY_URL= BKASH_VERIFY_TOKEN=   (optional gateway verify hook; unset = manual/SMS flow)
# NAGAD_VERIFY_URL= NAGAD_VERIFY_TOKEN=
# USDT_VERIFY_URL=  USDT_VERIFY_TOKEN=
# BACKUP_DIR=backups
# ANNOUNCE_CHANNEL_ID=          (channel auto-post for coupon/flash/new services; empty=off)
# INACTIVE_DAYS=7 INACTIVE_MAX_PER_RUN=100 INACTIVE_OFFER_TEXT=
# PROVIDER_ROUTING=1            (0 disables cheapest-provider routing)
