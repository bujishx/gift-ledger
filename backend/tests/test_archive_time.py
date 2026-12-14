"""Archive clocks, member bytes and legacy compatibility using synthetic data only."""

import gzip
import hashlib
import io
import json
import struct
from datetime import datetime
from zipfile import ZipFile, ZipInfo

import pytest

from app.services import database_backup as db
from app.services.archive_time import zip_entry
from app.services.personal_backup import _zip_info
from maintenance import recovery_set as recovery

CREATED = "2026-12-13T16:03:05.123456+00:00"
LOCAL = (2026, 12, 14, 0, 3, 4)  # Two-second DOS precision, after midnight.


def test_exact_seconds_and_local_fallback():
    stamp = datetime.fromisoformat(CREATED)
    for entry in (zip_entry("a", CREATED), _zip_info("b", stamp)):
        assert entry.date_time[:5] == LOCAL[:5]
        assert struct.unpack("<HHBi", entry.extra) == (0x5455, 5, 1, int(stamp.timestamp()))
    assert zip_entry("a", "2026-12-14T00:03:05+08:00").extra == zip_entry("a", CREATED).extra
    assert zip_entry("a", "2040-01-01T00:00:00Z").extra == b""
    for value in (None, "invalid", "2026-12-13", "1970-01-01T00:00:00Z", "2108-01-01T00:00:00Z"):
        with pytest.raises(ValueError):
            zip_entry("a", value)


def test_database_both_writers_legacy_reader_and_recovery_set(tmp_path):
    sql = b"SELECT 1;"
    dump = tmp_path / "dump.sql.gz"
    dump.write_bytes(gzip.compress(sql))
    package = tmp_path / "sample.gladminbackup"
    schema = "schema_v2_s011"
    manifest = dict(
        format=db.FORMAT_NAME,
        format_version=db.FORMAT_VERSION,
        backup_id=db.new_backup_id(),
        backup_type="manual",
        created_at=CREATED,
        database="example",
        schema_revision=schema,
        alembic_version=schema,
        application_version="1.5.0",
        mysqldump_version="8.4",
        sql_sha256=hashlib.sha256(sql).hexdigest(),
        sql_size=len(sql),
        tables={"example": 0},
    )
    kwargs = dict(manifest=manifest, gzip_sql_path=dump)
    data = db.build_admin_backup_package(**kwargs)
    db.write_admin_backup_package(**kwargs, output_path=package)
    assert data == package.read_bytes()
    with pytest.raises(db.DatabaseBackupError):
        db.write_admin_backup_package(**kwargs, output_path=package)
    assert data == package.read_bytes()
    legacy = io.BytesIO()
    with ZipFile(package) as z, ZipFile(legacy, "w") as old:
        assert {item.date_time for item in z.infolist()} == {LOCAL}
        assert z.read("dump.sql.gz") == dump.read_bytes()
        for entry in z.infolist():
            old.writestr(ZipInfo(entry.filename), z.read(entry), compress_type=entry.compress_type)
    assert db.parse_admin_backup(legacy.getvalue()) == db.parse_admin_backup(data)

    record = dict(
        backup_id=manifest["backup_id"],
        backup_type="manual",
        database="example",
        schema_revision=schema,
        created_at=CREATED,
        completed_at="2026-12-13T16:04:02Z",
        size=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        success=True,
        verified=False,
        offsite_status="not_configured",
        offsite_sha256=None,
        failure_summary=None,
        restore_target=None,
        restore_structure_verified_at=None,
    )
    index = tmp_path / "index.json"
    index.write_text(json.dumps({"version": 2, "entries": [record]}))
    config = tmp_path / "example"
    config.write_bytes(b"test")
    provenance = dict(
        application_version="1.5.0",
        schema_revision=schema,
        source_ref="test",
        images={role: "sha256:" + "0" * 64 for role in ("api", "web", "db")},
    )
    fingerprint = dict(
        algorithm="sha256-canonical-v1",
        schema_revision=schema,
        tables={"example": {"rows": 0, "sha256": "0" * 64}},
    )
    path = recovery.build_recovery_set(
        tmp_path / "out",
        package,
        record,
        provenance,
        fingerprint,
        dict.fromkeys(recovery.CONFIG_WHITELIST, config),
        {"admin-backups/index.json": index},
    )
    with ZipFile(path) as archive:
        assert {i.date_time for i in archive.infolist()} == {(2026, 12, 14, 0, 4, 2)}
        assert archive.read("database/" + record["backup_id"] + ".gladminbackup") == data
