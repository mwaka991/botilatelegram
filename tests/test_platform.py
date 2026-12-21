import os
import tempfile
import asyncio
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor

import pytest

os.environ["SESSION_SECRET"] = "test-session-secret-value-that-is-long-enough"
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="botilatelegram-tests-")
os.environ["ADMIN_USERNAME"] = "admin"
os.environ["ADMIN_PASSWORD"] = "test-password-long"
os.environ["COOKIE_SECURE"] = "false"

from fastapi.testclient import TestClient
from database import SessionLocal
from models import (
    User, Channel, Broadcast, BroadcastRecipient, DeliveryLog, ServiceHeartbeat,
    BotControlState, BotControlAudit,
)
import app as app_module
import worker as worker_module
from utils.execution import bot_is_enabled, initialize_execution_control


client = TestClient(app_module.app)


@pytest.fixture(autouse=True)
def restore_global_state():
    initialize_execution_control()
    db = SessionLocal()
    db.query(DeliveryLog).delete()
    db.query(BroadcastRecipient).delete()
    db.query(Broadcast).delete()
    db.query(Channel).delete()
    db.query(BotControlAudit).delete()
    for user in db.query(User).all():
        user.role = "admin"
    control = db.get(BotControlState, 1)
    control.enabled = True
    db.commit()
    db.close()
    yield


def login():
    client.cookies.clear()
    page = client.get("/login")
    csrf = page.cookies["csrf"]
    response = client.post("/login", data={
        "username": "admin",
        "password": "test-password-long",
        "csrf": csrf,
    }, follow_redirects=False)
    assert response.status_code == 302
    return response


def test_login_and_dashboard():
    response = login()
    assert response.status_code == 302
    dashboard = client.get("/")
    assert dashboard.status_code == 200


def test_health():
    assert client.get("/health").json()["status"] == "ok"


def test_channel_crud_mocked(monkeypatch):
    login()
    monkeypatch.setattr(app_module, "get_chat", fake_get_chat)

    page = client.get("/channels", follow_redirects=False)
    assert page.status_code == 200
    csrf = page.cookies["csrf"]
    response = client.post("/channels", data={
        "telegram_chat_id": "-100123",
        "csrf": csrf,
    }, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/channels"

    db = SessionLocal()
    channel = db.query(Channel).filter(Channel.telegram_chat_id == "-100123").first()
    assert channel is not None
    assert channel.title == "Test Channel"
    channel_id = channel.id
    db.close()

    page = client.get("/channels")
    csrf = page.cookies["csrf"]
    assert client.post(f"/channels/{channel_id}/toggle", data={"csrf": csrf},
                       follow_redirects=False).status_code == 303
    assert client.post(f"/channels/{channel_id}/delete", data={"csrf": csrf},
                       follow_redirects=False).status_code == 303


def test_channel_id_saved_when_telegram_unavailable(monkeypatch):
    login()

    async def unavailable_chat(_chat_id):
        raise RuntimeError("Telegram is not configured")

    monkeypatch.setattr(app_module, "get_chat", unavailable_chat)
    page = client.get("/channels", follow_redirects=False)
    response = client.post("/channels", data={
        "telegram_chat_id": "-100124",
        "csrf": page.cookies["csrf"],
    }, follow_redirects=False)
    assert response.status_code == 303
    assert "warning=" in response.headers["location"]

    db = SessionLocal()
    channel = db.query(Channel).filter(Channel.telegram_chat_id == "-100124").one()
    assert channel.title is None
    assert channel.is_active is True
    assert channel.connection_status == "unverified"
    db.close()


def test_admin_can_view_service_health(monkeypatch):
    login()
    monkeypatch.setattr(app_module, "check_telegram_api", fake_api_status)
    from datetime import datetime, timezone
    db = SessionLocal()
    db.add(ServiceHeartbeat(service_name="bot", state="running",
                            last_seen=datetime.now(timezone.utc)))
    db.add(ServiceHeartbeat(service_name="worker", state="stopped",
                            last_seen=datetime.now(timezone.utc)))
    db.commit()
    db.close()

    response = client.get("/api/status")
    assert response.status_code == 200
    result = response.json()
    assert result["bot"]["state"] == "running"
    assert result["worker"]["state"] == "stopped"
    assert result["telegram_api"] == "connected"


def test_dashboard_displays_global_bot_switch():
    login()
    response = client.get("/")
    assert response.status_code == 200
    assert 'id="master-switch"' in response.text
    assert "RUNNING" in response.text


def test_global_switch_requires_auth_and_csrf():
    client.cookies.clear()
    assert client.post("/api/bot-control", data={
        "enabled": "false", "csrf": "bad",
    }).status_code == 401
    login()
    page = client.get("/", follow_redirects=False)
    csrf = page.cookies["csrf"]
    response = client.post("/api/bot-control", data={
        "enabled": "false", "csrf": "wrong",
    })
    assert response.status_code == 403


def test_global_switch_audits_changes_and_persists():
    login()
    page = client.get("/", follow_redirects=False)
    csrf = page.cookies["csrf"]
    off = client.post("/api/bot-control", data={"enabled": "false", "csrf": csrf})
    assert off.status_code == 200
    assert off.json()["enabled"] is False
    initialize_execution_control()
    assert not bot_is_enabled()

    db = SessionLocal()
    audit = db.query(BotControlAudit).one()
    assert audit.previous_state is True
    assert audit.new_state is False
    assert audit.administrator == "admin"
    db.close()

    on = client.post("/api/bot-control", data={"enabled": "true", "csrf": csrf})
    assert on.status_code == 200
    assert on.json()["enabled"] is True


def test_non_admin_cannot_change_global_switch():
    login()
    page = client.get("/")
    db = SessionLocal()
    db.query(User).filter(User.username == "admin").one().role = "viewer"
    db.commit()
    db.close()
    response = client.post("/api/bot-control", data={
        "enabled": "false", "csrf": page.cookies["csrf"],
    })
    assert response.status_code == 403
    assert bot_is_enabled()


def test_new_broadcasts_and_worker_claims_are_blocked_when_off():
    login()
    page = client.get("/broadcast")
    db = SessionLocal()
    db.get(BotControlState, 1).enabled = False
    db.add(Broadcast(title="Queued before shutdown", message_text="x",
                     status="pending", broadcast_type="immediate"))
    db.commit()
    db.close()

    response = client.post("/broadcast", data={
        "title": "Should not queue", "message_text": "x",
        "broadcast_type": "immediate", "target": "all",
        "csrf": page.cookies["csrf"],
    }, follow_redirects=False)
    assert response.status_code == 409
    assert worker_module.claim_next_broadcast() == (None, None)


def test_multiple_workers_cannot_claim_same_broadcast():
    db = SessionLocal()
    broadcast = Broadcast(title="Atomic claim", message_text="x", status="pending")
    db.add(broadcast)
    db.commit()
    broadcast_id = broadcast.id
    db.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(lambda _: worker_module.claim_next_broadcast(), range(2)))
    claimed = [claim for claim in claims if claim[0] == broadcast_id]
    assert len(claimed) == 1


