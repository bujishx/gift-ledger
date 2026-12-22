"""Exercise success receipts, stale IDs, real failures and interrupted cleanup."""
import json
import sys
import tempfile
import unittest
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "deploy/single_yaml"))
import dsm_deploy as d
import finish_jobs as jobs


class Tests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.station = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.before, self.rows = {}, {}
        self.stops = []
        for i, role in enumerate(d.ROLES, 1):
            cid = str(i) * 64
            self.before[role] = dict(Id=cid, State=dict(StartedAt="0001-01-01T00:00:00Z"))
            config = dict(Labels={"com.docker.compose.project": "demo",
                                  "com.docker.compose.project.working_dir": str(self.station)})
            state = dict(StartedAt=f"2020-01-01T00:00:0{i}.123Z", Status="running",
                         OOMKilled=False, ExitCode=0, Health=dict(Status="healthy"))
            row = dict(Config=config, Id=cid, State=state, RestartCount=0, Image="sha256:" + cid,
                       Name="/demo-" + role + "-1", Mounts=[])
            if role in d.JOBS:
                config.update(Env=["GIFTLEDGER_JOB_WAIT=1"], Cmd=[role],
                              Healthcheck=dict(Test=["CMD", "cat", "/tmp/giftledger-ready.json"]))
                row["HostConfig"] = dict(ReadonlyRootfs=True, Privileged=False, NetworkMode="none",
                                         Tmpfs={"/tmp": "rw,noexec,nosuid,nodev,size=128m"})
                proof = [role, "demo", "instance", cid[:12], d.started(row) + 1]
                state["Health"]["Log"] = [dict(Output=json.dumps(proof), ExitCode=0)]
                if role == "initialize":
                    row["Mounts"].append(dict(Type="bind", Source=str(self.station / "data/root_config"),
                                              RW=True, Destination="/work/site"))
            self.rows[role] = row
        stack.enter_context(patch.object(d, "inventory", side_effect=lambda *a, **kw: deepcopy(self.rows)))
        stack.enter_context(patch.object(d, "site_id", return_value="instance"))
        self.https = stack.enter_context(patch.object(d, "check_https"))
        stack.enter_context(patch.object(jobs.time, "sleep"))
        self.registration = stack.enter_context(patch.object(d, "registration", side_effect=self.record))
        self.api = stack.enter_context(patch.object(d, "api", side_effect=self.syno))
        self.cli = stack.enter_context(patch.object(d, "call", side_effect=self.docker))

    def record(self, name):
        row = next(r for r in self.rows.values() if r["Name"] == "/" + name)
        return row["Id"], row["State"]["Status"] == "running"

    def stop(self, role):
        self.assertIn(role, d.JOBS)
        self.stops.append(role)
        self.rows[role]["State"].update(Status="exited", FinishedAt="2020-01-01T00:00:06Z")

    def syno(self, kind, action, **kwargs):
        self.assertEqual(kind, "Container")
        self.assertIn(action, ("get", "list", "stop"))
        if action == "stop":
            self.stop(next(k for k, r in self.rows.items() if r["Name"] == "/" + kwargs["name"]))

    def docker(self, command, *a, **kw):
        self.assertEqual(command[:-1], ["docker", "stop"])
        self.stop(next(k for k, r in self.rows.items() if r["Id"] == command[-1]))

    def finish(self, host="dsm"):
        jobs.finish(["docker"], host, "demo", self.station, "instance", "192.0.2.2", "8443",
                    deepcopy(self.rows["prepare"]), None)

    def test_new_build_and_idempotent_finish(self):
        self.assertEqual(d.phase(self.rows, self.before), [])
        with self.assertRaises(d.DeployError):
            d.phase(self.rows, self.rows)
        self.finish()
        self.finish()
        self.assertEqual(self.stops, ["initialize", "prepare"])
        self.cli.assert_not_called()

    def test_ubuntu_resume_after_interruption_by_full_id(self):
        self.stop("initialize")
        self.finish("ubuntu")
        self.api.assert_not_called()
        self.assertEqual(self.stops, ["initialize", "prepare"])

    def test_malformed_foreign_or_stale_receipt_never_stops_a_job(self):
        for key, value in enumerate(("initialize", "other", "wrong", "a" * 12, 0)):
            job = self.rows["prepare"]
            log = job["State"]["Health"]["Log"][0]
            proof = json.loads(log["Output"])
            proof[key] = value
            with self.subTest(key=key), patch.dict(log, Output=json.dumps(proof)), self.assertRaises(d.DeployError):
                self.finish()
        self.assertFalse(self.stops)

    def test_real_failure_not_converted_to_success(self):
        for k, update in (("initialize", dict(Status="exited", ExitCode=23)),
                          ("prepare", dict(OOMKilled=True)), ("api", dict(Health=dict(Status="starting")))):
            with self.subTest(role=k), patch.dict(self.rows[k]["State"], update), self.assertRaises(d.DeployError):
                self.finish()
        self.assertFalse(self.stops)

    def test_nonmatching_registration_and_replacement_fail_closed(self):
        for cid in (None, "stale"):
            self.registration.side_effect = lambda name: (cid, True)
            with self.assertRaises(d.DeployError):
                self.finish()
        self.assertTrue(any(c.args[1] == "list" for c in self.api.call_args_list))
        self.registration.side_effect = self.record
        self.https.side_effect = lambda *args: self.rows["db"].update(Id="replaced")
        with self.assertRaises(d.DeployError):
            self.finish()
        self.assertFalse(self.stops)

    def test_missing_registration_requires_two_good_checks(self):
        initial = [True]
        def refresh(kind, action, **kw):
            if action == "get":
                initial.clear()
            self.syno(kind, action, **kw)
        self.api.side_effect = refresh
        self.registration.side_effect = lambda name: (None, None) if initial else self.record(name)
        self.finish()
        self.assertFalse(initial)
        self.assertEqual(self.stops, ["initialize", "prepare"])

    def test_delayed_web_and_release_digest_check(self):
        release = {"namespace": "demo", "digests": {}}
        images = {}
        for role, row in self.rows.items():
            image = d.IMAGES[role]
            digest = "sha256:" + row["Id"]
            release["digests"][image] = digest
            tag = "demo/giftledger-" + image + "@" + digest
            row["Config"]["Image"] = "docker.io/" + tag
            images["docker.io/" + tag] = [{"Id": row["Image"], "RepoDigests": [tag]}]
        self.cli.side_effect = lambda cmd, *a, **kw: json.dumps(images[cmd[-1]])
        health = self.rows["web"]["State"]["Health"]
        health["Status"] = "starting"
        def install():
            jobs.finish(["docker"], "dsm", "demo", self.station, "instance", "192.0.2.2", "8443",
                        deepcopy(self.rows["prepare"]), release)
        with patch.dict(images[self.rows["web"]["Config"]["Image"]][0], RepoDigests=[]):
            with self.assertRaises(d.DeployError):
                install()
        self.assertFalse(self.stops)
        jobs.time.sleep.side_effect = lambda n: health.update(Status="healthy")
        install()
        self.assertEqual(self.stops, ["initialize", "prepare"])

    def test_same_name_different_start_during_wait(self):
        self.rows["web"]["State"]["Health"]["Status"] = "starting"
        jobs.time.sleep.side_effect = lambda n: self.rows["prepare"]["State"].update(
            StartedAt="2020-01-01T00:01:11Z")
        with self.assertRaises(d.DeployError):
            self.finish()
        self.assertFalse(self.stops)


