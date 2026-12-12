"""core.py - shared building blocks (file 1 of 3).

Settings, errors, input checking, rate limiting, the Firebase connection and
the request guard. Nothing in here depends on FastAPI, so it is easy to test.
Rule of thumb: the browser is never trusted. Every value is checked here.
"""

import json
import logging
import math
import os
import hashlib
import re
import secrets
import string
import threading
import time
import unicodedata

log = logging.getLogger("gonetwork")

# --------------------------------------------------------------------------- settings

DATABASE_URL = os.environ.get(
    "FIREBASE_DATABASE_URL",
    "https://ai-atricle-hackathon-project-default-rtdb.asia-southeast1.firebasedatabase.app",
)
CHECK_REVOKED = os.environ.get("CHECK_REVOKED", "1") != "0"  # reject tokens of logged-out/disabled users
MAX_BODY = 16 * 1024  # bytes; no request from our pages is ever bigger
# The single exception: product pictures are proxied through this API, so that one path takes
# image bytes. Everything else stays JSON-only and 16 KB.
UPLOAD_PATH = "/api/images/upload"
UPLOAD_MAX = 6 * 1024 * 1024  # bytes, enforced both on content-length and while reading
IP_LIMIT = (240, 60)  # per IP, per minute (best effort: memory is per serverless instance)

# Same list as the category dropdown on post.html
CATEGORIES = [
    "Electronics",
    "Mobile Phones & Accessories",
    "Computers & Accessories",
    "Cars & Car Accessories",
    "Bikes & Bike Accessories",
    "Home Appliances",
    "Furniture",
    "Construction Materials",
    "Clothing",
    "Agriculture",
    "Other",
]

# action -> [(max requests, per how many seconds), ...] counted per user, ALL must pass
LIMITS = {
    "any": [(240, 60)],  # every call a user makes
    "post": [(5, 600), (30, 86400)],
    "delete": [(30, 3600)],
    "interest": [(60, 60)],
    "profile": [(20, 3600)],
    "message": [(40, 60), (600, 86400)],
    "pair": [(15, 60)],  # messages to one single person
    "read": [(120, 60)],
    "matches": [(30, 60)],
    "edit": [(30, 3600)],
    "report": [(10, 3600)],
    "group": [(5, 3600), (20, 86400)],
    "join": [(30, 3600)],
    "gmessage": [(40, 60), (600, 86400)],
    # added with the dealer system
    "apply": [(3, 3600), (6, 86400)],  # dealer applications
    "upload": [(30, 3600), (120, 86400)],  # product pictures sent through this API
}

# --------------------------------------------------------------------------- errors


class ApiError(Exception):
    """An error shown to the user as one clear sentence."""

    status = 400

    def __init__(self, message, status=None):
        super().__init__(message)
        self.message = message
        if status is not None:
            self.status = status


class ValidationError(ApiError):
    status = 400


class Unauthorized(ApiError):
    status = 401


class Forbidden(ApiError):
    status = 403


class NotFound(ApiError):
    status = 404


class RateLimited(ApiError):
    status = 429


class ServiceUnavailable(ApiError):
    status = 503


# --------------------------------------------------------------------------- ids

_ALPHABET = string.digits + string.ascii_lowercase


def new_key():
    """Time-ordered id (newer sorts later), safe as a Firebase key."""
    ms = int(time.time() * 1000)
    stamp = ""
    while ms:
        ms, r = divmod(ms, 36)
        stamp = _ALPHABET[r] + stamp
    return "-" + stamp + "".join(secrets.choice(_ALPHABET) for _ in range(8))


def now_ms():
    return int(time.time() * 1000)


# --------------------------------------------------------------------------- validation

