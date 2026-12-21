import os
import secrets
import hmac
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Request, Form, UploadFile, File, Depends, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from itsdangerous import TimestampSigner, BadSignature

from database import engine, SessionLocal
from database import get_db
import models
from models import User, Channel, Broadcast, BroadcastRecipient, DeliveryLog, Setting, ServiceHeartbeat
from models import BotControlState, BotControlAudit
from telegram_service import get_chat, classify_telegram_error, check_telegram_api
from utils.execution import (
    initialize_execution_control, lock_control_state, read_control_state,
    bot_is_enabled,
)


BASE_DIR = Path(__file__).resolve().parent
configured_media_dir = os.getenv("MEDIA_DIR", "").strip()
MEDIA_DIR = Path(configured_media_dir).expanduser() if configured_media_dir else BASE_DIR / "data" / "media"
if not MEDIA_DIR.is_absolute():
    MEDIA_DIR = BASE_DIR / MEDIA_DIR
MEDIA_DIR.mkdir(parents=True, exist_ok=True)
SECRET_KEY = os.getenv("SESSION_SECRET", "")
if len(SECRET_KEY) < 32 or "replace_with" in SECRET_KEY.lower():
    raise RuntimeError("Set SESSION_SECRET to a random value of at least 32 characters")

models.Base.metadata.create_all(engine)
initialize_execution_control()
password_hasher = PasswordHasher()
signer = TimestampSigner(SECRET_KEY)

app = FastAPI(title="Telegram Channel Management")
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

login_attempts = {}


def init_admin():
    db = SessionLocal()
    try:
        username = os.getenv("ADMIN_USERNAME", "").strip()
        password = os.getenv("ADMIN_PASSWORD", "")
        if username and password:
            user = db.query(User).filter(User.username == username).first()
            if not user:
                if len(password) < 14 or "replace_with" in password.lower():
                    raise RuntimeError(
                        "Set ADMIN_PASSWORD to a strong value before creating the first admin"
                    )
                db.add(User(username=username, password_hash=password_hasher.hash(password), role="admin"))
                db.commit()
    finally:
        db.close()


init_admin()


def session_user(request: Request, db: Session = None) -> Optional[User]:
    raw = request.cookies.get("session")
    if not raw:
        return None
    try:
        username = signer.unsign(raw.encode()).decode()
    except BadSignature:
        return None
    owns_db = db
    close_db = False
    if owns_db is None:
        owns_db = SessionLocal()
        close_db = True
    try:
        user = owns_db.query(User).filter(User.username == username, User.is_active.is_(True)).first()
        return user
    finally:
        if close_db:
            owns_db.close()


def require_admin(request: Request):
    user = session_user(request)
    if not user:
        raise HTTPException(status_code=303, headers={"Location": "/login"})
    return user


def csrf_token(request: Request) -> str:
    token = request.cookies.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
    return token


def check_csrf(request: Request, csrf: str = Form("")):
    cookie = request.cookies.get("csrf")
    if not cookie or not hmac.compare_digest(cookie, csrf):
        raise HTTPException(status_code=403, detail="Invalid CSRF token")


def login_redirect(request: Request):
    target = request.url.path
    return RedirectResponse("/login?next=" + target, status_code=302)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    return response


@app.get("/health")
async def health(db: Session = Depends(get_db)):
    db.execute(__import__("sqlalchemy").text("SELECT 1"))
    return {"status": "ok", "database": "ok"}


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if session_user(request):
        return RedirectResponse("/", status_code=302)
    token = csrf_token(request)
    response = templates.TemplateResponse("login.html", {"request": request, "csrf": token})
    response.set_cookie("csrf", token, httponly=True, samesite="lax")
    return response


