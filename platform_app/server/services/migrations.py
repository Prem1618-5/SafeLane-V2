"""
Database migrations for SafeLane.

Adds columns that older databases are missing. Uses SQLAlchemy's inspector, which works on
both SQLite and PostgreSQL (v2 queried information_schema, which SQLite does not have).
"""
import logging
from sqlalchemy import inspect, text
from platform_app.server.services.db import engine

logger = logging.getLogger('safelane.platform')

# Table -> column -> DDL. Constants only: these strings are interpolated into ALTER TABLE.
NEW_COLUMNS = {
    "registrations": {
        "rollback_strategy": "VARCHAR DEFAULT 'branch' NOT NULL",
        "custom_holiday_dates": "TEXT",
        "deploy_window_start_utc": "INTEGER",
        "deploy_window_end_utc": "INTEGER",
        "github_repo_id": "BIGINT",
        "installation_id": "BIGINT",
        "gate_status": "VARCHAR",
    },
    "analysis_records": {"tests_json": "TEXT", "accepted_by": "VARCHAR"},
}


async def add_missing_columns():
    """Add any missing columns to existing tables. Called during app startup."""
    async with engine.begin() as conn:
        for table, columns in NEW_COLUMNS.items():
            existing = await conn.run_sync(lambda sync: {c["name"] for c in inspect(sync).get_columns(table)})
            for name, ddl in columns.items():
                if name not in existing:
                    logger.info("Adding %s.%s", table, name)
                    await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
        await conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_registrations_github_repo ON registrations (github_repo_id)"))