_UID = re.compile(r"[A-Za-z0-9]{6,128}")
_KEY = re.compile(r"[-_A-Za-z0-9]{1,64}")
_PATH = re.compile(r"[-_A-Za-z0-9]+(/[-_A-Za-z0-9]+)*")
_PHONE_CHARS = re.compile(r"[0-9+()\- ]+")
_PRICE = re.compile(r"\d{1,12}(\.\d{1,2})?")
# invisible characters that can fake or reorder text (zero-width space, BOM, bidi overrides)
_INVISIBLE = dict.fromkeys(
    [0x200B, 0x200E, 0x200F, 0x2060, 0xFEFF, *range(0x202A, 0x202F), *range(0x2066, 0x206A)]
)


def require_dict(data):
    if not isinstance(data, dict):
        raise ValidationError("Invalid request.")
    return data


def _clean(value, multiline):
    value = unicodedata.normalize("NFC", value).translate(_INVISIBLE)
    keep = {"\n", "\t"} if multiline else set()
    # drop control, surrogate, private-use and unassigned characters
    value = "".join(c for c in value if c in keep or unicodedata.category(c) not in ("Cc", "Cs", "Co", "Cn"))
    if multiline:
        value = value.replace("\r", "")
        value = re.sub(r"[ \t]+", " ", value)
        value = re.sub(r" ?\n ?", "\n", value)
        value = re.sub(r"\n{3,}", "\n\n", value)
    else:
        value = re.sub(r"\s+", " ", value)
    return value.strip()


def text(value, label, min_len=1, max_len=100, multiline=False, required=True):
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ValidationError(f"{label} must be text.")
    if len(value) > max_len * 4 + 100:  # refuse huge input before doing any work on it
        raise ValidationError(f"{label} must be at most {max_len} characters.")
    value = _clean(value, multiline)
    if not value:
        if required:
            raise ValidationError(f"{label} is required.")
        return ""
    if len(value) < min_len:
        raise ValidationError(f"{label} must be at least {min_len} characters.")
    if len(value) > max_len:
        raise ValidationError(f"{label} must be at most {max_len} characters.")
    return value


def price(value, label="Target price"):
    if isinstance(value, bool):
        raise ValidationError(f"{label} must be a number.")
    if isinstance(value, str):
        value = value.replace(",", "").strip()
        if not _PRICE.fullmatch(value):
            raise ValidationError(f"{label} must be a number.")
    elif not isinstance(value, (int, float)):
        raise ValidationError(f"{label} must be a number.")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValidationError(f"{label} must be a number.")
    if not math.isfinite(number) or number <= 0:
        raise ValidationError(f"{label} must be more than 0.")
    if number > 100_000_000:
        raise ValidationError(f"{label} is too large.")
    return max(1, int(round(number)))


def format_inr(amount):
    s = str(int(amount))
    if len(s) <= 3:
        return "₹" + s
    head, tail = s[:-3], s[-3:]
    head = re.sub(r"(\d)(?=(\d\d)+$)", r"\1,", head)
    return f"₹{head},{tail}"


def phone(value, required=False):
    value = text(value, "Phone number", max_len=20, required=required)
    if not value:
        return ""
    if not _PHONE_CHARS.fullmatch(value):
        raise ValidationError("Phone number can only have digits, spaces, + ( ) and -.")
    if not 7 <= len(re.sub(r"\D", "", value)) <= 15:
        raise ValidationError("Enter a valid phone number.")
    return value


def uid(value, label="User"):
    if not isinstance(value, str) or not _UID.fullmatch(value):
        raise ValidationError(f"{label} is not valid.")
    return value


def key(value, label="Post"):
    if not isinstance(value, str) or not _KEY.fullmatch(value):
        raise ValidationError(f"{label} is not valid.")
    return value


MAX_IMAGES = 6


def image_links(value):
    """Product pictures: short https links to our image host. Ownership is checked in logic.py."""
    if value in (None, ""):
        return []
    if not isinstance(value, list):
        raise ValidationError("Product images must be a list.")
    if len(value) > MAX_IMAGES:
        raise ValidationError(f"Add at most {MAX_IMAGES} product images.")
    out = []
    for raw in value:
        url = text(raw, "Image link", max_len=300)
        if not url.startswith("https://"):
            raise ValidationError("Image links must start with https://.")
        if url not in out:
            out.append(url)
    return out