@app.post("/login")
async def login(request: Request, username: str = Form(...), password: str = Form(...),
                csrf: str = Form(...), db: Session = Depends(get_db)):
    check_csrf(request, csrf)
    ip = request.client.host if request.client else "unknown"
    now = datetime.now(timezone.utc)
    record = login_attempts.get(ip, {"count": 0, "until": None})
    if record["until"] and record["until"] > now:
        raise HTTPException(status_code=429, detail="Too many login attempts")
    if record["until"]:
        record = {"count": 0, "until": None}

    user = db.query(User).filter(User.username == username, User.is_active.is_(True)).first()
    if not user:
        record["count"] += 1
        if record["count"] >= 10:
            record["until"] = now + timedelta(minutes=15)
        login_attempts[ip] = record
        raise HTTPException(status_code=401, detail="Invalid username or password")
    try:
        password_hasher.verify(user.password_hash, password)
    except VerifyMismatchError:
        record["count"] += 1
        if record["count"] >= 10:
            record["until"] = now + timedelta(minutes=15)
        login_attempts[ip] = record
        raise HTTPException(status_code=401, detail="Invalid username or password")
    user.last_login = datetime.now(timezone.utc)
    db.commit()
    login_attempts.pop(ip, None)
    signed = signer.sign(username).decode()
    response = RedirectResponse("/", status_code=302)
    response.set_cookie("session", signed, httponly=True, samesite="lax",
                        secure=os.getenv("COOKIE_SECURE", "false").lower() == "true")
    return response


@app.post("/logout")
async def logout(request: Request, csrf: str = Form(...)):
    check_csrf(request, csrf)
    response = RedirectResponse("/login", status_code=302)
    response.delete_cookie("session")
    return response


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request, db: Session = Depends(get_db)):
    try:
        require_admin(request)
    except HTTPException:
        return login_redirect(request)
    channels = db.query(Channel).all()
    broadcasts = db.query(Broadcast).all()
    deliveries = db.query(DeliveryLog).all()
    service_status = {
        "bot": read_service_status(db, "bot"),
        "worker": read_service_status(db, "worker"),
    }
    control_state = read_control_state(db)
    token = csrf_token(request)
    response = templates.TemplateResponse("dashboard.html", {
        "request": request,
        "token": token,
        "stats": {
            "total_channels": len(channels),
            "active_channels": sum(c.is_active for c in channels),
            "inactive_channels": sum(not c.is_active for c in channels),
            "channel_errors": sum(c.connection_status not in ("accessible", "unverified") for c in channels),
            "total_broadcasts": len(broadcasts),
            "successful": sum(d.delivery_status == "success" for d in deliveries),
            "failed": sum(d.delivery_status == "failed" for d in deliveries),
            "scheduled": sum(b.status == "scheduled" for b in broadcasts),
        },
        "recent": broadcasts[-10:][::-1],
        "service_status": service_status,
        "bot_control": {
            "enabled": control_state.enabled,
            "updated_at": control_state.updated_at,
            "updated_by": control_state.updated_by,
        },
    })
    response.set_cookie("csrf", token, httponly=True, samesite="lax")
    return response


def read_service_status(db: Session, service_name: str):
    heartbeat = db.get(ServiceHeartbeat, service_name)
    if not heartbeat:
        return {"state": "stopped", "last_seen": None}
    last_seen = heartbeat.last_seen
    if last_seen.tzinfo is None:
        last_seen = last_seen.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - last_seen).total_seconds()
    state = heartbeat.state if age <= 45 else "stale"
    return {
        "state": state,
        "last_seen": heartbeat.last_seen.isoformat(),
    }


@app.get("/api/status")
async def api_status(request: Request, db: Session = Depends(get_db)):
    if not session_user(request):
        return JSONResponse({"error": "Authentication required"}, status_code=401)
    control = read_control_state(db)
    return {
        "bot": read_service_status(db, "bot"),
        "worker": read_service_status(db, "worker"),
        "telegram_api": await check_telegram_api(),
        "bot_control": {
            "enabled": control.enabled,
            "updated_at": control.updated_at.isoformat() if control.updated_at else None,
            "updated_by": control.updated_by,
        },
    }


