from datetime import datetime, timezone

from database import SessionLocal
from models import ServiceHeartbeat


def record_service_heartbeat(service_name, state="running", details=None):
    db = SessionLocal()
    try:
        heartbeat = db.get(ServiceHeartbeat, service_name)
        if heartbeat is None:
            heartbeat = ServiceHeartbeat(service_name=service_name, state=state)
            db.add(heartbeat)
        heartbeat.state = state
        heartbeat.last_seen = datetime.now(timezone.utc)
        heartbeat.details = details
        db.commit()
    finally:
        db.close()
