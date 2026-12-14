"""Tables and columns that only the Telegram bot used to create

telegram_bot/main.py:init_db() creates these at bot startup, but they were
missing from schema.sql and earlier migrations. The web app (and
web/set_superadmin.py, which writes notify_prefs) failed on a fresh database
until the bot had been started once. Definitions copied from init_db();
IF NOT EXISTS keeps this safe on databases the bot already initialised.
Branch rows are still filled by the bot from its .env (BRANCHES).

Revision ID: 003_bot_owned_tables
Revises: 002_attendance_device
Create Date: 2026-12-14 11:30:00.000000

"""
from typing import Sequence, Union
from alembic import op

revision: str = '003_bot_owned_tables'
down_revision: Union[str, None] = '002_attendance_device'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("CREATE INDEX IF NOT EXISTS idx_att_time ON attendance(event_time);")
    op.execute("CREATE INDEX IF NOT EXISTS idx_att_emp_time ON attendance(emp_no, event_time);")
    op.execute("ALTER TABLE employees ADD COLUMN IF NOT EXISTS work_end TIME NOT NULL DEFAULT '18:00';")
    op.execute("""
        CREATE TABLE IF NOT EXISTS employee_aliases (
            alias_emp_no TEXT PRIMARY KEY,
            emp_no TEXT NOT NULL REFERENCES employees(emp_no) ON DELETE CASCADE,
            branch TEXT NOT NULL,
            dev_no TEXT NOT NULL,
            created_by TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CHECK (alias_emp_no <> emp_no)
        );""")
    op.execute("""
        CREATE TABLE IF NOT EXISTS notify_prefs (
            chat_id TEXT PRIMARY KEY,
            on_in BOOLEAN NOT NULL DEFAULT TRUE,
            on_out BOOLEAN NOT NULL DEFAULT TRUE,
            on_report BOOLEAN NOT NULL DEFAULT TRUE
        );""")
    op.execute("""
        CREATE TABLE IF NOT EXISTS branches (
            name TEXT PRIMARY KEY,
            prefix TEXT NOT NULL DEFAULT '',
            sort_order INT NOT NULL DEFAULT 0
        );""")
    op.execute("""
        CREATE TABLE IF NOT EXISTS device_clock (
            branch TEXT PRIMARY KEY,
            skew_seconds INTEGER NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        );""")
    op.execute("""
        CREATE TABLE IF NOT EXISTS web_login_tokens (
            token TEXT PRIMARY KEY,
            tg_id BIGINT NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL
        );""")
    op.execute("""
        CREATE TABLE IF NOT EXISTS admin_branches (
            tg_id BIGINT NOT NULL REFERENCES admins(tg_id) ON DELETE CASCADE,
            branch TEXT NOT NULL REFERENCES branches(name) ON DELETE CASCADE ON UPDATE CASCADE,
            PRIMARY KEY (tg_id, branch)
        );""")


def downgrade() -> None:
    for t in ("admin_branches", "web_login_tokens", "device_clock", "branches",
              "notify_prefs", "employee_aliases"):
        op.execute(f"DROP TABLE IF EXISTS {t};")
    op.execute("DROP INDEX IF EXISTS idx_att_emp_time;")
    op.execute("DROP INDEX IF EXISTS idx_att_time;")
