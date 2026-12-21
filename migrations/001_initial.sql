-- SQLite initial schema. SQLAlchemy create_all performs the same initialization.
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username VARCHAR(150) NOT NULL UNIQUE,
    password_hash VARCHAR(255) NOT NULL,
    role VARCHAR(30) NOT NULL DEFAULT 'admin',
    is_active BOOLEAN NOT NULL DEFAULT 1,
    created_at DATETIME,
    last_login DATETIME
);
CREATE TABLE IF NOT EXISTS channels (
    id INTEGER PRIMARY KEY,
    telegram_chat_id VARCHAR(100) NOT NULL UNIQUE,
    title VARCHAR(255),
    username VARCHAR(255),
    chat_type VARCHAR(30) NOT NULL DEFAULT 'channel',
    description TEXT,
    is_active BOOLEAN NOT NULL DEFAULT 1,
    connection_status VARCHAR(50) NOT NULL DEFAULT 'unverified',
    last_successful_delivery DATETIME,
    last_error TEXT,
    created_at DATETIME,
    updated_at DATETIME
);

CREATE TABLE IF NOT EXISTS broadcasts (
    id INTEGER PRIMARY KEY,
    title VARCHAR(255) NOT NULL,
    message_text TEXT,
    media_path VARCHAR(500),
    media_type VARCHAR(30),
    broadcast_type VARCHAR(30) NOT NULL DEFAULT 'immediate',
    status VARCHAR(30) NOT NULL DEFAULT 'draft',
    scheduled_at DATETIME,
    recurrence_rule TEXT,
    recurrence_end_at DATETIME,
    next_run_at DATETIME,
    last_run_at DATETIME,
    resume_current_run BOOLEAN NOT NULL DEFAULT 0,
    created_at DATETIME,
    updated_at DATETIME
);

CREATE TABLE IF NOT EXISTS broadcast_recipients (
    id INTEGER PRIMARY KEY,
    broadcast_id INTEGER NOT NULL REFERENCES broadcasts(id) ON DELETE CASCADE,
    channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
    UNIQUE(broadcast_id, channel_id)
);

CREATE TABLE IF NOT EXISTS delivery_logs (
    id INTEGER PRIMARY KEY,
    broadcast_id INTEGER NOT NULL REFERENCES broadcasts(id) ON DELETE CASCADE,
    channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
    delivery_status VARCHAR(30) NOT NULL DEFAULT 'pending',
    telegram_message_id VARCHAR(100),
    error_message TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    sent_at DATETIME,
    UNIQUE(broadcast_id, channel_id)
);

CREATE TABLE IF NOT EXISTS settings (
    key VARCHAR(100) PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS service_heartbeats (
    service_name VARCHAR(50) PRIMARY KEY,
    state VARCHAR(30) NOT NULL,
    last_seen DATETIME NOT NULL,
    details TEXT
);
CREATE INDEX IF NOT EXISTS ix_delivery_status ON delivery_logs(delivery_status);
CREATE TABLE IF NOT EXISTS bot_control_state (
    id INTEGER PRIMARY KEY,
    enabled BOOLEAN NOT NULL DEFAULT 1,
    updated_at DATETIME NOT NULL,
    updated_by VARCHAR(150) NOT NULL DEFAULT 'system'
);
CREATE TABLE IF NOT EXISTS bot_control_audit (
    id INTEGER PRIMARY KEY,
    administrator VARCHAR(150) NOT NULL,
    previous_state BOOLEAN NOT NULL,
    new_state BOOLEAN NOT NULL,
    changed_at DATETIME NOT NULL
);
