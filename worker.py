import asyncio
import fcntl
import logging
import os
import signal
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

from sqlalchemy import and_, or_, update
from telegram.error import NetworkError, TimedOut, RetryAfter

from database import engine, SessionLocal
import models
from models import Broadcast, DeliveryLog, Channel, Setting
from telegram_service import new_bot, send_broadcast, classify_telegram_error
from utils.health import record_service_heartbeat
from utils.execution import (
    BotDisabledError, bot_is_enabled, execute_telegram_call,
    initialize_execution_control, lock_control_state,
)


models.Base.metadata.create_all(engine)
initialize_execution_control()
running = True
logger = logging.getLogger("broadcast-worker")
worker_lock = None


def utcnow():
    return datetime.now(timezone.utc)


def as_utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def recurrence_delta(rule):
    rule = (rule or "").strip().lower()
    if rule.endswith("h") and rule[:-1].isdigit():
        return timedelta(hours=int(rule[:-1]))
    if rule.endswith("hours") and rule[:-5].strip().isdigit():
        return timedelta(hours=int(rule[:-5].strip()))
    if rule == "hourly":
        return timedelta(hours=1)
    if rule == "daily":
        return timedelta(days=1)
    if rule == "weekly":
        return timedelta(days=7)
    if rule.endswith("m") and rule[:-1].isdigit():
        return timedelta(minutes=int(rule[:-1]))
    return timedelta(hours=1)


def recover_interrupted_broadcasts():
    db = SessionLocal()
    try:
        control = lock_control_state(db)
        enabled = bool(control and control.enabled)
        interrupted = db.query(Broadcast).filter(Broadcast.status == "sending").all()
        for broadcast in interrupted:
            for delivery in db.query(DeliveryLog).filter(
                DeliveryLog.broadcast_id == broadcast.id,
                DeliveryLog.delivery_status == "sending",
            ).all():
                delivery.delivery_status = "uncertain"
                delivery.error_message = (
                    "Worker stopped during Telegram request; verify destination before retrying"
                )
            broadcast.status = "pending" if enabled else "paused_global"
            broadcast.resume_current_run = True
        db.commit()
    finally:
        db.close()


def claim_next_broadcast():
    db = SessionLocal()
    try:
        control = lock_control_state(db)
        if not control or not control.enabled:
            db.rollback()
            return None, None
        now = utcnow()
        candidate = db.query(Broadcast).filter(
            or_(
                Broadcast.status == "pending",
                and_(Broadcast.status == "scheduled", Broadcast.next_run_at <= now),
            )
        ).order_by(Broadcast.created_at).first()
        if not candidate:
            db.rollback()
            return None, None
        previous_status = candidate.status
        claim = db.execute(
            update(Broadcast)
            .where(
                Broadcast.id == candidate.id,
                Broadcast.status == previous_status,
                or_(
                    Broadcast.status == "pending",
                    and_(Broadcast.status == "scheduled", Broadcast.next_run_at <= now),
                ),
            )
            .values(status="sending")
        )
        db.commit()
        return (candidate.id, previous_status) if claim.rowcount == 1 else (None, None)
    finally:
        db.close()