def test_resume_skips_expired_one_time_and_keeps_recurring_rule():
    login()
    page = client.get("/")
    db = SessionLocal()
    db.get(BotControlState, 1).enabled = False
    now = datetime.now(timezone.utc)
    expired = Broadcast(
        title="Expired once", message_text="x", broadcast_type="scheduled",
        status="paused_global", next_run_at=now - timedelta(hours=2),
    )
    recurring = Broadcast(
        title="Recurring", message_text="y", broadcast_type="recurring",
        status="paused_global", recurrence_rule="4h",
        next_run_at=now - timedelta(hours=8),
    )
    db.add_all([expired, recurring])
    db.commit()
    expired_id, recurring_id = expired.id, recurring.id
    db.close()

    response = client.post("/api/bot-control", data={
        "enabled": "true", "csrf": page.cookies["csrf"],
    })
    assert response.status_code == 200
    db = SessionLocal()
    assert db.get(Broadcast, expired_id).status == "missed"
    resumed = db.get(Broadcast, recurring_id)
    assert resumed.recurrence_rule == "4h"
    assert resumed.status == "scheduled"
    next_run = resumed.next_run_at
    if next_run.tzinfo is None:
        next_run = next_run.replace(tzinfo=timezone.utc)
    assert next_run > datetime.now(timezone.utc)
    db.close()


def test_off_pauses_queued_immediate_jobs_and_default_resume_marks_them_missed():
    login()
    page = client.get("/")
    db = SessionLocal()
    pending = [
        Broadcast(title=f"Queued {index}", message_text="x",
                  broadcast_type="immediate", status="pending")
        for index in range(2)
    ]
    db.add_all(pending)
    db.commit()
    ids = [broadcast.id for broadcast in pending]
    db.close()

    csrf = page.cookies["csrf"]
    off = client.post("/api/bot-control", data={"enabled": "false", "csrf": csrf})
    assert off.status_code == 200
    db = SessionLocal()
    assert all(db.get(Broadcast, broadcast_id).status == "paused_global" for broadcast_id in ids)
    db.close()

    on = client.post("/api/bot-control", data={"enabled": "true", "csrf": csrf})
    assert on.status_code == 200
    db = SessionLocal()
    assert all(db.get(Broadcast, broadcast_id).status == "missed" for broadcast_id in ids)
    db.close()


def test_guarded_telegram_call_never_dispatches_when_off():
    from utils.execution import BotDisabledError, execute_telegram_call

    db = SessionLocal()
    db.get(BotControlState, 1).enabled = False
    db.commit()
    db.close()
    sent = []

    async def fake_send():
        sent.append(True)

    with pytest.raises(BotDisabledError):
        asyncio.run(execute_telegram_call(fake_send))
    assert sent == []


