import hashlib
import hmac
import json
import logging
import os
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal, Optional

import psycopg2.errors
from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from starlette.middleware.sessions import SessionMiddleware

from auth import (
    DUMMY_PASSWORD_HASH,
    clear_user_session,
    get_required_session_secret,
    get_session_user_id,
    hash_password,
    require_authenticated_user_id,
    start_user_session,
    validate_email,
    validate_password,
    validate_username,
    verify_password,
)
from database import (
    add_checkin,
    admin_delete_user,
    admin_list_users,
    assign_unowned_checkins,
    count_push_subscriptions,
    create_user,
    create_vault,
    delete_checkin,
    delete_push_subscription,
    get_all_checkins,
    get_checkin_by_id,
    get_last_checkin_time,
    get_push_subscriptions,
    get_setting,
    get_unowned_checkin_count,
    get_user_by_id,
    get_user_by_username,
    get_vault,
    has_users,
    init_db,
    list_pulses,
    set_setting,
    set_user_admin,
    set_user_email,
    update_checkin,
    update_vault,
    upsert_push_subscription,
)
from push import is_configured as push_is_configured
from push import public_key as push_public_key
from push import send_to_user, validate_subscription
from ratelimit import RateLimiter
import dashboard
import emailer
import habits
import planner
import todos
from scheduler import ALERT_REPEAT_MINUTES, DEADLINE_HOURS, is_deadline_exceeded, run_tick
from storage import delete_image, download_image, get_signed_url, upload_image

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
NO_STORE = {"Cache-Control": "no-store"}


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    bootstrap_legacy_user_if_needed()
    bootstrap_admin_if_configured()
    if not push_is_configured():
        logger.warning("Web Push is not configured: set VAPID_PRIVATE_KEY and VAPID_SUBJECT (see README)")

    scheduler = BackgroundScheduler()
    tick_minutes = max(1, int(os.getenv("TICK_MINUTES", "5")))
    scheduler.add_job(
        run_tick,
        "interval",
        minutes=tick_minutes,
        kwargs={"source": "scheduler"},
        coalesce=True,
        max_instances=1,
    )
    # Catch up immediately after a cold start; a free host that slept missed its ticks.
    scheduler.add_job(run_tick, "date", kwargs={"source": "startup"})
    scheduler.start()
    try:
        yield
    finally:
        scheduler.shutdown()


app = FastAPI(lifespan=lifespan)
app.add_middleware(
    SessionMiddleware,
    secret_key=get_required_session_secret(),
    session_cookie="man_switch_session",
    max_age=int(os.getenv("SESSION_MAX_AGE_SECONDS", "43200")),
    same_site="lax",
    https_only=os.getenv("SESSION_HTTPS_ONLY", "false").lower() == "true",
)


ALLOWED_CATEGORIES = {"journal", "important", "task"}
PULSE_CATEGORY = "pulse"  # hold-to-confirm check-ins; never created through /checkin
PULSE_LOOKBACK_DAYS = 60
MAX_IMAGE_SIZE = 5 * 1024 * 1024  # 5 MB of photo; the browser enforces this before encrypting
ENCRYPTION_OVERHEAD = 1024  # headroom for the magic bytes, IV and auth tag added by encryption
MAX_ENCRYPTED_IMAGE_SIZE = MAX_IMAGE_SIZE + ENCRYPTION_OVERHEAD
IMAGE_MAGIC = b"MSE1"  # first bytes of every encrypted photo (see static/vault.js)
MIN_ENCRYPTED_IMAGE_SIZE = len(IMAGE_MAGIC) + 12 + 16  # magic + IV + auth tag
# Notes are encrypted in the browser, which enforces the 2000-character limit. The server can only
# bound the ciphertext: 2000 characters is at most 8000 UTF-8 bytes, about 10.7k base64 characters.
MAX_ENCRYPTED_NOTE_LENGTH = 16000
ENCRYPTED_NOTE_RE = re.compile(r"^v1\.[A-Za-z0-9_-]{16}\.[A-Za-z0-9_-]{22,}$")
VAULT_MIN_ITERATIONS = 300_000
VAULT_MAX_ITERATIONS = 10_000_000
WRAPPED_KEY_PATTERN = r"^v1\.[A-Za-z0-9_-]{16}\.[A-Za-z0-9_-]{64}$"
MAX_DEVICES_PER_USER = 10


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------

