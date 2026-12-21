from functools import wraps

from sqlalchemy import select

from database import SessionLocal, engine
from models import Base, BotControlState


class BotDisabledError(RuntimeError):
    pass


def initialize_execution_control():
    Base.metadata.create_all(engine)
    from utils.schema import migrate_runtime_schema
    migrate_runtime_schema()
    db = SessionLocal()
    try:
        state = lock_control_state(db)
        if state is None:
            db.add(BotControlState(id=1, enabled=True, updated_by="system"))
            db.commit()
        else:
            db.rollback()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def lock_control_state(db):
    if engine.dialect.name == "sqlite":
        if db.in_transaction():
            db.commit()
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        return db.get(BotControlState, 1)
    return db.execute(
        select(BotControlState)
        .where(BotControlState.id == 1)
        .with_for_update()
    ).scalar_one_or_none()


def read_control_state(db):
    state = db.get(BotControlState, 1)
    if state is None:
        initialize_execution_control()
        state = db.get(BotControlState, 1)
    return state


def bot_is_enabled():
    db = SessionLocal()
    try:
        state = read_control_state(db)
        return bool(state and state.enabled)
    finally:
        db.close()


async def execute_telegram_call(operation, db=None, after_success=None):
    owns_session = db is None
    if owns_session:
        db = SessionLocal()
    try:
        state = lock_control_state(db)
        if state is None or not state.enabled:
            db.rollback()
            raise BotDisabledError("Global bot switch is OFF")
        result = await operation()
        if after_success:
            after_success(result)
        db.commit()
        return result
    except Exception:
        db.rollback()
        raise
    finally:
        if owns_session:
            db.close()


async def telegram_call_if_enabled(operation):
    try:
        return await execute_telegram_call(operation)
    except BotDisabledError:
        return None


def bot_enabled_handler(handler):
    @wraps(handler)
    async def guarded(*args, **kwargs):
        if not bot_is_enabled():
            return None
        return await handler(*args, **kwargs)
    return guarded
