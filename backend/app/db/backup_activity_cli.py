"""Read the oldest unprotected change for the host's scheduled reminder."""

import argparse
import json
import sys
from uuid import UUID

from app.core.config import get_settings
from app.db.backup_activity import first_unbacked
from app.db.session import get_session_factory


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server-uuid", required=True)
    parser.add_argument("--stream")
    parser.add_argument("--through", type=int)
    args = parser.parse_args(argv)
    try:
        if str(UUID(args.server_uuid)) != args.server_uuid:
            raise ValueError("invalid_server_uuid")
        watermark = None
        if args.stream is not None or args.through is not None:
            watermark = {"stream_id": args.stream, "through_id": args.through}
        sessions = get_session_factory(get_settings())
        with sessions() as session:
            connection = session.connection()
            if connection.exec_driver_sql("SELECT @@server_uuid").scalar_one() != args.server_uuid:
                raise ValueError("foreign_server_uuid")
            oldest = first_unbacked(connection, watermark)
        print(json.dumps(oldest, separators=(",", ":")))
        return 0
    except Exception:
        # Settings and database driver errors may contain credentials.
        print("backup_activity_unavailable", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