ip_limiter = RateLimiter(300, 60)             # every request, per IP
login_ip_limiter = RateLimiter(30, 600)       # login attempts, per IP
login_fail_ip_user = RateLimiter(8, 900)      # failed logins, per IP + username
login_fail_user = RateLimiter(40, 900)        # failed logins, per username (any IP)
register_limiter = RateLimiter(5, 3600)       # registrations, per IP
write_limiter = RateLimiter(60, 60)           # create/edit/delete entries, per user
push_sub_limiter = RateLimiter(20, 3600)      # subscribing devices, per user
push_test_limiter = RateLimiter(5, 600)       # test notifications, per user
cron_fail_limiter = RateLimiter(10, 300)      # wrong cron keys, per IP
email_change_limiter = RateLimiter(10, 3600)  # changing the account email, per user
vault_change_limiter = RateLimiter(10, 3600)  # changing the encryption key wrap, per user


def client_ip(request: Request) -> str:
    """Best-effort real client IP.

    Behind a reverse proxy (Render) every connection comes from the proxy, so the
    client address is read from X-Forwarded-For. TRUSTED_PROXY_HOPS is how many
    proxies append to it; the entry that many places from the END is the client, which
    a caller can't forge. Set it to 0 when running without a proxy. The admin page
    shows what the app currently detects so you can check it.
    """
    hops = int(os.getenv("TRUSTED_PROXY_HOPS", "1"))
    if hops > 0:
        parts = [p.strip() for p in request.headers.get("x-forwarded-for", "").split(",") if p.strip()]
        if len(parts) >= hops:
            return parts[-hops]
    return request.client.host if request.client else "unknown"


def _too_many(retry_after: int):
    return HTTPException(
        status_code=429,
        detail=f"Too many requests. Try again in {retry_after} seconds.",
        headers={"Retry-After": str(retry_after)},
    )


def enforce(limiter: RateLimiter, key: str):
    allowed, retry_after = limiter.hit(key)
    if not allowed:
        raise _too_many(retry_after)


@app.middleware("http")
async def global_rate_limit(request: Request, call_next):
    path = request.url.path
    if path == "/health" or path.startswith("/internal/"):
        return await call_next(request)
    allowed, retry_after = ip_limiter.hit(client_ip(request))
    if not allowed:
        return JSONResponse(
            {"detail": f"Too many requests. Try again in {retry_after} seconds."},
            status_code=429,
            headers={"Retry-After": str(retry_after)},
        )
    return await call_next(request)


# ---------------------------------------------------------------------------
# Startup bootstrap
# ---------------------------------------------------------------------------


def _get_legacy_credentials():
    direct_user = os.getenv("BASIC_AUTH_USER")
    direct_pass = os.getenv("BASIC_AUTH_PASS")
    if direct_user and direct_pass:
        return direct_user, direct_pass

    indexed_user = os.getenv("BASIC_AUTH_USER_1")
    indexed_pass = os.getenv("BASIC_AUTH_PASS_1")
    if indexed_user and indexed_pass:
        return indexed_user, indexed_pass

    return None, None


def bootstrap_legacy_user_if_needed():
    if has_users():
        return

    username, password = _get_legacy_credentials()
    if not username or not password:
        return

    user = create_user(
        validate_username(username),
        hash_password(validate_password(password)),
    )

    if get_unowned_checkin_count() > 0:
        assign_unowned_checkins(user["id"])


