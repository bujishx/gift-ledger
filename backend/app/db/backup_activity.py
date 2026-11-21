"""Site-local ledger changes awaiting a verified whole-site backup.

Each row belongs to the business transaction that changed the ledger. The
backup worker reads a cutoff while all writers are frozen. Acknowledgment can
then run after the site reopens, even if new transactions have committed.
"""

import re
import time
from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    Integer,
    MetaData,
    String,
    Table,
    delete,
    func,
    insert,
    or_,
    select,
    true,
)
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

DATABASE = "gift_ledger_registration"
metadata = MetaData(schema=DATABASE)
stream = Table(
    "backup_ledger_stream", metadata,
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("stream_id", String(32), nullable=False),
    CheckConstraint("id = 1"),
    mysql_engine="InnoDB",
)
changes = Table(
    "backup_ledger_changes", metadata,
    Column("id", BigInteger().with_variant(Integer, "sqlite"), primary_key=True),
    Column("changed_at", BigInteger, nullable=False, index=True),
    # A delayed backup receipt must never match a new row after the table empties.
    sqlite_autoincrement=True, mysql_engine="InnoDB",
)


def seed_stream(connection) -> None:
    values = {"id": 1, "stream_id": uuid4().hex}
    if connection.dialect.name == "mysql":
        statement = mysql_insert(stream).values(**values).on_duplicate_key_update(id=1)
    else:
        statement = sqlite_insert(stream).values(**values).on_conflict_do_nothing()
    connection.execute(statement)


def record_change(session) -> None:
    """Join the caller's transaction. The change has no effect on rollback."""
    session.execute(insert(changes).values(changed_at=int(time.time())))


def check_watermark(watermark: dict) -> None:
    if not (
        isinstance(watermark, dict) and set(watermark) == {"stream_id", "through_id"}
        and isinstance(watermark["stream_id"], str)
        and re.fullmatch("[0-9a-f]{32}", watermark["stream_id"])
        and type(watermark["through_id"]) is int
        and 0 <= watermark["through_id"] <= 2**63 - 1
    ):
        raise ValueError("invalid_backup_activity_watermark")


def first_unbacked(connection, verified_watermark: dict | None = None) -> dict | None:
    eligible = true()
    if verified_watermark is not None:
        check_watermark(verified_watermark)
        eligible = or_(stream.c.stream_id != verified_watermark["stream_id"],
                       changes.c.id > verified_watermark["through_id"])
    row = connection.execute(
        select(stream.c.stream_id, changes.c.id, changes.c.changed_at)
        .select_from(stream.outerjoin(changes, eligible))
        .where(stream.c.id == 1)
        .order_by(changes.c.changed_at, changes.c.id)
        .limit(1)
    ).mappings().one()
    return dict(row) if row["id"] is not None else None


def first_unbacked_at(connection, verified_watermark: dict | None = None) -> int | None:
    first = first_unbacked(connection, verified_watermark)
    return first["changed_at"] if first else None


def snapshot(connection) -> dict:
    """Call only while writers are stopped and their transactions have drained."""
    cutoff = select(func.coalesce(func.max(changes.c.id), 0)).scalar_subquery()
    return dict(connection.execute(
        select(stream.c.stream_id, cutoff.label("through_id")).where(stream.c.id == 1)
    ).mappings().one())


def acknowledge(connection, watermark: dict) -> int:
    """Retire exactly the changes covered by a verified backup, within caller's transaction."""
    check_watermark(watermark)
    current = connection.execute(
        select(stream.c.stream_id).where(stream.c.id == 1).with_for_update()
    ).scalar_one()
    if current != watermark["stream_id"]:
        raise ValueError("foreign_backup_activity_watermark")
    result = connection.execute(delete(changes).where(changes.c.id <= watermark["through_id"]))
    return result.rowcount