def validate_post(data):
    data = require_dict(data)
    category = text(data.get("category"), "Category", max_len=60)
    if category not in CATEGORIES:
        raise ValidationError("Choose a category from the list.")
    return {
        "category": category,
        "product": text(data.get("product"), "Product name", min_len=2, max_len=80),
        "location": text(data.get("location"), "Location", min_len=2, max_len=80),
        "price": price(data.get("price")),
        "details": text(data.get("details"), "Post details", min_len=10, max_len=1000, multiline=True),
        "images": image_links(data.get("images")),
    }


def validate_profile(data):
    data = require_dict(data)
    return {
        "name": text(data.get("name"), "Name", min_len=2, max_len=60),
        "phone": phone(data.get("phone")),
        "business": text(data.get("business"), "Business name", max_len=80, required=False),
        "location": text(data.get("location"), "Location", min_len=2, max_len=80, required=False),
    }


def whole(value, label, lo, hi):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != int(value):
        raise ValidationError(f"{label} must be a whole number.")
    if not lo <= value <= hi:
        raise ValidationError(f"{label} must be between {lo} and {hi}.")
    return int(value)


def validate_group(data):
    data = require_dict(data)
    category = text(data.get("category"), "Category", max_len=60)
    if category not in CATEGORIES:
        raise ValidationError("Choose a category from the list.")
    minimum = whole(data.get("minMembers", 2), "Minimum members", 2, 1000)
    maximum = whole(data.get("maxMembers", 1000), "Maximum members", 2, 1000)
    if minimum > maximum:
        raise ValidationError("Minimum members can't be more than maximum members.")
    return {
        "category": category,
        "product": text(data.get("product"), "Product name", min_len=2, max_len=80),
        "location": text(data.get("location"), "Location", min_len=2, max_len=80),
        "price": price(data.get("price")),
        "details": text(data.get("details"), "Details", min_len=10, max_len=1000, multiline=True),
        "min": minimum,
        "max": maximum,
        "days": whole(data.get("deadlineDays", 14), "Deadline (days)", 1, 90),
    }


def validate_message(data):
    data = require_dict(data)
    out = {
        "to": uid(data.get("to"), "Recipient"),
        "text": text(data.get("text"), "Message", max_len=1000, multiline=True),
        "post": None,
    }
    if data.get("post"):
        out["post"] = key(data.get("post"))
    return out


# --------------------------------------------------------------------------- rate limits


def hit(store, user_id, name, rules=None):
    """Count one request in every window of `name`. Raises RateLimited when too fast.

    Counters live in the database, so they work across serverless instances - but a plain
    read-then-write is *not* safe under concurrency: two instances can read the same `count`,
    both see room, both write `count + 1`, and one request is counted twice-free. Two steps keep
    that honest:

      * in-process serialisation, so one instance never races itself when two requests for the
        same person arrive together,
      * a per-window transaction (compare-and-set on the counter), so two instances cannot both
        win the same slot: the loser re-runs `bump` with the fresh value and is rejected by the
        limit check if it lost.

    Every window is a separate counter and therefore a separate transaction; the multi-path write
    used before is gone, because it could not be made atomic. If the database refuses to run a
    transaction, the request is refused rather than silently let through.
    """
    now = int(time.time())
    windows = list(rules or LIMITS[name])

    for limit, window in windows:
        path = f"rateLimits/{user_id}/{name}/{window}"

        def bump(current, window=window):
            current = current if isinstance(current, dict) else {}
            if now - int(current.get("start", 0) or 0) >= window:
                current = {"start": now, "count": 0}
            current["count"] = int(current.get("count", 0) or 0) + 1
            return current

        result = _bump_once(store, path, bump, user_id, name)
        if not isinstance(result, dict):
            raise ServiceUnavailable("Service is busy. Please try again in a moment.")
        if result["count"] > limit:
            wait = max(1, window - (now - int(result["start"])))
            raise RateLimited(f"Too many requests. Please wait {wait} seconds and try again.")