def bootstrap_admin_if_configured():
    """Create or promote the owner's admin account from ADMIN_USERNAME / ADMIN_PASSWORD.

    Needed because free hosting has no shell. An existing account is only promoted if
    ADMIN_PASSWORD matches its password, so nobody can claim admin by registering the
    name first.
    """
    username = os.getenv("ADMIN_USERNAME")
    password = os.getenv("ADMIN_PASSWORD")
    if not username or not password:
        return
    try:
        username = validate_username(username)
        password = validate_password(password)
    except HTTPException as exc:
        logger.error("ADMIN_USERNAME/ADMIN_PASSWORD rejected: %s", exc.detail)
        return

    user = get_user_by_username(username)
    if user is None:
        create_user(username, hash_password(password), is_admin=True)
        logger.info("Created admin account %r", username)
    elif not user["is_admin"]:
        if verify_password(password, user["password_hash"]):
            set_user_admin(user["id"], True)
            logger.info("Promoted existing account %r to admin", username)
        else:
            logger.error(
                "Account %r exists but ADMIN_PASSWORD does not match its password; not promoting", username
            )


def registration_open() -> bool:
    if not has_users():
        return True
    stored = get_setting("registration_open")
    if stored is None:
        return os.getenv("REGISTRATION_OPEN", "true").lower() == "true"
    return stored == "true"


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


def get_current_user(request: Request):
    user_id = require_authenticated_user_id(request)
    user = get_user_by_id(user_id)
    if not user:
        clear_user_session(request)
        raise HTTPException(status_code=401, detail="Session expired")
    return user


def get_admin_user(user=Depends(get_current_user)):
    if not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admin only")
    return user


@app.get("/auth/config")
def auth_config():
    return {"registration_open": registration_open()}


@app.post("/auth/register")
def register(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    confirm_password: str = Form(...),
    email: str = Form(""),
):
    enforce(register_limiter, client_ip(request))

    normalized_username = validate_username(username)
    validated_password = validate_password(password)
    validated_email = validate_email(email)  # optional: empty means none

    if validated_password != confirm_password:
        raise HTTPException(status_code=422, detail="Passwords do not match")

    if not registration_open():
        raise HTTPException(status_code=403, detail="Registration is closed")

    if get_user_by_username(normalized_username):
        raise HTTPException(status_code=409, detail="Username already exists")

    is_first_user = not has_users()
    try:
        user = create_user(normalized_username, hash_password(validated_password), email=validated_email)
    except psycopg2.errors.UniqueViolation:
        # Lost a race with a concurrent registration of the same name.
        raise HTTPException(status_code=409, detail="Username already exists")

    if is_first_user and get_unowned_checkin_count() > 0:
        assign_unowned_checkins(user["id"])

    start_user_session(request, user["id"])
    return {
        "status": "registered",
        "user": {
            "id": user["id"],
            "username": user["username"],
            "is_admin": bool(user.get("is_admin")),
            "email": user.get("email"),
        },
    }


@app.post("/auth/login")
def login(request: Request, username: str = Form(...), password: str = Form(...)):
    ip = client_ip(request)
    enforce(login_ip_limiter, ip)

    normalized_username = validate_username(username)
    name_key = normalized_username.lower()
    ip_user_key = f"{ip}|{name_key}"
    for limiter, key in ((login_fail_ip_user, ip_user_key), (login_fail_user, name_key)):
        allowed, retry_after = limiter.check(key)
        if not allowed:
            raise _too_many(retry_after)

    user = get_user_by_username(normalized_username)

    # Always run one password verification so timing doesn't reveal whether the user exists.
    password_ok = verify_password(password, user["password_hash"] if user else DUMMY_PASSWORD_HASH)
    if not user or not password_ok:
        login_fail_ip_user.record(ip_user_key)
        login_fail_user.record(name_key)
        raise HTTPException(status_code=401, detail="Incorrect username or password")

    login_fail_ip_user.reset(ip_user_key)
    start_user_session(request, user["id"])
    return {
        "status": "logged_in",
        "user": {
            "id": user["id"],
            "username": user["username"],
            "is_admin": bool(user.get("is_admin")),
            "email": user.get("email"),
        },
    }


@app.post("/auth/logout")
def logout(request: Request):
    clear_user_session(request)
    return {"status": "logged_out"}


@app.get("/auth/me")
def me(user=Depends(get_current_user)):
    return {"authenticated": True, "user": user}


class EmailIn(BaseModel):
    email: Optional[str] = Field(None, max_length=254)


