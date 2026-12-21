from datetime import datetime, timezone
from sqlalchemy import (
    Boolean, Column, DateTime, ForeignKey, Integer, String, Text,
    UniqueConstraint, Index,
)
from sqlalchemy.orm import relationship
from database import Base


def utcnow():
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    username = Column(String(150), unique=True, nullable=False)
    password_hash = Column(String(255), nullable=False)
    role = Column(String(30), nullable=False, default="admin")
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime(timezone=True), default=utcnow)
    last_login = Column(DateTime(timezone=True), nullable=True)


class Channel(Base):
    __tablename__ = "channels"
    id = Column(Integer, primary_key=True)
    telegram_chat_id = Column(String(100), unique=True, nullable=False)
    title = Column(String(255), nullable=True)
    username = Column(String(255), nullable=True)
    chat_type = Column(String(30), nullable=False, default="channel")
    description = Column(Text, nullable=True)
    is_active = Column(Boolean, nullable=False, default=True)
    connection_status = Column(String(50), nullable=False, default="unverified")
    last_successful_delivery = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    deliveries = relationship("DeliveryLog", back_populates="channel", cascade="all, delete")


class Broadcast(Base):
    __tablename__ = "broadcasts"
    id = Column(Integer, primary_key=True)
    title = Column(String(255), nullable=False)
    message_text = Column(Text, nullable=True)
    media_path = Column(String(500), nullable=True)
    media_type = Column(String(30), nullable=True)
    broadcast_type = Column(String(30), nullable=False, default="immediate")
    status = Column(String(30), nullable=False, default="draft")
    scheduled_at = Column(DateTime(timezone=True), nullable=True)
    recurrence_rule = Column(Text, nullable=True)
    recurrence_end_at = Column(DateTime(timezone=True), nullable=True)
    next_run_at = Column(DateTime(timezone=True), nullable=True)
    last_run_at = Column(DateTime(timezone=True), nullable=True)
    resume_current_run = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime(timezone=True), default=utcnow)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    deliveries = relationship("DeliveryLog", back_populates="broadcast", cascade="all, delete")


class BroadcastRecipient(Base):
    __tablename__ = "broadcast_recipients"
    id = Column(Integer, primary_key=True)
    broadcast_id = Column(Integer, ForeignKey("broadcasts.id", ondelete="CASCADE"), nullable=False)
    channel_id = Column(Integer, ForeignKey("channels.id", ondelete="CASCADE"), nullable=False)
    __table_args__ = (UniqueConstraint("broadcast_id", "channel_id", name="uq_broadcast_recipient"),)


class DeliveryLog(Base):
    __tablename__ = "delivery_logs"
    id = Column(Integer, primary_key=True)
    broadcast_id = Column(Integer, ForeignKey("broadcasts.id", ondelete="CASCADE"), nullable=False)
    channel_id = Column(Integer, ForeignKey("channels.id", ondelete="CASCADE"), nullable=False)
    delivery_status = Column(String(30), nullable=False, default="pending")
    telegram_message_id = Column(String(100), nullable=True)
    error_message = Column(Text, nullable=True)
    attempts = Column(Integer, nullable=False, default=0)
    sent_at = Column(DateTime(timezone=True), nullable=True)
    __table_args__ = (
        UniqueConstraint("broadcast_id", "channel_id", name="uq_delivery_broadcast_channel"),
        Index("ix_delivery_status", "delivery_status"),
    )
    broadcast = relationship("Broadcast", back_populates="deliveries")
    channel = relationship("Channel", back_populates="deliveries")


class Setting(Base):
    __tablename__ = "settings"
    key = Column(String(100), primary_key=True)
    value = Column(Text, nullable=False)


class ServiceHeartbeat(Base):
    __tablename__ = "service_heartbeats"
    service_name = Column(String(50), primary_key=True)
    state = Column(String(30), nullable=False)
    last_seen = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    details = Column(Text, nullable=True)


class BotControlState(Base):
    __tablename__ = "bot_control_state"
    id = Column(Integer, primary_key=True, default=1)
    enabled = Column(Boolean, nullable=False, default=True)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_by = Column(String(150), nullable=False, default="system")


class BotControlAudit(Base):
    __tablename__ = "bot_control_audit"
    id = Column(Integer, primary_key=True)
    administrator = Column(String(150), nullable=False)
    previous_state = Column(Boolean, nullable=False)
    new_state = Column(Boolean, nullable=False)
    changed_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
