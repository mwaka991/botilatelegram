import json
import re
from pathlib import Path

from database import Base, SessionLocal, engine
from models import Channel


SEED_FILE = Path(__file__).with_name("initial_channels.json")
CHAT_ID_PATTERN = re.compile(r"^-100\d+$")
Base.metadata.create_all(engine)


def load_channel_ids():
    payload = json.loads(SEED_FILE.read_text(encoding="utf-8"))
    channel_ids = payload.get("channels")
    if not isinstance(channel_ids, list) or not channel_ids:
        raise ValueError("The initial channel seed must contain a non-empty channels list")
    if any(not isinstance(chat_id, str) or not CHAT_ID_PATTERN.fullmatch(chat_id)
           for chat_id in channel_ids):
        raise ValueError("The channel seed contains an invalid Telegram chat ID")
    if len(channel_ids) != len(set(channel_ids)):
        raise ValueError("The channel seed contains duplicate Telegram chat IDs")
    return channel_ids


def import_channels():
    channel_ids = load_channel_ids()
    db = SessionLocal()
    try:
        existing_ids = {
            row[0] for row in db.query(Channel.telegram_chat_id)
            .filter(Channel.telegram_chat_id.in_(channel_ids)).all()
        }
        added = 0
        for chat_id in channel_ids:
            if chat_id in existing_ids:
                continue
            db.add(Channel(
                telegram_chat_id=chat_id,
                chat_type="channel",
                is_active=True,
                connection_status="unverified",
            ))
            added += 1
        db.commit()
        return added, len(channel_ids) - added
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    inserted, existing = import_channels()
    print(f"Imported {inserted} destinations; preserved {existing} existing records.")
