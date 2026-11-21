from uuid import uuid4

import pytest
from sqlalchemy import create_engine

from app.db import backup_activity as activity
from app.db import backup_activity_cli


@pytest.fixture
def database(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'activity.db'}").execution_options(
        schema_translate_map={activity.DATABASE: None}
    )
    with engine.begin() as connection:
        activity.metadata.create_all(connection)
        activity.seed_stream(connection)
    try:
        yield engine
    finally:
        engine.dispose()


def test_cutoff_handles_writes_before_receipt_and_safe_replay(database, monkeypatch):
    with database.begin() as db:
        clean = activity.snapshot(db)
        assert activity.first_unbacked(db) is None
        assert clean["through_id"] == 0
        monkeypatch.setattr(activity.time, "time", lambda: 100)
        activity.record_change(db)
        earliest = activity.first_unbacked(db)
        monkeypatch.setattr(activity.time, "time", lambda: 200)
        activity.record_change(db)
        assert activity.first_unbacked(db) == earliest
        frozen = activity.snapshot(db)
    with database.begin() as db:
        # A write in the same wall-clock second, after the snapshot.
        activity.record_change(db)
        assert activity.first_unbacked(db) == earliest
        next_change = activity.first_unbacked(db, frozen)
        assert next_change["changed_at"] == 200 and next_change["id"] > frozen["through_id"]
        assert activity.acknowledge(db, frozen) == 2
        assert activity.first_unbacked(db) == next_change
        committed = activity.snapshot(db)
        assert activity.acknowledge(db, committed) == 1
        activity.seed_stream(db)
        assert activity.snapshot(db)["stream_id"] == clean["stream_id"]
        assert activity.first_unbacked(db, committed) is None
    with database.begin() as db:
        activity.record_change(db)
        assert activity.acknowledge(db, committed) == 0
        assert activity.first_unbacked(db)["id"] > committed["through_id"]


def test_failed_transactions_and_foreign_watermarks(database):
    with database.connect() as db:
        activity.record_change(db)
        db.rollback()
        assert activity.first_unbacked_at(db) is None
        activity.record_change(db)
        first = activity.first_unbacked(db)
        other = {"stream_id": uuid4().hex, "through_id": first["id"]}
        assert activity.first_unbacked(db, other) == first
        with pytest.raises(ValueError, match="foreign_"):
            activity.acknowledge(db, other)
        for watermark in (None, {}, other | {"through_id": True}, other | {"through_id": -1}):
            with pytest.raises(ValueError, match="invalid_"):
                activity.acknowledge(db, watermark)
        assert activity.first_unbacked(db) == first


def test_cli_failure_never_emits_connection_details(monkeypatch, capsys):
    def invalid_settings():
        raise ValueError("example-sensitive-connection-detail")

    monkeypatch.setattr(backup_activity_cli, "get_settings", invalid_settings)
    assert backup_activity_cli.main(["--server-uuid", str(uuid4())]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err.strip() == "backup_activity_unavailable"
