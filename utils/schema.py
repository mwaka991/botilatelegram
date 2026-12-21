from sqlalchemy import inspect, text

from database import engine


def migrate_runtime_schema():
    inspector = inspect(engine)
    if "broadcasts" in inspector.get_table_names():
        columns = {column["name"] for column in inspector.get_columns("broadcasts")}
        if "resume_current_run" not in columns:
            with engine.begin() as connection:
                connection.execute(text(
                    "ALTER TABLE broadcasts ADD COLUMN resume_current_run BOOLEAN NOT NULL DEFAULT FALSE"
                ))