# Per-process lock around the counters. A serverless instance handles one request at a time in
# practice, but FastAPI can interleave them, and a thread pool is enough for that. The lock is
# shared, the critical section is one database transaction, and it never spans two windows.
_RATE_LOCK = threading.Lock()


def _bump_once(store, path, bump, user_id, name):
    """One transactional increment, retried briefly if the database is momentarily busy."""
    del user_id, name  # kept for a readable call site / future logging
    attempts = 3
    with _RATE_LOCK:
        for attempt in range(attempts):
            try:
                return store.transaction(path, bump)
            except RateLimited:
                raise
            except ApiError:
                raise
            except Exception:
                if attempt == attempts - 1:
                    log.exception("Rate limit counter could not be updated")
                    raise ServiceUnavailable("Service is busy. Please try again in a moment.")
                time.sleep(0.05 * (attempt + 1))
    return None


# --------------------------------------------------------------------------- Firebase

# --------------------------------------------------------------------------- token cache
# verify_id_token(..., check_revoked=True) fetches the *user record* from Google on every call:
# a whole extra internet round trip per request. The verdict is therefore remembered for a short
# while, but only in a way that cannot outlive the token itself or an administrative change:
#
#   * the signature, the issuer, the audience and the expiry are checked by Firebase on every
#     request that actually verifies; an entry is only reused while the token is unexpired, and
#     the check re-runs at least once per TOKEN_TTL seconds (0 disables the cache entirely),
#   * an entry is stored against the token's SHA-256, never the token, and is dropped the moment
#     the token expires, so no credential is kept around longer than its own lifetime,
#   * logout, revocation, disabling or an admin change can clear it explicitly (forget_token /
#     forget_user), so the next look at that account goes back to Google,
#   * failures are never cached: a bad token is re-checked every time it is presented.
TOKEN_TTL = max(0, int(os.environ.get("TOKEN_CACHE_SECONDS", "60")))
_TOKEN_CACHE = {}
_TOKEN_CACHE_MAX = 2000
_TOKEN_PRUNE_EVERY = 256  # entries examined per prune pass, so the sweep stays cheap


def _token_key(token):
    """The cache key is a digest: the raw credential never sits in a process-wide dict."""
    return hashlib.sha256(token.encode()).hexdigest()


def _prune_tokens(now):
    """Forget everything that has expired. Called cheaply on the way past."""
    for key in [k for k, v in _TOKEN_CACHE.items() if v["until"] <= now][: _TOKEN_PRUNE_EVERY]:
        _TOKEN_CACHE.pop(key, None)


def _cached_verification(token, verify):
    """Return the verified payload, calling `verify` at most once per TOKEN_TTL per token."""
    if TOKEN_TTL <= 0:
        return verify()
    now = time.time()
    key = _token_key(token)
    entry = _TOKEN_CACHE.get(key)

    # A cached verdict is only usable while it is both fresh (TTL) and still inside the life of
    # the token itself. `exp` is checked here too, so a token that expires between verifications
    # is never accepted because of a cache entry.
    if entry and entry["until"] > now:
        return entry["payload"]

    payload = verify()
    expires_at = payload.get("exp") if isinstance(payload, dict) else None
    if not isinstance(expires_at, (int, float)):
        return payload  # nothing to base a lifetime on: verify again next time, cache nothing
    until = min(now + TOKEN_TTL, float(expires_at))
    if until <= now:
        return payload  # the token is already at its expiry: do not remember anything
    if len(_TOKEN_CACHE) >= _TOKEN_CACHE_MAX:
        _prune_tokens(now)
        if len(_TOKEN_CACHE) >= _TOKEN_CACHE_MAX:  # still full: everything in it is fresh
            _TOKEN_CACHE.clear()
    _TOKEN_CACHE[key] = {"until": until, "uid": payload.get("uid"), "payload": payload}
    return payload


