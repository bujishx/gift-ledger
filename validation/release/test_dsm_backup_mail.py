"""Closed-browser DSM backup mail, with a fake relay and isolated station fixtures."""
import contextlib
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

SITE = Path(__file__).resolve().parents[2] / "deploy/single_yaml"
sys.path.insert(0, str(SITE))
if os.name == "posix":
    import backup_mail as mail
    import maintenance_host as host


@unittest.skipUnless(os.name == "posix", "Linux host helper")
class Transport(unittest.TestCase):
    def setUp(self):
        self.cfg = {"project": "test-site", "instance": "local-fixture"}
        self.address = "dsm-test+owner@example.org"

    def test_single_recipient_and_no_options_or_headers_from_inputs(self):
        for bad in ("-C@other.test", "a@x.y,b@x.y", "name <a@x.y>", "a@x.y\nBcc: hidden@x.y",
                    "a..b@example.org", "a@x..y", "a@legacy", "", None):
            self.assertFalse(mail.valid_recipient(bad), bad)
        with patch.object(subprocess, "run", return_value=Mock(returncode=0)) as send:
            mail.submit(host, self.cfg, self.address, "event1", "整站备份失败", "时间和原因")
            argv = send.call_args.args[0]
            self.assertEqual(argv, ["/usr/bin/ssmtp", self.address])
            raw = send.call_args.kwargs["input"]
            parsed = BytesParser(policy=policy.default).parsebytes(raw)
            self.assertEqual(parsed["To"], self.address)
            self.assertIn("整站备份失败", parsed["Subject"])
            self.assertEqual(parsed.get_content().strip(), "时间和原因")
            self.assertNotIn("Bcc", parsed)
            previous = parsed["Message-ID"]
            mail.submit(host, self.cfg, self.address, "event1", "整站备份失败", "同一事件重试")
            self.assertEqual(BytesParser().parsebytes(send.call_args.kwargs["input"])["Message-ID"], previous)
            with self.assertRaisesRegex(host.HostError, "invalid_backup_mail_recipient"):
                mail.submit(host, self.cfg, "-x@x.test", "event1", "测试", "")
            self.assertEqual(send.call_count, 2)

    def test_transient_and_permanent_transport_errors_surface_without_relay_text(self):
        with patch.object(subprocess, "run", side_effect=[Mock(returncode=1),
                subprocess.TimeoutExpired("ssmtp-fixture", 45), FileNotFoundError()]):
            for _ in range(3):
                with self.assertRaisesRegex(host.HostError, "^backup_mail_delivery_failed$"):
                    mail.submit(host, self.cfg, self.address, "evt", "备份失败", "")

    def test_only_unique_dsm_recipient_is_adopted_never_the_sender(self):
        def profiles(*emails):
            return {"profiles": [{"target_type": "mail", "target_config": {"mail": e},
                                  "sender": "other@example.org"} for e in emails]}
        with patch.object(mail, "dsm_notification_settings", return_value=profiles(self.address)) as query:
            self.assertEqual(mail.unique_dsm_recipient(host), self.address)
            query.assert_called_once_with(host, "Advance.FilterSettings.Profile", "list")
        for settings in (profiles(), profiles(self.address, "other@example.org"), profiles(""),
                         profiles(self.address + ";other@example.org"), profiles(["nested@example.org"])):
            with patch.object(mail, "dsm_notification_settings", return_value=settings) as query:
                with self.assertRaisesRegex(host.HostError, "dsm_recipient_not_unique"):
                    mail.unique_dsm_recipient(host)
                self.assertEqual(query.call_count, 1)
        with patch.object(mail, "dsm_notification_settings",
                          side_effect=[None, {"mail": [self.address], "sender": "other@example.org"}]):
            self.assertEqual(mail.unique_dsm_recipient(host), self.address)

    def test_each_failure_is_independent_of_later_success_and_can_retry_after_partial_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            ids = ["1" * 32, "2" * 32]
            for event in ids:
                (folder / (event + ".json")).write_text(json.dumps(
                    {"project": "test-site", "instance_id": "local-fixture", "event_id": event,
                     "attempted_at": datetime.now(timezone.utc).isoformat(), "code": "backup_failed"}))
            @contextlib.contextmanager
            def queue(*args):
                fd = os.open(tmp, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    yield fd
                finally:
                    os.close(fd)
            def read_json(h, fd, name):
                with os.fdopen(os.open(name, os.O_RDONLY, dir_fd=fd), "rb") as stream:
                    return json.load(stream)
            with (patch.object(mail, "queue", queue), patch.object(mail, "private_directory"),
                  patch.object(mail, "private_json", side_effect=read_json),
                  patch.object(mail, "submit", side_effect=[None, host.HostError("temporary"), None]) as send):
                with self.assertRaisesRegex(host.HostError, "temporary"):
                    mail.deliver_failures(host, self.cfg, self.address)
                self.assertEqual([p.name for p in folder.glob("*.json")], [ids[1] + ".json"])
                # A later successful backup has no bearing on pending failures.
                self.assertEqual(mail.deliver_failures(host, self.cfg, self.address), 1)
                self.assertEqual(mail.deliver_failures(host, self.cfg, self.address), 0)
                name = ids[0] + ".json"
                (folder / name).write_bytes((folder / "sent" / name).read_bytes())
                self.assertEqual(mail.deliver_failures(host, self.cfg, self.address), 0)
                self.assertFalse((folder / name).exists())
                self.assertEqual([args.args[3] for args in send.call_args_list], [ids[0], ids[1], ids[1]])

    def test_unchanged_book_weekly_repeat_365_day_boundary_and_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp).resolve()
            first = 1700000000
            oldest = {"id": 12, "changed_at": first, "stream_id": "a" * 32}
            def read_state(h, fd, name):
                return json.loads((state / name).read_text())
            with (patch.object(host, "first_unbacked", create=True, return_value=None) as read_first,
                  patch.object(mail, "private_json", side_effect=read_state),
                  patch.object(mail, "submit") as send,
                  patch.object(mail.time, "time") as clock):
                clock.return_value = first + 1000 * 86400
                self.assertEqual(mail.deliver_overdue(host, state, self.cfg, self.address), 0)
                read_first.return_value = oldest
                clock.return_value = first + mail.YEAR - 1
                self.assertEqual(mail.deliver_overdue(host, state, self.cfg, self.address), 0)
                clock.return_value += 1
                self.assertEqual(mail.deliver_overdue(host, state, self.cfg, self.address), 1)
                clock.return_value += mail.WEEK - 1
                self.assertEqual(mail.deliver_overdue(host, state, self.cfg, self.address), 0)
                clock.return_value += 1
                self.assertEqual(mail.deliver_overdue(host, state, self.cfg, self.address), 1)
                read_first.return_value = None
                self.assertEqual(mail.deliver_overdue(host, state, self.cfg, self.address), 0)
                self.assertEqual(send.call_count, 2)

    @unittest.skipUnless(sys.platform == "linux" and os.geteuid() == 0, "requires Linux root")
    def test_real_host_permissions_sender_retries_and_foreign_events_are_never_acknowledged(self):
        with tempfile.TemporaryDirectory(dir="/root") as tmp:
            root = Path(tmp)
            state = root / "state"
            station = root / "station"
            state.mkdir(mode=0o700)
            station.mkdir(mode=0o700)
            engine = station / mail.ENGINE
            engine.mkdir(mode=0o700)
            queue = engine / mail.QUEUE
            queue.mkdir(mode=0o700)
            cfg = dict(self.cfg, station=str(station), station_inode=host.identity(station.stat()))
            with patch.object(mail, "unique_dsm_recipient", return_value=self.address), patch("builtins.print"):
                mail.configure(host, state, cfg, use_dsm_recipient=True)
            self.assertEqual((state / mail.SETTINGS).stat().st_mode & 0o777, 0o600)
            event = "a" * 32
            row = dict(event_id=event, project=cfg["project"], instance_id=cfg["instance"],
                       attempted_at="2026-11-21T02:04:00+00:00", code="fixture_failure")
            path = queue / (event + ".json")
            host.atomic_file(path, host.encoded(row), 0o600)
            with (patch.object(subprocess, "run", side_effect=[Mock(returncode=1), Mock(returncode=0)]) as send,
                  patch.object(host, "first_unbacked", create=True, return_value=None) as reader,
                  patch("builtins.print")):
                with self.assertRaisesRegex(host.HostError, "backup_mail_delivery_failed"):
                    mail.deliver(host, state, cfg, event)
                self.assertTrue(path.exists())
                self.assertEqual(mail.deliver(host, state, cfg, event), 0)
                self.assertTrue(path.exists())
                self.assertEqual(send.call_count, 1)
                reader.assert_not_called()
                self.assertEqual(mail.deliver(host, state, cfg), 0)
                self.assertFalse(path.exists())
                self.assertTrue((queue / "sent" / path.name).is_file())
                reader.assert_called_once_with(cfg)
                row["instance_id"] = "other-instance"
                host.atomic_file(path, host.encoded(row), 0o600)
                with self.assertRaisesRegex(host.HostError, "invalid_backup_mail_event"):
                    mail.deliver(host, state, cfg, event)
                self.assertTrue(path.exists())
                self.assertEqual(send.call_count, 2)


if __name__ == "__main__":
    unittest.main()
