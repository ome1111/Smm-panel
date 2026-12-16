"""
balance_alerts.py — low provider-balance alerting with anti-spam cooldown.

Pure logic + a tiny store interface, so it is unit-testable with fakes.
The store persists {ts, balance} of the last alert per provider label
(Mongo in production) so restarts do not reset the cooldown.

Rules:
- Alert at most once per COOLDOWN_SECONDS (24h) per provider.
- Re-alert sooner only if the balance dropped >= DROP_USD since last alert.
- Balance back at/above threshold clears state: next drop alerts immediately.
- Provider2 is only checked when genuinely configured with its own
  URL+key, distinct from the main provider (an unset Provider2 must NOT
  fall back to the main account and double-alert).
"""

COOLDOWN_SECONDS = 24 * 3600
DROP_USD = 1.0


def _norm_url(url):
    return (url or '').strip().rstrip('/').lower()


def configured_providers(main_url, main_key, p2_url, p2_key):
    """[(label, url, key)] for genuinely configured, distinct providers."""
    providers = []
    if (main_url or '').strip() and (main_key or '').strip():
        providers.append(('Main', main_url.strip(), main_key.strip()))
    if (p2_url or '').strip() and (p2_key or '').strip():
        same = (_norm_url(p2_url) == _norm_url(main_url)
                and p2_key.strip() == (main_key or '').strip())
        if not same:
            providers.append(('Provider2', p2_url.strip(), p2_key.strip()))
    # belt-and-braces: never the same (url, key) twice in one run
    seen, out = set(), []
    for label, url, key in providers:
        ident = (_norm_url(url), key)
        if ident not in seen:
            seen.add(ident)
            out.append((label, url, key))
    return out


def should_alert(prev, balance, now_ts, threshold,
                 cooldown=COOLDOWN_SECONDS, drop=DROP_USD):
    """prev = {'ts': epoch, 'balance': float} of last alert, or None."""
    if balance is None or balance >= threshold:
        return False
    if not prev:
        return True
    if now_ts - float(prev.get('ts', 0)) >= cooldown:
        return True
    return float(prev.get('balance', balance)) - balance >= drop


def check_low_balances(store, providers, balance_fn, alert_fn, now_ts,
                       threshold):
    """
    store: object with get(label)->dict|None, set(label, state), clear(label)
    balance_fn(url, key) -> float|None ; alert_fn(label, balance)
    Returns list of (label, balance) alerts sent.
    """
    sent = []
    for label, url, key in providers:
        bal = balance_fn(url, key)
        if bal is None:
            continue  # unreachable: keep state, don't alert, don't reset
        if bal >= threshold:
            store.clear(label)
            continue
        if should_alert(store.get(label), bal, now_ts, threshold):
            # claim cooldown before sending: a crash/restart mid-send
            # must not re-spam the admin
            store.set(label, {'ts': now_ts, 'balance': bal})
            alert_fn(label, bal)
            sent.append((label, bal))
    return sent
