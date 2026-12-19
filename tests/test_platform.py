import os
import tempfile

os.environ["SESSION_SECRET"] = "test-session-secret-value-that-is-long-enough"
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="botilatelegram-tests-")
os.environ["ADMIN_USERNAME"] = "admin"
os.environ["ADMIN_PASSWORD"] = "test-password-long"
os.environ["COOKIE_SECURE"] = "false"

from fastapi.testclient import TestClient
from database import SessionLocal
from models import Channel, Broadcast, DeliveryLog, ServiceHeartbeat
import app as app_module


client = TestClient(app_module.app)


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