def forget_token(token):
    """Drop one cached verdict (used when a token is rejected, or the holder logs out)."""
    _TOKEN_CACHE.pop(_token_key(token), None)


def forget_user(user_id):
    """Drop every cached verdict for one account (revoked, disabled, or made/removed admin)."""
    if not isinstance(user_id, str):
        return
    for key in [k for k, v in _TOKEN_CACHE.items() if v.get("uid") == user_id]:
        _TOKEN_CACHE.pop(key, None)


_app = None


def get_app():
    """Connect to Firebase once. The secret key comes from environment variables only."""
    global _app
    if _app is not None:
        return _app
    try:
        import firebase_admin
        from firebase_admin import credentials

        raw = os.environ.get("FIREBASE_SERVICE_ACCOUNT")
        path = os.environ.get("FIREBASE_SERVICE_ACCOUNT_FILE")
        if raw:
            cred = credentials.Certificate(json.loads(raw))
        elif path:
            cred = credentials.Certificate(path)
        else:
            raise RuntimeError("FIREBASE_SERVICE_ACCOUNT is not set")
        _app = firebase_admin.initialize_app(cred, {"databaseURL": DATABASE_URL})
    except Exception:
        log.exception("Firebase setup failed")  # details go to the server log, never to the user
        raise ServiceUnavailable("The server is not set up correctly yet.")
    return _app


def safe_path(path):
    """Defence in depth: only plain a-z 0-9 - _ segments ever reach the database."""
    if not isinstance(path, str) or len(path) > 300 or not _PATH.fullmatch(path):
        raise ValidationError("Invalid request.")
    return path


class FirebaseStore:
    """The only door to the database. logic.py uses these methods, tests swap in a fake."""

    def __init__(self):
        get_app()

    def _run(self, fn):
        try:
            return fn()
        except ApiError:
            raise
        except Exception:
            log.exception("Database error")
            raise ServiceUnavailable("Service is busy. Please try again in a moment.")

    def get(self, path):
        from firebase_admin import db

        return self._run(lambda: db.reference(safe_path(path)).get())

    def set(self, path, value):
        from firebase_admin import db

        self._run(lambda: db.reference(safe_path(path)).set(value))

    def update(self, updates):
        """Several paths at once, all or nothing. A value of None deletes that path."""
        from firebase_admin import db

        for p in updates:
            safe_path(p)
        self._run(lambda: db.reference("/").update(updates))

    def delete(self, path):
        from firebase_admin import db

        self._run(lambda: db.reference(safe_path(path)).delete())

    def transaction(self, path, fn):
        from firebase_admin import db

        return self._run(lambda: db.reference(safe_path(path)).transaction(fn))

    def count(self, path):
        """How many records are under this path? Reads keys only (shallow), not the values.

        Exact, and cheap enough to call on every dashboard refresh - unlike downloading the table.
        """
        from firebase_admin import db

        node = self._run(lambda: db.reference(safe_path(path)).get(shallow=True))
        return len(node) if isinstance(node, dict) else 0

    def recent(self, path, count):
        from firebase_admin import db

        return (
            self._run(
                lambda: db.reference(safe_path(path)).order_by_child("created").limit_to_last(count).get()
            )
            or {}
        )


_store = None


def get_store():
    global _store
    if _store is None:
        _store = FirebaseStore()
    return _store


# --------------------------------------------------------------------------- accounts


