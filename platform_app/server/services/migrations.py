"""
Database migrations for SafeLane.

Adds columns that older databases are missing. Uses SQLAlchemy's inspector, which works on
both SQLite and PostgreSQL (v2 queried information_schema, which SQLite does not have).
"""
import logging
from sqlalchemy import inspect, text
from platform_app.server.services.db import engine

logger = logging.getLogger('safelane.platform')

# Column name -> DDL. Constants only: these strings are interpolated into ALTER TABLE.
REGISTRATION_COLUMNS = {
    "rollback_strategy": "VARCHAR DEFAULT 'branch' NOT NULL",
    "custom_holiday_dates": "TEXT",
    "deploy_window_start_utc": "INTEGER",
    "deploy_window_end_utc": "INTEGER",
}


async def add_missing_columns():
    """Add any missing columns to existing tables. Called during app startup."""
    async with engine.begin() as conn:
        existing = await conn.run_sync(
            lambda sync: {c["name"] for c in inspect(sync).get_columns("registrations")}
        )
        for name, ddl in REGISTRATION_COLUMNS.items():
            if name not in existing:
                logger.info("Adding %s column to registrations table", name)
                await conn.execute(text(f"ALTER TABLE registrations ADD COLUMN {name} {ddl}"))
