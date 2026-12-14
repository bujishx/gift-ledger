"""Time metadata for GiftLedger archives. Also shipped standalone to Python 3.8 hosts."""
import os
import shutil
import struct
from datetime import datetime, timedelta, timezone
from zipfile import ZIP_STORED, ZipInfo

# DOS has no zone. Use the site's default clock for older extractors and also
# carry the actual instant for extractors which understand Extended Timestamp.
SITE_ZONE = timezone(timedelta(hours=8))


def source_time(source):
    """CI pins the reviewed commit time. Local builds use a stable source mtime."""
    epoch = os.environ.get("GIFTLEDGER_SOURCE_EPOCH") or os.environ.get("SOURCE_DATE_EPOCH")
    seconds = int(epoch) if epoch else source.stat().st_mtime
    return datetime.fromtimestamp(seconds, timezone.utc)  # noqa: UP017 - DSM has Python 3.8


def zip_entry(name, instant, *, mode=0o100600, compression=ZIP_STORED):
    if isinstance(instant, str):
        instant = datetime.fromisoformat(instant.replace("Z", "+00:00"))
    if not isinstance(instant, datetime) or instant.utcoffset() is None:
        raise ValueError("Archive timestamp needs a time zone")
    local = instant.astimezone(SITE_ZONE)
    if not 1980 <= local.year <= 2107:
        raise ValueError("Archive timestamp outside ZIP range")
    entry = ZipInfo(name, local.timetuple()[:6])
    entry.create_system = 3
    entry.external_attr = mode << 16
    entry.compress_type = compression
    # 0x5455 has a signed 32-bit mtime. Never wrap a later date into the past.
    epoch = int(instant.timestamp())
    if epoch <= 0x7FFFFFFF:
        entry.extra = struct.pack("<HHBi", 0x5455, 5, 1, epoch)
    return entry


def write_file(archive, path, name, instant):
    """Stream a private file with the same timestamp as the rest of its set."""
    entry = zip_entry(name, instant)
    with path.open("rb") as source:
        entry.file_size = os.fstat(source.fileno()).st_size
        with archive.open(entry, "w") as target:
            shutil.copyfileobj(source, target, 1024 * 1024)