@app.put("/auth/email")
def update_email(body: EmailIn, user=Depends(get_current_user)):
    """Set, change or (with an empty value) remove the account email. The calendar needs one."""
    enforce(email_change_limiter, f"user:{user['id']}")
    cleaned = validate_email(body.email)
    set_user_email(user["id"], cleaned)
    return {"email": cleaned}


# ---------------------------------------------------------------------------
# Check-ins
# ---------------------------------------------------------------------------


def _validated_category(category: str) -> str:
    if category not in ALLOWED_CATEGORIES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid category. Allowed: {', '.join(sorted(ALLOWED_CATEGORIES))}",
        )
    return category


def _validated_encrypted_note(note: str) -> str:
    """Journal text must arrive already encrypted by the browser; the server stores it as-is."""
    cleaned = (note or "").strip()
    if len(cleaned) > MAX_ENCRYPTED_NOTE_LENGTH:
        raise HTTPException(status_code=422, detail="Entry is too long")
    if not ENCRYPTED_NOTE_RE.match(cleaned):
        raise HTTPException(
            status_code=422,
            detail="Entries must be end-to-end encrypted. Reload the page, unlock your journal and try again.",
        )
    return cleaned


def _sniff_image_type(data: bytes):
    """Identify an image from its magic bytes (used when serving photos saved before encryption existed)."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


async def _read_encrypted_image(image):
    """Return the bytes of an uploaded encrypted photo, or None if none was sent.

    The server can't look inside, so it checks only the envelope: the magic header the browser's
    encryption adds. That also rejects a plain image sent by an outdated page.
    """
    if not image or not image.filename:
        return None
    # Read one byte past the limit so oversized uploads are rejected without buffering them fully.
    data = await image.read(MAX_ENCRYPTED_IMAGE_SIZE + 1)
    if len(data) > MAX_ENCRYPTED_IMAGE_SIZE:
        raise HTTPException(status_code=400, detail="Image exceeds 5 MB limit")
    if len(data) < MIN_ENCRYPTED_IMAGE_SIZE or not data.startswith(IMAGE_MAGIC):
        raise HTTPException(
            status_code=400,
            detail="Photos must be end-to-end encrypted. Reload the page, unlock your journal and try again.",
        )
    return data


# The endpoints below are `async` only to read the upload. All blocking work
# (Postgres, Supabase) is pushed to the threadpool so it can't stall the event loop.


@app.post("/checkin")
async def checkin(
    note: str = Form(...),
    category: str = Form("journal"),
    image: UploadFile = File(None),
    user=Depends(get_current_user),
):
    enforce(write_limiter, f"user:{user['id']}")
    category = _validated_category(category)
    note = _validated_encrypted_note(note)

    image_path = None
    uploaded = await _read_encrypted_image(image)
    if uploaded:
        image_path = await run_in_threadpool(upload_image, uploaded, "application/octet-stream", category)

    try:
        await run_in_threadpool(add_checkin, user["id"], note, category, image_path, True, image_path is not None)
    except Exception:
        if image_path:
            await run_in_threadpool(delete_image, image_path)  # don't orphan the upload
        raise
    return {"status": "checked in"}


@app.put("/checkin/{checkin_id}")
async def edit_checkin(
    checkin_id: int,
    note: str = Form(...),
    category: str = Form("journal"),
    remove_image: bool = Form(False),
    if_rev: Optional[int] = Form(None),
    image: UploadFile = File(None),
    user=Depends(get_current_user),
):
    """if_rev: apply only if the entry is still at this revision (used when the browser re-encrypts older
    entries, so a conversion can never overwrite an edit made in the meantime)."""
    enforce(write_limiter, f"user:{user['id']}")
    category = _validated_category(category)
    note = _validated_encrypted_note(note)

    existing = await run_in_threadpool(get_checkin_by_id, checkin_id, user["id"])
    if not existing:
        raise HTTPException(status_code=404, detail="Checkin not found")
    if if_rev is not None and existing[7] != if_rev:
        raise HTTPException(status_code=409, detail="This entry changed since it was read")
    old_image_path = existing[3]

    new_image_path = None
    uploaded = await _read_encrypted_image(image)
    if uploaded:
        new_image_path = await run_in_threadpool(upload_image, uploaded, "application/octet-stream", category)

    try:
        updated = await run_in_threadpool(
            update_checkin, checkin_id, user["id"], note, category, new_image_path, remove_image,
            True, new_image_path is not None, if_rev,
        )
    except Exception:
        if new_image_path:
            await run_in_threadpool(delete_image, new_image_path)
        raise

    if not updated:
        if new_image_path:
            await run_in_threadpool(delete_image, new_image_path)
        if if_rev is not None:
            raise HTTPException(status_code=409, detail="This entry changed since it was read")
        raise HTTPException(status_code=404, detail="Checkin not found")

    # Only drop the old image once the database no longer points at it.
    if old_image_path and (new_image_path or remove_image):
        await run_in_threadpool(delete_image, old_image_path)

    return {"status": "updated"}


@app.delete("/checkin/{checkin_id}")
def delete_checkin_endpoint(checkin_id: int, user=Depends(get_current_user)):
    enforce(write_limiter, f"user:{user['id']}")
    image_url, deleted = delete_checkin(checkin_id, user["id"])

    if not deleted:
        raise HTTPException(status_code=404, detail="Checkin not found")

    if image_url:
        delete_image(image_url)

    return {"status": "deleted"}


@app.get("/history")
def history(category: str = None, user=Depends(get_current_user)):
    """Posts for the Journal page. No category, or "all", means every post except hold-to-confirm check-ins."""
    if category in (None, "", "all"):
        rows = get_all_checkins(user["id"], exclude_category=PULSE_CATEGORY)
    else:
        rows = get_all_checkins(user["id"], category)
    results = []
    for row in rows:
        item = {
            "id": row[0],
            "timestamp": row[1],
            "progress_note": row[2],
            "image_url": row[3],
            "category": row[4],
            # True once the browser has encrypted it. Older rows stay False until the owner next
            # opens the Journal, which re-encrypts them in place.
            "note_encrypted": bool(row[5]),
            "image_encrypted": bool(row[6]),
            "rev": row[7],
        }
        if item["image_url"] and item["image_encrypted"]:
            # Ciphertext is fetched through the app (same origin, behind the login) and decrypted in the
            # browser. The token changes whenever the photo is replaced, so browsers can cache it safely.
            token = hashlib.sha256(item["image_url"].encode()).hexdigest()[:16]
            item["image_url"] = f"/checkin/{item['id']}/image?v={token}"
        elif item["image_url"]:
            try:
                item["image_url"] = get_signed_url(item["image_url"])
            except Exception:
                # A missing/unsignable image shouldn't take the whole feed down.
                logger.warning("Could not sign image URL for check-in %s", item["id"])
                item["image_url"] = None
        results.append(item)
    return results


@app.get("/checkin/{checkin_id}/image")
def checkin_image(checkin_id: int, user=Depends(get_current_user)):
    """A post's stored photo, exactly as saved. Encrypted photos are ciphertext only the owner's browser can open."""
    row = get_checkin_by_id(checkin_id, user["id"])
    if not row or not row[3]:
        raise HTTPException(status_code=404, detail="Photo not found")
    try:
        data = download_image(row[3])
    except Exception:
        logger.warning("Could not download photo for check-in %s", checkin_id)
        raise HTTPException(status_code=502, detail="Photo unavailable")
    encrypted = bool(row[6])
    headers = {"X-Content-Type-Options": "nosniff", "X-Image-Encrypted": "1" if encrypted else "0"}
    if encrypted:
        headers["Cache-Control"] = "private, max-age=31536000, immutable"
        return Response(content=data, media_type="application/octet-stream", headers=headers)
    headers["Cache-Control"] = "private, no-store"
    return Response(content=data, media_type=_sniff_image_type(data) or "application/octet-stream", headers=headers)


# ---------------------------------------------------------------------------
# Encryption vault. Holds only the user's data key in wrapped (encrypted) form; the passphrase
# and recovery key that unwrap it never leave the browser.
# ---------------------------------------------------------------------------


class VaultIn(BaseModel):
    kdf_salt: str = Field(pattern=r"^[A-Za-z0-9_-]{22}$")
    kdf_iterations: int = Field(ge=VAULT_MIN_ITERATIONS, le=VAULT_MAX_ITERATIONS)
    wrapped_key: str = Field(pattern=WRAPPED_KEY_PATTERN)
    recovery_wrapped_key: str = Field(pattern=WRAPPED_KEY_PATTERN)


class VaultUpdateIn(VaultIn):
    password: str = Field(max_length=256)  # the account password, so a stolen session can't swap the key
    expected_version: int = Field(ge=1)


def _vault_payload(vault):
    return {
        "kdf_salt": vault["kdf_salt"],
        "kdf_iterations": vault["kdf_iterations"],
        "wrapped_key": vault["wrapped_key"],
        "recovery_wrapped_key": vault["recovery_wrapped_key"],
        "version": vault["version"],
    }


@app.get("/vault")
def vault_status(user=Depends(get_current_user)):
    vault = get_vault(user["id"])
    return {"exists": vault is not None, "vault": _vault_payload(vault) if vault else None}


@app.post("/vault")
def vault_create(body: VaultIn, user=Depends(get_current_user)):
    enforce(write_limiter, f"user:{user['id']}")
    created = create_vault(
        user["id"], body.kdf_salt, body.kdf_iterations, body.wrapped_key, body.recovery_wrapped_key
    )
    if not created:
        raise HTTPException(status_code=409, detail="Encryption is already set up for this account")
    return {"vault": _vault_payload(get_vault(user["id"]))}


@app.put("/vault")
def vault_update_endpoint(body: VaultUpdateIn, user=Depends(get_current_user)):
    """Re-wrap the data key (new passphrase or new recovery key). Needs the account password."""
    enforce(vault_change_limiter, f"user:{user['id']}")
    account = get_user_by_username(user["username"])
    if not account or not verify_password(body.password, account["password_hash"]):
        raise HTTPException(status_code=403, detail="Account password is incorrect")
    if get_vault(user["id"]) is None:
        raise HTTPException(status_code=404, detail="Encryption isn't set up yet")
    updated = update_vault(
        user["id"], body.expected_version, body.kdf_salt, body.kdf_iterations,
        body.wrapped_key, body.recovery_wrapped_key,
    )
    if not updated:
        raise HTTPException(
            status_code=409, detail="Your encryption key was changed on another device. Reload and try again."
        )
    return {"vault": _vault_payload(get_vault(user["id"]))}


# ---------------------------------------------------------------------------
# Check-in: press and hold, no typing. Resets the deadline like any post does.
# ---------------------------------------------------------------------------


class PulseIn(BaseModel):
    mood: Optional[Literal["good", "okay", "rough"]] = None


def _pulse_status(user_id):
    since = (datetime.now(timezone.utc) - timedelta(days=PULSE_LOOKBACK_DAYS)).isoformat()
    return {
        "last_checkin": get_last_checkin_time(user_id),
        "deadline_hours": DEADLINE_HOURS,
        "pulses": list_pulses(user_id, since),
    }


@app.get("/pulse")
def pulse_status(user=Depends(get_current_user)):
    return _pulse_status(user["id"])


@app.post("/pulse")
def pulse(body: PulseIn, user=Depends(get_current_user)):
    enforce(write_limiter, f"user:{user['id']}")
    note = "Checked in" + (f" · feeling {body.mood}" if body.mood else "")
    add_checkin(user["id"], note, PULSE_CATEGORY)
    return {"status": "checked in", **_pulse_status(user["id"])}


# ---------------------------------------------------------------------------
# To-do list and calendar
# ---------------------------------------------------------------------------

app.include_router(todos.build_router(get_current_user, enforce, write_limiter, client_ip, _too_many))
app.include_router(habits.build_router(get_current_user, enforce, write_limiter))
app.include_router(planner.build_router(get_current_user, enforce, write_limiter))
app.include_router(dashboard.build_router(get_current_user))


@app.get("/todo")
def todo_page(request: Request):
    user_id = get_session_user_id(request)
    if user_id is None or not get_user_by_id(user_id):
        return RedirectResponse("/", status_code=303)
    return FileResponse(STATIC_DIR / "todo.html", headers=NO_STORE)


# ---------------------------------------------------------------------------
# Push notifications (browser Web Push)
# ---------------------------------------------------------------------------


class PushKeys(BaseModel):
    p256dh: str = Field(max_length=600)
    auth: str = Field(max_length=600)


class PushSubscriptionIn(BaseModel):
    endpoint: str = Field(max_length=600)
    keys: PushKeys


class PushEndpointIn(BaseModel):
    endpoint: str = Field(max_length=600)


@app.get("/push/public-key")
def push_key(user=Depends(get_current_user)):
    key = None
    if push_is_configured():
        try:
            key = push_public_key()
        except Exception:
            logger.exception("VAPID_PRIVATE_KEY could not be loaded")
    return {"configured": key is not None, "key": key, "devices": count_push_subscriptions(user["id"])}


@app.post("/push/subscribe")
def push_subscribe(body: PushSubscriptionIn, request: Request, user=Depends(get_current_user)):
    enforce(push_sub_limiter, f"user:{user['id']}")
    try:
        endpoint, p256dh, auth = validate_subscription(body.endpoint, body.keys.p256dh, body.keys.auth)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    already_known = False
    # A device re-syncing itself on every page load must not count against the device cap.
    for sub in get_push_subscriptions(user["id"]):
        if sub["endpoint"] == endpoint:
            already_known = True
    if not already_known and count_push_subscriptions(user["id"]) >= MAX_DEVICES_PER_USER:
        raise HTTPException(status_code=409, detail=f"At most {MAX_DEVICES_PER_USER} devices per account")

    upsert_push_subscription(user["id"], endpoint, p256dh, auth, request.headers.get("user-agent", "")[:200])
    return {"status": "subscribed"}


@app.post("/push/unsubscribe")
def push_unsubscribe(body: PushEndpointIn, user=Depends(get_current_user)):
    delete_push_subscription(body.endpoint, user["id"])
    return {"status": "unsubscribed"}


@app.post("/push/test")
def push_test(user=Depends(get_current_user)):
    enforce(push_test_limiter, f"user:{user['id']}")
    if not push_is_configured():
        raise HTTPException(status_code=503, detail="Push notifications are not configured on the server")
    delivered = send_to_user(
        user["id"],
        {"title": "Man Switch", "body": "Test notification: alerts are working.", "tag": "test", "url": "/"},
    )
    if delivered == 0:
        raise HTTPException(status_code=409, detail="No working device is subscribed. Enable alerts first.")
    return {"delivered": delivered}


# ---------------------------------------------------------------------------
# External scheduler hook (keeps deadline checks running even if the host sleeps)
# ---------------------------------------------------------------------------


@app.api_route("/internal/tick", methods=["GET", "POST", "HEAD"])
async def tick(request: Request):
    """Run the deadline check. Called by cron-job.org / GitHub Actions / UptimeRobot.

    Authenticate with `Authorization: Bearer <CRON_SECRET>` (preferred) or `?key=<CRON_SECRET>`.
    Hitting it also wakes a sleeping free-tier instance.
    """
    secret = os.getenv("CRON_SECRET")
    if not secret:
        raise HTTPException(status_code=404, detail="Not found")

    ip = client_ip(request)
    allowed, retry_after = cron_fail_limiter.check(ip)
    if not allowed:
        raise _too_many(retry_after)

    header = request.headers.get("authorization", "")
    provided = header[7:] if header.lower().startswith("bearer ") else request.query_params.get("key", "")
    if not hmac.compare_digest(provided.encode(), secret.encode()):
        cron_fail_limiter.record(ip)
        raise HTTPException(status_code=401, detail="Unauthorized")

    if request.method == "HEAD":
        return Response(status_code=200)
    result = await run_in_threadpool(run_tick, "cron")
    return {k: result.get(k) for k in ("overdue", "alerted", "no_device", "reminded", "emailed", "errors", "skipped") if k in result} | {"ok": True}


# ---------------------------------------------------------------------------
# Admin (owner only). Exposes account metadata, never anyone's entries or photos.
# ---------------------------------------------------------------------------


@app.get("/admin")
def admin_page(request: Request):
    user_id = get_session_user_id(request)
    user = get_user_by_id(user_id) if user_id is not None else None
    if not user or not user.get("is_admin"):
        return RedirectResponse("/", status_code=303)
    return FileResponse(STATIC_DIR / "admin.html", headers=NO_STORE)


@app.get("/admin/api/overview")
def admin_overview(request: Request, admin=Depends(get_admin_user)):
    users = []
    for row in admin_list_users():
        try:
            overdue = is_deadline_exceeded(row["last_checkin"])
        except ValueError:
            overdue = False
        users.append(
            {
                "id": row["id"],
                "username": row["username"],
                "is_admin": bool(row["is_admin"]),
                "created_at": row["created_at"],
                "entries": int(row["entries"]),
                "last_checkin": row["last_checkin"],
                "devices": int(row["devices"]),
                "overdue": overdue,
                "last_alert_at": row["last_alert_at"],
            }
        )

    try:
        last_tick = json.loads(get_setting("last_tick") or "null")
    except ValueError:
        last_tick = None

    return {
        "me": {"id": admin["id"], "username": admin["username"]},
        "status": {
            "push_configured": push_is_configured(),
            "cron_configured": bool(os.getenv("CRON_SECRET")),
            "email_provider": emailer.provider(),
            "registration_open": registration_open(),
            "deadline_hours": DEADLINE_HOURS,
            "repeat_minutes": ALERT_REPEAT_MINUTES,
            "tick_minutes": max(1, int(os.getenv("TICK_MINUTES", "5"))),
            "last_tick": last_tick,
            "detected_ip": client_ip(request),
            "forwarded_for": request.headers.get("x-forwarded-for", ""),
            "trusted_proxy_hops": int(os.getenv("TRUSTED_PROXY_HOPS", "1")),
        },
        "users": users,
    }


@app.post("/admin/api/registration")
def admin_set_registration(open: bool = Form(...), admin=Depends(get_admin_user)):
    set_setting("registration_open", "true" if open else "false")
    return {"registration_open": open}


@app.post("/admin/api/tick")
def admin_run_tick(admin=Depends(get_admin_user)):
    return run_tick("admin")


@app.delete("/admin/api/users/{user_id}")
def admin_remove_user(user_id: int, admin=Depends(get_admin_user)):
    if user_id == admin["id"]:
        raise HTTPException(status_code=400, detail="You can't delete your own account here")
    target = get_user_by_id(user_id)
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    if target.get("is_admin"):
        raise HTTPException(status_code=400, detail="Admin accounts can't be deleted here")
    deleted, image_paths = admin_delete_user(user_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="User not found")
    for path in image_paths:
        delete_image(path)
    return {"status": "deleted", "images_removed": len(image_paths)}


# ---------------------------------------------------------------------------
# Static files
# ---------------------------------------------------------------------------


@app.get("/manifest.json")
def manifest():
    return FileResponse(STATIC_DIR / "manifest.json", media_type="application/manifest+json")


@app.get("/sw.js")
def sw():
    # no-cache so a changed service worker is picked up promptly
    return FileResponse(
        STATIC_DIR / "sw.js", media_type="application/javascript", headers={"Cache-Control": "no-cache"}
    )


@app.get("/icon-192.png")
def icon192():
    return FileResponse(STATIC_DIR / "icon-192.png", media_type="image/png")


@app.get("/icon-512.png")
def icon512():
    return FileResponse(STATIC_DIR / "icon-512.png", media_type="image/png")


# HEAD is allowed on these two because many uptime monitors probe with HEAD, and a 405
# there makes a healthy app look down.
@app.api_route("/", methods=["GET", "HEAD"])
def serve_ui():
    # no-cache: browsers revalidate, so a page that predates a server change can't keep posting old-format data
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/vault.js")
def vault_js():
    return FileResponse(
        STATIC_DIR / "vault.js", media_type="application/javascript", headers={"Cache-Control": "no-cache"}
    )


@app.api_route("/health", methods=["GET", "HEAD"])
def health():
    return {"status": "ok"}