def test_automatic_distribution_is_blocked_off_and_works_on():
    from handlers.messages import post_content_to_single_channel

    class FakeBot:
        def __init__(self):
            self.sent = 0

        async def send_message(self, **_kwargs):
            self.sent += 1
            return SimpleNamespace(message_id=self.sent)

    db = SessionLocal()
    db.get(BotControlState, 1).enabled = False
    db.commit()
    db.close()
    bot = FakeBot()
    context = SimpleNamespace(bot=bot)
    message = SimpleNamespace(text="hello", text_html="hello")

    assert not asyncio.run(post_content_to_single_channel(
        context, "text", -100123, message,
    ))
    assert bot.sent == 0

    db = SessionLocal()
    db.get(BotControlState, 1).enabled = True
    db.commit()
    db.close()
    assert asyncio.run(post_content_to_single_channel(
        context, "text", -100123, message,
    ))
    assert bot.sent == 1


def test_worker_pauses_after_off_without_repeating_successful_delivery(monkeypatch):
    db = SessionLocal()
    channels = [
        Channel(telegram_chat_id="-100701", title="A", is_active=True),
        Channel(telegram_chat_id="-100702", title="B", is_active=True),
    ]
    db.add_all(channels)
    db.flush()
    broadcast = Broadcast(
        title="Stop mid-run", message_text="test", status="sending",
        broadcast_type="scheduled", scheduled_at=datetime.now(timezone.utc),
        next_run_at=datetime.now(timezone.utc),
        last_run_at=datetime.now(timezone.utc) - timedelta(minutes=1),
        resume_current_run=True,
    )
    db.add(broadcast)
    db.flush()
    db.add_all([
        DeliveryLog(broadcast_id=broadcast.id, channel_id=channel.id,
                    delivery_status="pending")
        for channel in channels
    ])
    db.commit()
    broadcast_id = broadcast.id
    db.close()

    class FakeBot:
        async def initialize(self):
            pass

        async def shutdown(self):
            pass

    monkeypatch.setattr(worker_module, "new_bot", FakeBot)
    sent = []

    async def fake_send(_bot, chat_id, *_args):
        sent.append(chat_id)
        return SimpleNamespace(message_id=len(sent))

    monkeypatch.setattr(worker_module, "send_broadcast", fake_send)
    original_call = worker_module.execute_telegram_call

    async def turn_off_after_first(operation, db=None, after_success=None):
        result = await original_call(operation, db=db, after_success=after_success)
        if len(sent) == 1:
            control_db = SessionLocal()
            control_db.get(BotControlState, 1).enabled = False
            control_db.commit()
            control_db.close()
        return result

    monkeypatch.setattr(worker_module, "execute_telegram_call", turn_off_after_first)
    asyncio.run(worker_module.execute_broadcast(broadcast_id, "scheduled"))

    db = SessionLocal()
    persisted = db.get(Broadcast, broadcast_id)
    statuses = [row.delivery_status for row in db.query(DeliveryLog)
                .filter(DeliveryLog.broadcast_id == broadcast_id)
                .order_by(DeliveryLog.channel_id).all()]
    assert len(sent) == 1
    assert statuses == ["success", "pending"]
    assert persisted.status == "paused_global"
    assert persisted.resume_current_run is True
    db.close()


async def fake_get_chat(chat_id):
    return {"id": chat_id, "title": "Test Channel", "username": "test", "chat_type": "channel"}


async def fake_api_status():
    return "connected"


def test_broadcast_modes(monkeypatch):
    login()
    monkeypatch.setattr(app_module, "get_chat", fake_get_chat)
    db = SessionLocal()
    channel = Channel(telegram_chat_id="-100999", title="Broadcast Channel",
                      chat_type="channel", is_active=True, connection_status="accessible")
    db.add(channel)
    db.commit()
    db.close()

    page = client.get("/broadcast", follow_redirects=False)
    assert page.status_code == 200
    csrf = page.cookies["csrf"]
    response = client.post("/broadcast", data={
        "title": "Immediate test",
        "message_text": "Hello channels",
        "broadcast_type": "immediate",
        "target": "all",
        "channel_ids": "",
        "scheduled_at": "",
        "recurrence_rule": "",
        "recurrence_end_at": "",
        "parse_mode": "HTML",
        "csrf": csrf,
    }, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/history"

    db = SessionLocal()
    broadcast = db.query(Broadcast).filter(Broadcast.title == "Immediate test").first()
    assert broadcast is not None
    assert broadcast.status == "pending"
    assert db.query(DeliveryLog).filter(
        DeliveryLog.broadcast_id == broadcast.id
    ).count() >= 1
    db.close()
