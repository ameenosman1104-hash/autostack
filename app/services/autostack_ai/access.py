"""Who may open AutoStack AI, under the current single-login-per-shop model.

Live AutoStack has one login per shop, often shared with staff at the counter. Sales, debtor balances and
margins are owner information, so AutoStack AI adds its own gate without changing the login system:

1. Off by default. The owner turns it on in AutoStack AI, confirming the account password.
2. Owner code. When turning it on, the owner sets a separate code (at least 6 characters), stored only as a
   salted hash in the shop's settings table. Opening the page needs the code; it then stays unlocked for
   30 minutes in that browser session. Wrong codes are limited by the existing rate limiter.
3. Changing the code (account password required) locks every other session: the unlock is bound to the code's
   hash. A password change already signs other sessions out (account_security.session_is_current).
4. A platform administrator impersonating a shop may view the calculated figures for support, but cannot make
   AI requests: the shop is never charged and no shop data goes to the AI provider on an admin's behalf.

When staff roles are released, the "owner" test can use the role instead and the code can become optional.
"""
import hashlib
import hmac
import time

from flask import current_app, session
from flask_login import current_user
from werkzeug.security import check_password_hash, generate_password_hash

from ...tenant_db import get_setting, save_setting

ENABLED_SETTING = "ai_enabled"
CODE_SETTING = "ai_owner_code_hash"
UNLOCK_SECONDS = 30 * 60
CODE_MIN = 6
CODE_MAX = 64


class AccessError(ValueError):
    pass


def _key(tid):
    return f"ai_unlock_{tid}"


def _binding(code_hash):
    secret = (current_app.secret_key or "").encode()
    return hmac.new(secret, str(code_hash or "").encode(), hashlib.sha256).hexdigest()[:32]


def is_impersonating():
    return bool(getattr(current_user, "is_admin", False) and session.get("impersonate_id"))


def is_enabled(tid):
    return get_setting(tid, ENABLED_SETTING, "") == "1" and bool(get_setting(tid, CODE_SETTING, ""))


def is_unlocked(tid):
    if is_impersonating():
        return True
    held = session.get(_key(tid))
    if not isinstance(held, dict):
        return False
    if held.get("until", 0) < time.time():
        session.pop(_key(tid), None)
        return False
    return hmac.compare_digest(str(held.get("binding", "")), _binding(get_setting(tid, CODE_SETTING, "")))


def unlocked_minutes_left(tid):
    held = session.get(_key(tid)) or {}
    return max(0, int((held.get("until", 0) - time.time()) // 60))


def can_use_ai(tid):
    """AI requests: enabled, unlocked by the owner, and not an impersonating administrator."""
    return is_enabled(tid) and is_unlocked(tid) and not is_impersonating()


def _check_code_format(code, confirm):
    code = str(code or "")
    if len(code) < CODE_MIN:
        raise AccessError(f"The owner code must be at least {CODE_MIN} characters")
    if len(code) > CODE_MAX:
        raise AccessError(f"The owner code must be at most {CODE_MAX} characters")
    if code != str(confirm or ""):
        raise AccessError("The two owner codes do not match")
    return code


def check_account_password(password, account_row):
    password = str(password or "")
    return bool(password) and len(password) <= 1024 and check_password_hash(account_row["password_hash"], password)


def enable(tid, code, confirm):
    code = _check_code_format(code, confirm)
    code_hash = generate_password_hash(code)
    save_setting(tid, CODE_SETTING, code_hash)
    save_setting(tid, ENABLED_SETTING, "1")
    _unlock(tid, code_hash)


def change_code(tid, code, confirm):
    code = _check_code_format(code, confirm)
    code_hash = generate_password_hash(code)
    save_setting(tid, CODE_SETTING, code_hash)
    _unlock(tid, code_hash)          # this session stays open; every other session is now locked


def disable(tid):
    save_setting(tid, ENABLED_SETTING, "0")
    lock(tid)


def try_unlock(tid, code):
    code_hash = get_setting(tid, CODE_SETTING, "")
    code = str(code or "")
    if not code_hash or not code or len(code) > CODE_MAX or not check_password_hash(code_hash, code):
        return False
    _unlock(tid, code_hash)
    return True


def _unlock(tid, code_hash):
    session[_key(tid)] = {"until": time.time() + UNLOCK_SECONDS, "binding": _binding(code_hash)}


def lock(tid):
    session.pop(_key(tid), None)