@app.post("/api/bot-control")
async def update_bot_control(
    request: Request,
    enabled: str = Form(...),
    csrf: str = Form(...),
    db: Session = Depends(get_db),
):
    admin = session_user(request)
    if not admin:
        raise HTTPException(status_code=401, detail="Authentication required")
    if admin.role != "admin":
        raise HTTPException(status_code=403, detail="Administrator permission required")
    check_csrf(request, csrf)
    if enabled not in {"true", "false"}:
        raise HTTPException(status_code=400, detail="Invalid bot state")

    desired = enabled == "true"
    try:
        control = lock_control_state(db)
        if control is None:
            raise HTTPException(status_code=503, detail="Bot control state is unavailable")
        previous = control.enabled
        now = datetime.now(timezone.utc)
        control.enabled = desired
        control.updated_at = now
        control.updated_by = admin.username
        db.add(BotControlAudit(
            administrator=admin.username,
            previous_state=previous,
            new_state=desired,
            changed_at=now,
        ))

        if previous and not desired:
            for broadcast in db.query(Broadcast).filter(
                Broadcast.status.in_(("sending", "pending"))
            ).all():
                was_sending = broadcast.status == "sending"
                broadcast.status = "paused_global"
                if was_sending:
                    broadcast.resume_current_run = True
        elif not previous and desired:
            resume_global_jobs(db, now)

        db.commit()
        return {
            "enabled": control.enabled,
            "updated_at": control.updated_at.isoformat(),
            "updated_by": control.updated_by,
        }
    except Exception:
        db.rollback()
        raise


def recurrence_delta(rule):
    rule = (rule or "").strip().lower()
    if rule == "hourly":
        return timedelta(hours=1)
    if rule == "daily":
        return timedelta(days=1)
    if rule == "weekly":
        return timedelta(days=7)
    if rule.endswith("h") and rule[:-1].isdigit():
        return timedelta(hours=int(rule[:-1]))
    if rule.endswith("hours") and rule[:-5].strip().isdigit():
        return timedelta(hours=int(rule[:-5].strip()))
    if rule.endswith("m") and rule[:-1].isdigit():
        return timedelta(minutes=int(rule[:-1]))
    return timedelta(hours=1)


