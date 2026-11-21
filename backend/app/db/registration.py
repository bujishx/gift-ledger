"""NAS-local registration state, in the same MySQL transaction as business accounts.

The portable ledger dump has a frozen S011 schema. Admission settings and unused
invitations belong to the destination site, not to a ledger restored into it.
"""

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Integer,
    MetaData,
    String,
    Table,
    insert,
    inspect,
    select,
)
from sqlalchemy.dialects.mysql import insert as mysql_insert

from app.db import backup_activity

DATABASE = backup_activity.DATABASE
metadata = MetaData(schema=DATABASE)

policy = Table(
    "policy",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("lan_enabled", Boolean, nullable=False),
    Column("public_mode", String(6), nullable=False),
    CheckConstraint("id = 1"),
    CheckConstraint("public_mode IN ('open', 'closed', 'invite')"),
    mysql_engine="InnoDB",
)

invitations = Table(
    "invitations",
    metadata,
    Column("id", String(32), primary_key=True),
    Column("code_hash", String(64), nullable=False, unique=True),
    Column("created_at", BigInteger, nullable=False),
    Column("expires_at", BigInteger, nullable=False),
    Column("used_at", BigInteger),
    Column("revoked_at", BigInteger),
    mysql_engine="InnoDB",
)


business_sessions = Table(
    "business_sessions",
    metadata,
    Column("token_hash", String(64), primary_key=True),
    Column("user_id", Integer, nullable=False, index=True),
    Column("expires_at", BigInteger, nullable=False, index=True),
    mysql_engine="InnoDB",
)


# Operational receipts commit in the same InnoDB transaction as the ledger replacement.
personal_restore_receipts = Table(
    "personal_restore_receipts", metadata,
    Column("id", Integer, primary_key=True),
    Column("user_id", Integer, nullable=False, index=True),
    Column("account_key", String(64), nullable=False),
    Column("safety_token", String(43), nullable=False),
    Column("restored_at", BigInteger, nullable=False),
    Column("expires_at", BigInteger, nullable=False),
    Column("counts", String(256), nullable=False),
    mysql_engine="InnoDB",
)


def seed_policy(connection, legacy_open: bool) -> None:
    values = {
        "id": 1,
        "lan_enabled": legacy_open,
        "public_mode": "invite" if legacy_open else "closed",
    }
    if connection.dialect.name == "mysql":
        # A repeated initialize must never overwrite the owner's saved choices.
        statement = mysql_insert(policy).values(**values).on_duplicate_key_update(id=1)
    else:
        if connection.scalar(select(policy.c.id).where(policy.c.id == 1)) is not None:
            return
        statement = insert(policy).values(**values)
    connection.execute(statement)


def provision(root_engine, legacy_open: bool) -> None:
    """Called after the existing installer has verified the site and its local root socket."""
    with root_engine.begin() as connection:
        if DATABASE in inspect(connection).get_schema_names():
            tables = set(inspect(connection).get_table_names(schema=DATABASE))
            known_tables = {table.name for schema in (metadata, backup_activity.metadata)
                           for table in schema.tables.values()}
            if tables - known_tables:
                raise ValueError("unexpected_registration_tables")
        connection.exec_driver_sql(
            "CREATE DATABASE IF NOT EXISTS gift_ledger_registration "
            "CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin"
        )
        metadata.create_all(connection)
        backup_activity.metadata.create_all(connection)
        connection.exec_driver_sql(
            "GRANT SELECT, INSERT ON gift_ledger_registration.backup_ledger_changes "
            "TO 'gift_ledger_app'@%s", ("%",),
        )
        connection.exec_driver_sql(
            "GRANT SELECT ON gift_ledger_registration.backup_ledger_stream "
            "TO 'gift_ledger_app'@%s", ("%",),
        )
        connection.exec_driver_sql(
            "GRANT SELECT, UPDATE ON gift_ledger_registration.policy TO 'gift_ledger_app'@%s",
            ("%",),
        )
        connection.exec_driver_sql(
            "GRANT SELECT, INSERT, UPDATE ON gift_ledger_registration.invitations "
            "TO 'gift_ledger_app'@%s",
            ("%",),
        )
        connection.exec_driver_sql(
            "GRANT SELECT, INSERT, DELETE ON gift_ledger_registration.business_sessions "
            "TO 'gift_ledger_app'@%s", ("%",),
        )
        connection.exec_driver_sql(
            "GRANT SELECT, INSERT ON gift_ledger_registration.personal_restore_receipts "
            "TO 'gift_ledger_app'@%s", ("%",),
        )
        # MySQL DDL auto-commits; this last marker makes an interrupted setup retryable.
        seed_policy(connection, legacy_open)
        backup_activity.seed_stream(connection)