def verify_token(header):
    """Who is calling? Checks the Firebase login token from 'Authorization: Bearer <token>'."""
    if not isinstance(header, str) or len(header) > 4096:
        raise Unauthorized("Please log in first.")
    parts = header.split(" ")
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1]:
        raise Unauthorized("Please log in first.")
    get_app()
    from firebase_admin import auth

    token = parts[1]

    def check():  # the one place the token is actually verified
        return auth.verify_id_token(token, check_revoked=CHECK_REVOKED)

    try:
        # The signature and expiry are always checked; only the revoked/disabled lookup is
        # remembered for TOKEN_TTL seconds (see _cached_verification above).
        decoded = _cached_verification(token, check)
    except auth.RevokedIdTokenError:
        forget_token(token)
        raise Unauthorized("Your session ended. Please log in again.")
    except auth.UserDisabledError:
        forget_token(token)
        raise Forbidden("This account has been disabled.")
    except (auth.ExpiredIdTokenError, auth.InvalidIdTokenError, ValueError):
        forget_token(token)
        raise Unauthorized("Your login has expired. Please log in again.")
    except auth.CertificateFetchError:
        log.exception("Could not fetch Google certificates")
        raise ServiceUnavailable("Service is busy. Please try again in a moment.")
    except Exception:
        log.exception("Token check failed")
        raise Unauthorized("Your login has expired. Please log in again.")
    user_id = decoded.get("uid")
    if not isinstance(user_id, str) or not _UID.fullmatch(user_id):
        raise Unauthorized("Your login has expired. Please log in again.")
    return {
        "uid": user_id,
        "email": str(decoded.get("email") or "")[:200],
        "name": str(decoded.get("name") or "")[:100],
        # Firebase custom claim, set only by this backend after the admin proves ADMIN_PASSWORD.
        "admin": decoded.get("admin") is True,
    }


def lookup_user(user_id):
    """Does this account exist (and is it enabled)? Returns its name/email, or None."""
    get_app()
    from firebase_admin import auth

    try:
        record = auth.get_user(uid(user_id))
    except auth.UserNotFoundError:
        return None
    except ApiError:
        raise
    except Exception:
        log.exception("User lookup failed")
        raise ServiceUnavailable("Service is busy. Please try again in a moment.")
    if record.disabled:
        return None
    return {"name": record.display_name or "", "email": record.email or ""}


def set_admin_claim(user_id, is_admin):
    """Grant or take away the admin custom claim. Only dealer.py calls this, after a real check."""
    get_app()
    from firebase_admin import auth

    try:
        auth.set_custom_user_claims(uid(user_id), {"admin": True} if is_admin else None)
        forget_user(user_id)  # a promotion or demotion takes effect on the very next request
    except ApiError:
        raise
    except Exception:
        log.exception("Could not change the admin claim")
        raise ServiceUnavailable("Service is busy. Please try again in a moment.")


def disable_account(user_id):
    """Disable a login. Reversible from Firebase Auth, and it keeps the audit trail intact."""
    get_app()
    from firebase_admin import auth

    try:
        auth.update_user(uid(user_id), disabled=True)
        auth.revoke_refresh_tokens(uid(user_id))
        forget_user(user_id)  # the disabled account stops working immediately, not in 60 s
    except auth.UserNotFoundError:
        return False
    except ApiError:
        raise
    except Exception:
        log.exception("Could not disable the account")
        raise ServiceUnavailable("Service is busy. Please try again in a moment.")
    return True


def set_display_name(user_id, name):
    get_app()
    from firebase_admin import auth

    auth.update_user(uid(user_id), display_name=name)
    forget_user(user_id)  # the token's name claim is stale now; re-read it on the next request


class _BodyTooLarge(Exception):
    """Raised while reading a request body that passed the size cap mid-stream.

    Internal: it never leaves this module, and it carries no message, so nothing internal can
    leak to a client. The Guard turns it into a plain 413.
    """


# --------------------------------------------------------------------------- request guard

_API_HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"cache-control", b"no-store"),
    (b"content-security-policy", b"default-src 'none'; frame-ancestors 'none'"),
]
_PAGE_HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"strict-origin-when-cross-origin"),
]