class CertificateChecks(unittest.TestCase):
    def test_legacy_and_new_sites_check_their_own_certificate(self):
        with tempfile.TemporaryDirectory() as folder:
            station = Path(folder).resolve()
            control = station / "data/root_config/site/control"
            control.mkdir(parents=True)
            for modern in (False, True):
                with self.subTest(modern=modern):
                    name = "demo-12345678-本站根证书.cer" if modern else "本站公开证书.crt"
                    cert = station / "data" / name
                    body = b"root" if modern else b"public"
                    cert.write_bytes(body)
                    key = "root_sha256" if modern else "certificate_sha256"
                    identity = dict(project="demo", instance_id="12345678-abcd",
                                    tls={"host": "192.0.2.1", key: d.sha(body)})
                    (control / "identity.json").write_text(json.dumps(identity))
                    with patch.object(d.ssl, "SSLContext") as tls, patch.object(d.http.client, "HTTPSConnection") as conn:
                        conn.return_value.getresponse.return_value.status = 200
                        args = (station, "demo", identity["instance_id"], "192.0.2.1", "8443")
                        d.check_https(*args)
                        tls.return_value.load_verify_locations.assert_called_once_with(
                            cadata=body if modern else body.decode())
                        cert.write_bytes(b"changed")
                        with self.assertRaises(d.DeployError):
                            d.check_https(*args)
                        self.assertEqual(conn.call_count, 1)