async def execute_broadcast(broadcast_id, claimed_from_status):
    db = SessionLocal()
    bot = None
    bot_initialized = False
    try:
        broadcast = db.get(Broadcast, broadcast_id)
        if not broadcast or broadcast.status != "sending":
            return
        if not bot_is_enabled():
            broadcast.status = "paused_global"
            broadcast.resume_current_run = True
            db.commit()
            return
        is_new_run = not broadcast.resume_current_run and (
            broadcast.last_run_at is None or claimed_from_status == "scheduled"
        )
        if is_new_run:
            broadcast.last_run_at = utcnow()
            if broadcast.broadcast_type == "recurring":
                db.query(DeliveryLog).filter(
                    DeliveryLog.broadcast_id == broadcast_id,
                    DeliveryLog.delivery_status == "uncertain",
                ).update(
                    {
                        DeliveryLog.delivery_status: "pending",
                        DeliveryLog.error_message: None,
                    },
                    synchronize_session=False,
                )
        db.commit()

        deliveries = db.query(DeliveryLog).filter(
            DeliveryLog.broadcast_id == broadcast_id,
        ).all()
        delay_setting = db.get(Setting, "sending_interval")
        formatting_setting = db.get(Setting, "formatting_mode")
        delay = max(0.5, float(
            delay_setting.value if delay_setting else os.getenv("SENDING_INTERVAL_SECONDS", "1")
        ))
        parse_mode = (
            formatting_setting.value if formatting_setting
            else os.getenv("DEFAULT_FORMATTING", "HTML")
        )

        try:
            bot = new_bot()
            await bot.initialize()
            bot_initialized = True
        except Exception as exc:
            broadcast.status = "failed"
            for delivery in deliveries:
                if delivery.delivery_status != "success":
                    delivery.delivery_status = "failed"
                    delivery.error_message = "Telegram bot connection failed"
            db.commit()
            logger.error("Broadcast %s cannot run: %s", broadcast_id, type(exc).__name__)
            return

        for delivery in deliveries:
            if not bot_is_enabled():
                broadcast.status = "paused_global"
                broadcast.resume_current_run = True
                db.commit()
                return
            if delivery.delivery_status == "success" and (
                broadcast.broadcast_type != "recurring"
                or delivery.sent_at is None
                or delivery.sent_at >= broadcast.last_run_at
            ):
                continue
            if delivery.delivery_status == "uncertain":
                continue
            channel = db.get(Channel, delivery.channel_id)
            if not channel or not channel.is_active:
                delivery.delivery_status = "failed"
                delivery.error_message = "Channel is inactive"
                continue
            for attempt in range(1, 6):
                if not bot_is_enabled():
                    delivery.delivery_status = "pending"
                    broadcast.status = "paused_global"
                    broadcast.resume_current_run = True
                    db.commit()
                    return
                delivery.attempts = (delivery.attempts or 0) + 1
                delivery.delivery_status = "sending"
                db.commit()
                try:
                    def record_success(result):
                        delivery.delivery_status = "success"
                        delivery.telegram_message_id = str(result.message_id)
                        delivery.error_message = None
                        delivery.sent_at = utcnow()
                        channel.connection_status = "accessible"
                        channel.last_successful_delivery = utcnow()
                        channel.last_error = None

                    await execute_telegram_call(
                        lambda: send_broadcast(
                            bot, channel.telegram_chat_id,
                            broadcast.message_text, broadcast.media_path,
                            broadcast.media_type, parse_mode,
                        ),
                        db=db,
                        after_success=record_success,
                    )
                    break
                except BotDisabledError:
                    delivery.delivery_status = "pending"
                    broadcast.status = "paused_global"
                    broadcast.resume_current_run = True
                    db.commit()
                    return
                except RetryAfter as exc:
                    delivery.error_message = f"Transient Telegram API error: {exc}"
                    channel.connection_status = "temporary_error"
                    channel.last_error = delivery.error_message
                    if attempt == 5:
                        delivery.delivery_status = "failed"
                        db.commit()
                        break
                    delivery.delivery_status = "pending"
                    db.commit()
                    retry_after = getattr(exc, "retry_after", None)
                    if hasattr(retry_after, "total_seconds"):
                        retry_after = retry_after.total_seconds()
                    backoff = min(60, 2 ** (attempt - 1))
                    await asyncio.sleep(max(backoff, float(retry_after or 0)))
                except (NetworkError, TimedOut) as exc:
                    delivery.delivery_status = "uncertain"
                    delivery.error_message = (
                        f"Telegram response was uncertain; automatic retry skipped: {exc}"
                    )
                    channel.connection_status = "temporary_error"
                    channel.last_error = delivery.error_message
                    db.commit()
                    break
                except Exception as exc:
                    status, error = classify_telegram_error(exc)
                    delivery.delivery_status = "failed"
                    delivery.error_message = error
                    channel.connection_status = status
                    channel.last_error = error
                    db.commit()
                    break
            await asyncio.sleep(delay)

        any_failed = db.query(DeliveryLog).filter(
            DeliveryLog.broadcast_id == broadcast_id,
            DeliveryLog.delivery_status == "failed",
        ).first() is not None
        any_uncertain = db.query(DeliveryLog).filter(
            DeliveryLog.broadcast_id == broadcast_id,
            DeliveryLog.delivery_status == "uncertain",
        ).first() is not None
        broadcast.resume_current_run = False
        if broadcast.broadcast_type == "recurring" and broadcast.status != "cancelled":
            next_run = utcnow() + recurrence_delta(broadcast.recurrence_rule)
            if broadcast.recurrence_end_at and next_run > as_utc(broadcast.recurrence_end_at):
                broadcast.status = "completed"
                broadcast.next_run_at = None
            else:
                broadcast.status = "scheduled"
                broadcast.next_run_at = next_run
        elif broadcast.broadcast_type == "scheduled":
            broadcast.status = "failed" if any_failed or any_uncertain else "completed"
            broadcast.next_run_at = None
        else:
            broadcast.status = "failed" if any_failed or any_uncertain else "completed"
        db.commit()
    except Exception:
        logger.exception("Unexpected error while processing broadcast %s", broadcast_id)
        db.rollback()
        raise
    finally:
        try:
            if bot_initialized:
                await bot.shutdown()
        finally:
            db.close()


async def worker_loop():
    recover_interrupted_broadcasts()
    record_service_heartbeat("worker", "running")
    last_heartbeat = time.monotonic()
    try:
        while running:
            if time.monotonic() - last_heartbeat >= 15:
                record_service_heartbeat("worker", "running")
                last_heartbeat = time.monotonic()
            broadcast_id, claimed_from_status = claim_next_broadcast()
            if broadcast_id:
                try:
                    await execute_broadcast(broadcast_id, claimed_from_status)
                except Exception:
                    await asyncio.sleep(2)
            else:
                await asyncio.sleep(float(os.getenv("WORKER_POLL_SECONDS", "2")))
    finally:
        record_service_heartbeat("worker", "stopped")


def stop_worker(signum, frame):
    global running
    running = False


def acquire_worker_lock():
    global worker_lock
    base_dir = Path(__file__).resolve().parent
    configured_data_dir = os.getenv("DATA_DIR", "").strip()
    data_dir = Path(configured_data_dir).expanduser() if configured_data_dir else base_dir / "data"
    if not data_dir.is_absolute():
        data_dir = base_dir / data_dir
    data_dir.mkdir(parents=True, exist_ok=True)
    worker_lock = (data_dir / "broadcast-worker.lock").open("w")
    try:
        fcntl.flock(worker_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        raise RuntimeError("Another broadcast worker already holds the worker lock") from exc


if __name__ == "__main__":
    acquire_worker_lock()
    signal.signal(signal.SIGTERM, stop_worker)
    signal.signal(signal.SIGINT, stop_worker)
    asyncio.run(worker_loop())