def next_occurrence_after(run_at, interval, now):
    if run_at is None or interval.total_seconds() <= 0:
        return now + interval
    run_at = _utc_datetime(run_at)
    if run_at > now:
        return run_at
    skipped = int((now - run_at).total_seconds() // interval.total_seconds()) + 1
    return run_at + skipped * interval


def resume_global_jobs(db, now):
    setting = db.get(Setting, "missed_one_time_policy")
    missed_policy = setting.value if setting else "skip"
    pending = db.query(Broadcast).filter(Broadcast.status == "paused_global").all()
    for broadcast in pending:
        if broadcast.broadcast_type == "immediate":
            if broadcast.resume_current_run or missed_policy == "send_once":
                broadcast.status = "pending"
            else:
                broadcast.status = "missed"
        elif broadcast.broadcast_type == "recurring":
            if broadcast.recurrence_end_at and _utc_datetime(broadcast.recurrence_end_at) <= now:
                broadcast.status = "completed"
                broadcast.next_run_at = None
            else:
                if not broadcast.resume_current_run:
                    broadcast.next_run_at = next_occurrence_after(
                        broadcast.next_run_at, recurrence_delta(broadcast.recurrence_rule), now
                    )
                broadcast.status = "pending" if broadcast.resume_current_run else "scheduled"
        elif broadcast.resume_current_run:
            broadcast.status = "pending"
        elif broadcast.next_run_at and _utc_datetime(broadcast.next_run_at) <= now:
            if missed_policy == "send_once":
                broadcast.next_run_at = now
                broadcast.status = "scheduled"
            else:
                broadcast.status = "missed"
                broadcast.next_run_at = None
        else:
            broadcast.status = "scheduled"

    for broadcast in db.query(Broadcast).filter(
        Broadcast.status == "scheduled",
        Broadcast.broadcast_type == "scheduled",
        Broadcast.next_run_at <= now,
    ).all():
        if missed_policy == "send_once":
            broadcast.next_run_at = now
        else:
            broadcast.status = "missed"
            broadcast.next_run_at = None

    for broadcast in db.query(Broadcast).filter(
        Broadcast.status == "scheduled",
        Broadcast.broadcast_type == "recurring",
        Broadcast.next_run_at <= now,
    ).all():
        if broadcast.recurrence_end_at and _utc_datetime(broadcast.recurrence_end_at) <= now:
            broadcast.status = "completed"
            broadcast.next_run_at = None
        else:
            broadcast.next_run_at = next_occurrence_after(
                broadcast.next_run_at, recurrence_delta(broadcast.recurrence_rule), now
            )


def _utc_datetime(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


@app.get("/channels", response_class=HTMLResponse)
async def channels_page(request: Request, db: Session = Depends(get_db)):
    try:
        require_admin(request)
    except HTTPException:
        return login_redirect(request)
    token = csrf_token(request)
    response = templates.TemplateResponse("channels.html", {
        "request": request, "channels": db.query(Channel).order_by(Channel.title).all(), "token": token,
    })
    response.set_cookie("csrf", token, httponly=True, samesite="lax")
    return response


@app.post("/channels")
async def add_channel(request: Request, telegram_chat_id: str = Form(...),
                      title: str = Form(""), username: str = Form(""),
                      chat_type: str = Form("channel"), description: str = Form(""),
                      is_active: Optional[str] = Form(None),
                      csrf: str = Form(...), db: Session = Depends(get_db)):
    require_admin(request); check_csrf(request, csrf)
    chat_id = telegram_chat_id.strip()
    if not chat_id:
        raise HTTPException(status_code=400, detail="Telegram chat ID is required")
    existing = db.query(Channel).filter(Channel.telegram_chat_id == chat_id).first()
    if existing:
        raise HTTPException(status_code=400, detail="Channel already exists")
    title = title.strip() or None
    username = username.strip() or None
    status = "unverified"
    try:
        info = await get_chat(chat_id)
        title = title or info["title"]
        username = username or info["username"]
        chat_type = info["chat_type"] or chat_type
        status = "accessible"
    except Exception as exc:
        status, error = classify_telegram_error(exc)
        channel = Channel(telegram_chat_id=chat_id, title=title, username=username,
                          chat_type=chat_type, description=description,
                          is_active=is_active != "false", connection_status=status, last_error=error)
        db.add(channel); db.commit()
        return RedirectResponse("/channels?warning=Saved+without+Telegram+verification", status_code=303)
    channel = Channel(telegram_chat_id=chat_id, title=title, username=username,
                      chat_type=chat_type, description=description,
                      is_active=is_active != "false", connection_status=status)
    db.add(channel); db.commit()
    return RedirectResponse("/channels", status_code=303)


@app.post("/channels/{channel_id}/toggle")
async def toggle_channel(request: Request, channel_id: int, csrf: str = Form(...),
                         db: Session = Depends(get_db)):
    require_admin(request); check_csrf(request, csrf)
    channel = db.get(Channel, channel_id)
    if not channel:
        raise HTTPException(status_code=404)
    channel.is_active = not channel.is_active
    db.commit()
    return RedirectResponse("/channels", status_code=303)


@app.post("/channels/{channel_id}/test")
async def test_channel(request: Request, channel_id: int, csrf: str = Form(...),
                       db: Session = Depends(get_db)):
    require_admin(request); check_csrf(request, csrf)
    channel = db.get(Channel, channel_id)
    if not channel:
        raise HTTPException(status_code=404)
    try:
        info = await get_chat(channel.telegram_chat_id)
        channel.connection_status = "accessible"
        channel.title = info["title"] or channel.title
        channel.username = info["username"] or channel.username
        channel.chat_type = info["chat_type"] or channel.chat_type
        channel.last_error = None
        db.commit()
        return RedirectResponse("/channels?notice=Connection+successful", status_code=303)
    except Exception as exc:
        status, error = classify_telegram_error(exc)
        channel.connection_status = status
        channel.last_error = error
        db.commit()
        return RedirectResponse("/channels?warning=" + error.replace(" ", "+"), status_code=303)


@app.post("/channels/{channel_id}/delete")
async def delete_channel(request: Request, channel_id: int, csrf: str = Form(...),
                         db: Session = Depends(get_db)):
    require_admin(request); check_csrf(request, csrf)
    channel = db.get(Channel, channel_id)
    if channel:
        db.delete(channel); db.commit()
    return RedirectResponse("/channels", status_code=303)


@app.get("/broadcast", response_class=HTMLResponse)
async def broadcast_page(request: Request, db: Session = Depends(get_db)):
    try:
        require_admin(request)
    except HTTPException:
        return login_redirect(request)
    token = csrf_token(request)
    response = templates.TemplateResponse("broadcast.html", {
        "request": request,
        "channels": db.query(Channel).filter(Channel.is_active.is_(True)).order_by(Channel.title).all(),
        "token": token,
    })
    response.set_cookie("csrf", token, httponly=True, samesite="lax")
    return response


@app.post("/broadcast")
async def create_broadcast(
    request: Request,
    title: str = Form(...),
    message_text: str = Form(""),
    broadcast_type: str = Form("immediate"),
    target: str = Form("all"),
    channel_ids: str = Form(""),
    scheduled_at: str = Form(""),
    recurrence_rule: str = Form(""),
    recurrence_end_at: str = Form(""),
    parse_mode: str = Form("HTML"),
    media: UploadFile = File(None),
    csrf: str = Form(...),
    db: Session = Depends(get_db),
):
    require_admin(request)
    check_csrf(request, csrf)
    if not bot_is_enabled():
        raise HTTPException(status_code=409, detail="Bot is OFF; new broadcasts are disabled")
    if not title.strip():
        raise HTTPException(status_code=400, detail="Title is required")
    if not message_text.strip() and media is None:
        raise HTTPException(status_code=400, detail="A text message or media is required")

    media_path = None
    media_type = None
    if media is not None and media.filename:
        allowed = {"image/jpeg": "image", "image/png": "image", "image/webp": "image",
                   "video/mp4": "video", "application/pdf": "document"}
        if media.content_type not in allowed:
            raise HTTPException(status_code=400, detail="Unsupported media type")
        media_type = allowed[media.content_type]
        ext = Path(media.filename).suffix.lower()
        if ext not in {".jpg", ".jpeg", ".png", ".webp", ".mp4", ".pdf"}:
            raise HTTPException(status_code=400, detail="Unsupported file extension")
        upload = MEDIA_DIR / f"{secrets.token_hex(16)}{ext}"
        content = await media.read()
        if len(content) > 50 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="Media exceeds 50 MB")
        upload.write_bytes(content)
        media_path = str(upload)

    if target == "all":
        channels = db.query(Channel).filter(Channel.is_active.is_(True)).all()
    elif target == "specific":
        ids = [int(value) for value in channel_ids.split(",") if value.strip().isdigit()]
        channels = db.query(Channel).filter(Channel.id.in_(ids), Channel.is_active.is_(True)).all()
    else:
        channels = []
    if not channels:
        raise HTTPException(status_code=400, detail="No eligible active channels selected")

    scheduled_for = None
    if scheduled_at:
        try:
            scheduled_for = datetime.fromisoformat(scheduled_at.strip()).replace(tzinfo=timezone.utc)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid scheduled date")
        if scheduled_for <= datetime.now(timezone.utc):
            raise HTTPException(status_code=400, detail="Scheduled time must be in the future")

    recurrence_end = None
    if recurrence_end_at:
        try:
            recurrence_end = datetime.fromisoformat(recurrence_end_at.strip()).replace(tzinfo=timezone.utc)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid recurrence end date")

    if broadcast_type == "recurring":
        if not recurrence_rule:
            raise HTTPException(status_code=400, detail="Recurrence interval is required")
        status = "scheduled"
        next_run = scheduled_for or datetime.now(timezone.utc) + timedelta(minutes=1)
    elif broadcast_type == "scheduled":
        if not scheduled_for:
            raise HTTPException(status_code=400, detail="Scheduled time is required")
        status = "scheduled"
        next_run = scheduled_for
    else:
        status = "pending"
        next_run = None

    control = lock_control_state(db)
    if control is None or not control.enabled:
        db.rollback()
        if media_path:
            Path(media_path).unlink(missing_ok=True)
        raise HTTPException(status_code=409, detail="Bot is OFF; new broadcasts are disabled")

    broadcast = Broadcast(
        title=title.strip(), message_text=message_text or None,
        media_path=media_path, media_type=media_type,
        broadcast_type=broadcast_type, status=status,
        scheduled_at=scheduled_for, recurrence_rule=recurrence_rule or None,
        recurrence_end_at=recurrence_end, next_run_at=next_run,
    )
    db.add(broadcast)
    db.flush()
    for channel in channels:
        db.add(BroadcastRecipient(broadcast_id=broadcast.id, channel_id=channel.id))
        db.add(DeliveryLog(broadcast_id=broadcast.id, channel_id=channel.id,
                           delivery_status="pending", attempts=0))
    db.commit()
    return RedirectResponse("/history", status_code=303)


@app.get("/history", response_class=HTMLResponse)
async def broadcast_history(request: Request, db: Session = Depends(get_db),
                            status: str = "", broadcast_type: str = "", channel_id: str = ""):
    try:
        require_admin(request)
    except HTTPException:
        return login_redirect(request)
    query = db.query(Broadcast)
    if status:
        query = query.filter(Broadcast.status == status)
    if broadcast_type:
        query = query.filter(Broadcast.broadcast_type == broadcast_type)
    broadcasts = query.order_by(Broadcast.created_at.desc()).all()
    token = csrf_token(request)
    response = templates.TemplateResponse("history.html", {
        "request": request, "broadcasts": broadcasts,
        "channels": db.query(Channel).order_by(Channel.title).all(),
        "token": token, "filters": {"status": status, "broadcast_type": broadcast_type, "channel_id": channel_id},
    })
    response.set_cookie("csrf", token, httponly=True, samesite="lax")
    return response


@app.get("/broadcast/{broadcast_id}", response_class=HTMLResponse)
async def broadcast_detail(request: Request, broadcast_id: int, db: Session = Depends(get_db)):
    try:
        require_admin(request)
    except HTTPException:
        return login_redirect(request)
    broadcast = db.get(Broadcast, broadcast_id)
    if not broadcast:
        raise HTTPException(status_code=404)
    token = csrf_token(request)
    response = templates.TemplateResponse("broadcast_detail.html", {
        "request": request, "broadcast": broadcast,
        "deliveries": db.query(DeliveryLog).filter(DeliveryLog.broadcast_id == broadcast_id).all(),
        "token": token,
    })
    response.set_cookie("csrf", token, httponly=True, samesite="lax")
    return response


@app.post("/broadcast/{broadcast_id}/cancel")
async def cancel_broadcast(request: Request, broadcast_id: int, csrf: str = Form(...),
                           db: Session = Depends(get_db)):
    require_admin(request); check_csrf(request, csrf)
    broadcast = db.get(Broadcast, broadcast_id)
    if broadcast:
        broadcast.status = "cancelled"
        broadcast.next_run_at = None
        db.commit()
    return RedirectResponse("/history", status_code=303)


@app.post("/broadcast/{broadcast_id}/retry")
async def retry_broadcast(request: Request, broadcast_id: int, csrf: str = Form(...),
                          db: Session = Depends(get_db)):
    require_admin(request); check_csrf(request, csrf)
    control = lock_control_state(db)
    if not control or not control.enabled:
        db.rollback()
        raise HTTPException(status_code=409, detail="Bot is OFF; retries are disabled")
    broadcast = db.get(Broadcast, broadcast_id)
    if broadcast:
        for delivery in db.query(DeliveryLog).filter(
            DeliveryLog.broadcast_id == broadcast_id,
            DeliveryLog.delivery_status == "failed",
        ).all():
            delivery.delivery_status = "pending"
            delivery.error_message = None
        broadcast.status = "pending"
        broadcast.broadcast_type = "immediate"
        db.commit()
    return RedirectResponse(f"/broadcast/{broadcast_id}", status_code=303)


@app.post("/broadcast/{broadcast_id}/pause")
async def pause_broadcast(request: Request, broadcast_id: int, csrf: str = Form(...),
                          db: Session = Depends(get_db)):
    require_admin(request); check_csrf(request, csrf)
    broadcast = db.get(Broadcast, broadcast_id)
    if broadcast:
        broadcast.status = "paused"
        db.commit()
    return RedirectResponse("/history", status_code=303)


@app.post("/broadcast/{broadcast_id}/resume")
async def resume_broadcast(request: Request, broadcast_id: int, csrf: str = Form(...),
                           db: Session = Depends(get_db)):
    require_admin(request); check_csrf(request, csrf)
    broadcast = db.get(Broadcast, broadcast_id)
    if broadcast:
        broadcast.status = "scheduled"
        broadcast.next_run_at = broadcast.next_run_at or datetime.now(timezone.utc)
        db.commit()
    return RedirectResponse("/history", status_code=303)


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request, db: Session = Depends(get_db)):
    try:
        require_admin(request)
    except HTTPException:
        return login_redirect(request)
    values = {setting.key: setting.value for setting in db.query(Setting).all()}
    token = csrf_token(request)
    response = templates.TemplateResponse("settings.html", {
        "request": request, "settings": values,
        "bot_configured": bool(os.getenv("BOT_TOKEN")),
        "service_status": {
            "bot": read_service_status(db, "bot"),
            "worker": read_service_status(db, "worker"),
        },
        "media_dir": str(MEDIA_DIR), "token": token,
    })
    response.set_cookie("csrf", token, httponly=True, samesite="lax")
    return response


@app.post("/settings")
async def save_settings(request: Request,
                        default_target: str = Form("all"),
                        timezone_name: str = Form("UTC"),
                        formatting_mode: str = Form("HTML"),
                        sending_interval: str = Form("1"),
                        missed_one_time_policy: str = Form("skip"),
                        csrf: str = Form(...),
                        db: Session = Depends(get_db)):
    require_admin(request); check_csrf(request, csrf)
    if missed_one_time_policy not in {"skip", "send_once"}:
        raise HTTPException(status_code=400, detail="Invalid missed-broadcast policy")
    values = {
        "default_target": default_target,
        "timezone": timezone_name,
        "formatting_mode": formatting_mode,
        "sending_interval": sending_interval,
        "missed_one_time_policy": missed_one_time_policy,
    }
    for key, value in values.items():
        setting = db.get(Setting, key)
        if setting:
            setting.value = value
        else:
            db.add(Setting(key=key, value=value))
    db.commit()
    return RedirectResponse("/settings?notice=Settings+saved", status_code=303)