class Guard:
    """ASGI middleware that wraps the whole app. Before any route runs it:
    limits body size, requires JSON, throttles per IP; after, it adds security
    headers and turns any crash into a clean JSON 500 with a request id."""

    def __init__(self, app):
        self.app = app
        self._ips = {}

    def _ip_throttled(self, scope):
        headers = dict(scope.get("headers") or [])
        raw = headers.get(b"x-real-ip") or headers.get(b"x-forwarded-for", b"").split(b",")[0]
        ip = raw.strip().decode("latin-1")[:64] or (scope.get("client") or ("?",))[0]
        now, (limit, window) = time.time(), IP_LIMIT
        if len(self._ips) > 5000:
            self._ips = {k: v for k, v in self._ips.items() if now - v[0] < window}
        start, count = self._ips.get(ip, (now, 0))
        if now - start >= window:
            start, count = now, 0
        self._ips[ip] = (start, count + 1)
        return count + 1 > limit

    @staticmethod
    async def _reply(send, status, detail, rid, api=True):
        body = json.dumps({"detail": detail}).encode()
        headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        rid = secrets.token_hex(6)
        api = scope.get("path", "").startswith("/api/")
        started = False

        async def send_wrapped(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                names = {n.lower() for n, _ in message.get("headers", [])}
                extra = [(n, v) for n, v in (_API_HEADERS if api else _PAGE_HEADERS) if n not in names]
                if api:
                    extra.append((b"x-request-id", rid.encode()))
                message = {**message, "headers": [*message.get("headers", []), *extra]}
            await send(message)

        try:
            if api:
                early, limit = self._precheck(scope)
                if early:
                    await self._reply(send_wrapped, early[0], early[1], rid)
                    return
                receive = self._limited(receive, limit, _BodyTooLarge)
            await self.app(scope, receive, send_wrapped)
        except _BodyTooLarge:
            # the client streamed more than the cap allows (a lying content-length, or no length
            # at all): answer honestly instead of letting the route see an empty body
            if not started:
                await self._reply(send_wrapped, 413, "Request is too large.", rid)
        except Exception:
            log.exception("Unhandled error (request %s)", rid)
            if not started:
                msg = f"Something went wrong on our side. Please try again. (ref {rid})"
                await self._reply(send_wrapped, 500, msg, rid)

    def _precheck(self, scope):
        """Refuse bad requests before any code runs. Returns (error or None, body limit)."""
        headers = dict(scope.get("headers") or [])
        if self._ip_throttled(scope):
            return (429, "Too many requests. Please slow down."), MAX_BODY
        if scope["method"] != "POST":
            return None, MAX_BODY

        ctype = headers.get(b"content-type", b"").split(b";")[0].strip().lower()
        if scope.get("path") == UPLOAD_PATH:
            # pictures only, and a bigger cap that applies to this path alone
            if not ctype.startswith(b"image/"):
                return (415, "Send a picture."), UPLOAD_MAX
            limit = UPLOAD_MAX
        else:
            if ctype != b"application/json":
                return (415, "Send JSON."), MAX_BODY
            limit = MAX_BODY

        length = headers.get(b"content-length")
        if length is not None:
            if not length.isdigit():
                return (400, "Invalid request."), limit
            if int(length) > limit:
                return (413, "Request is too large."), limit
        return None, limit

    @staticmethod
    def _limited(receive, limit=MAX_BODY, on_overflow=None):
        """Stops reading when a body (chunked, or one whose content-length lied) passes `limit`.

        The first chunk that crosses the cap is refused outright instead of being swallowed: the
        earlier version handed the route an empty body, so the caller saw "Invalid request."
        instead of the honest "Request is too large.". Nothing over the cap ever reaches a handler
        either way - this only changes which error the client is told.
        """
        total = 0
        refused = False

        async def inner():
            nonlocal total, refused
            if refused:  # already refused: keep the stream closed without buffering more
                return {"type": "http.request", "body": b"", "more_body": False}
            message = await receive()
            if message["type"] == "http.request":
                total += len(message.get("body", b""))
                if total > limit:
                    refused = True
                    if on_overflow is not None:
                        raise on_overflow
                    return {"type": "http.request", "body": b"", "more_body": False}
            return message

        return inner
