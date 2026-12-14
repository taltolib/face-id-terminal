"""attendance.device column (was only added by the Telegram bot at startup)

The web models (app/db/models.py: Attendance.device) need this column, but it
was missing from schema.sql and migration 001: only telegram_bot/main.py:init_db()
added it. Without the bot started first, the web scheduler failed with
"column attendance.device does not exist".

Revision ID: 002_attendance_device
Revises: 001_initial_schema
Create Date: 2026-12-14 11:00:00.000000

"""
from typing import Sequence, Union
from alembic import op

revision: str = '002_attendance_device'
down_revision: Union[str, None] = '001_initial_schema'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # IF NOT EXISTS: safe on databases where the bot already added them.
    op.execute("ALTER TABLE attendance ADD COLUMN IF NOT EXISTS device TEXT;")
    op.execute("CREATE INDEX IF NOT EXISTS idx_att_dev_serial ON attendance(device, serial_no);")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_att_dev_serial;")
    op.execute("ALTER TABLE attendance DROP COLUMN IF EXISTS device;")
