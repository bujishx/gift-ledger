"""Offline checks for the single-YAML DSM path. No live daemon or root required."""
import ast
import json
import shlex
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import call, patch

BASE = Path(__file__).resolve().parents[2] / "deploy"
sys.path[:0] = [str(BASE / "single_yaml"), str(BASE / "publication")]
import dsm_deploy as d
import images


class Tests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.station = Path(temp.name).resolve()
        self.path = self.station / "docker-compose.yml"
        self.refs = {r: "docker.io/test/giftledger-" + r + "@sha256:" + "1" * 64 for r in images.ROLES}
        self.yaml = images.render(self.refs)
        self.bundle, self.command = images.dsm_release(self.yaml, self.refs)
        self.template = d.sha(d.SETTINGS.sub(lambda m: m[1] + '"', self.yaml).encode())

    def test_loader_pinned_outside_compose_and_compatible_with_dsm(self):
        args = shlex.split(self.command)
        self.assertEqual(args[:3], ["/usr/bin/python3", "-IB", "-c"])
        self.assertEqual(args[-1], "/volume1/docker/gift-ledger-family")
        ast.parse(args[3], feature_version=(3, 8))
        ast.parse((BASE / "single_yaml/dsm_deploy.py").read_text(), feature_version=(3, 8))
        args[0], args[-1] = sys.executable, str(self.station)
        self.path.write_bytes(self.bundle)
        # Execute just the authenticated loader with a stub in place of the final exec.
        with patch.object(sys, "argv", ["-c", str(self.station)]):
            scope = {"exec": lambda code: self.assertEqual(code.co_filename, "dsm_deploy.py")}
            exec(args[3], scope)  # noqa: S102 - execute the reviewed loader with a stub for its payload
        self.path.write_bytes(self.bundle + b"# changed\n")
        result = subprocess.run(args, capture_output=True, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"installer mismatch", result.stderr)
        with self.assertRaises(ValueError):
            images.dsm_release(self.bundle.decode(), self.refs)

    def test_only_four_quoted_values_can_change(self):
        chosen = ("trial-1", "192.168.20.3", "18443", "https://test.example:51888")
        values = iter(chosen)
        raw = d.SETTINGS.sub(lambda m: m[1] + next(values) + '"', self.yaml).encode()
        self.assertEqual(d.setting_values(raw, self.template), chosen)
        for old, replacement in [(b"trial-1", b"../bad"), (b"18443", b"70000"),
                                 (b"18443", b"$PORT"), (b"192.168.20.3", b"127.0.0.1"),
                                 (b"trial-1", b'evil" #'), (b"test.example", b"a@b"),
                                 (b"linux/amd64", b"linux/arm64"), (b"sha256:", b"sha256:0")]:
            with self.subTest(old=old), self.assertRaises((d.DeployError, ValueError)):
                d.setting_values(raw.replace(old, replacement), self.template)

    def test_override_and_foreign_env_blocked(self):
        self.path.write_bytes(self.bundle)
        other = self.station / "compose.override.yaml"
        other.touch()
        with self.assertRaises(d.DeployError):
            d.check_files(self.station, self.bundle)
        other.unlink()
        env = self.station / ".env"
        env.write_text("GIFTLEDGER_SITE_DIR=/another/site")
        with self.assertRaises(d.DeployError):
            d.check_files(self.station, self.bundle)
        env.write_text("GIFTLEDGER_REVERSE_PROXY_IP=10.0.0.1\n")
        d.check_files(self.station, self.bundle)

    def test_binding_never_accepts_old_id_or_enabled_before_start(self):
        row = {"Id": "new", "Name": "/trial-prepare-1"}
        with patch.object(d, "registration", side_effect=[("old", False), ("new", True), ("new", False)]), \
                patch.object(d, "api") as api, patch.object(d.time, "sleep"):
            d.bind({"prepare": row}, False)
            self.assertEqual(api.call_args_list, [call("Container", "get", name="trial-prepare-1"),
                                                  *[call("Container", "list", type="all", limit=-1, offset=0)] * 2])
        with patch.object(d, "registration", return_value=("old", False)), \
                patch.object(d, "api") as api, patch.object(d.time, "sleep"):
            with self.assertRaisesRegex(d.DeployError, "prepare"):
                d.bind({"prepare": row}, False)
            self.assertEqual(api.call_count, 3)

    def test_this_build_all_services_and_order(self):
        def stamp(n):
            return f"2026-12-16T10:00:{n:02d}.123456789Z"
        rows = {k: {"Id": k, "RestartCount": 0, "State": {
            "Status": "exited" if k in d.JOBS else "running", "Health": {"Status": "healthy"},
            "OOMKilled": False, "StartedAt": stamp(n * 3), "FinishedAt": stamp(n * 3 + 1), "ExitCode": 0}}
            for n, k in enumerate(d.ROLES)}
        old = {k: {"Id": k, "State": {"StartedAt": "0001-01-01T00:00:00Z"}} for k in rows}
        self.assertEqual(d.phase(rows, old), [])
        for key, attr, value in [("prepare", "ExitCode", 2), ("prepare", "Status", "created"),
                                 ("initialize", "OOMKilled", True), ("db", "StartedAt", stamp(8)),
                                 ("api", "Status", "exited"), ("web", "Status", "restarting")]:
            bad = deepcopy(rows)
            bad[key]["State"][attr] = value
            with self.subTest(key=key, attr=attr), self.assertRaises(d.DeployError):
                d.phase(bad, old)
        for field, value in [("Id", "replaced"), ("RestartCount", 1)]:
            bad = deepcopy(rows)
            bad["initialize"][field] = value
            with self.assertRaises(d.DeployError):
                d.phase(bad, old)
        with self.assertRaisesRegex(d.DeployError, "本轮"):
            d.phase(rows, rows)
        rows["web"]["State"]["Health"]["Status"] = "starting"
        self.assertEqual(d.phase(rows, old), ["web"])

    def test_receipt_must_match_instance_files_and_finished_run(self):
        bid, sid = "a" * 32, "b" * 32
        state = self.station / ".giftledger-backup-state"
        run = state / "runs" / sid / "run.json"
        run.parent.mkdir(parents=True)
        bundle = self.station / "backups/artifacts" / bid
        bundle.mkdir(parents=True)
        binding = {"project": "trial", "instance_id": "one", "server_uuid": "database"}
        row = dict(binding, bundle_id=bid, session_id=sid, success=True, services_restored=True,
                   local_verified=True, private_cleanup_pending=False)
        (state / "last-result.json").write_text(json.dumps(row))
        run.write_text(json.dumps(dict(row, stage="finished")))
        files = {"backup.json": b"record", "verify.json": b"verify", "backup-" + bid + ".glgui.age": b"payload"}
        manifest = dict(binding, backup_operation_id=bid, files={k: d.sha(v) for k, v in files.items()})
        files["BUNDLE.json"] = json.dumps(manifest).encode()
        files["SHA256SUMS"] = "".join(d.sha(v) + "  " + k + "\n" for k, v in sorted(files.items())).encode()
        for name, data in files.items():
            (bundle / name).write_bytes(data)
        def check():
            return d.receipt(self.station, "trial", "one")
        self.assertEqual(check(), bid)
        with self.assertRaises(d.DeployError):
            d.receipt(self.station, "trial", "two")
        run.write_text(json.dumps(dict(row, stage="running")))
        with self.assertRaises(d.DeployError):
            check()
        run.write_text(json.dumps(dict(row, stage="finished")))
        (bundle / "verify.json").write_bytes(b"modified")
        with self.assertRaisesRegex(d.DeployError, "摘要"):
            check()

    def test_build_reports_this_failure_and_never_retries(self):
        for fresh in (True, False):
            state = {"StartedAt": "new", "Status": "exited", "ExitCode": 23, "OOMKilled": False}
            before = {k: {"Id": k, "State": {"StartedAt": "old" if fresh else "new"}} for k in d.JOBS}
            rows = {k: {"Id": k, "State": state} for k in d.JOBS}
            with patch.object(d, "api", side_effect=d.DeployError("DSM failure")) as api, \
                    patch.object(d, "inventory", return_value=rows), \
                    self.assertRaisesRegex(d.DeployError, "prepare.*23" if fresh else "DSM failure"):
                d.build("trial", self.station, "pid", {}, before)
            api.assert_called_once_with("Project", "build", id="pid")

    def test_queued_request_blocks_upgrade_before_any_host_command(self):
        queue = self.station / ".giftledger-maintenance/requests"
        queue.mkdir(parents=True)
        (queue / "backup.request").touch()
        with patch.object(d, "call") as run, self.assertRaisesRegex(d.DeployError, "排队"):
            d.idle(self.station, "trial", "origin", "instance", self.station)
        run.assert_not_called()

    def test_same_share_under_another_project_or_duplicate_registration_blocked(self):
        registry = self.station / "etc/projects"
        registry.mkdir(parents=True)
        record = {"name": "trial", "share_path": "/docker/test", "id": "0" * 8 + "-1111-2222-3333-" + "4" * 12,
                  "is_package": False, "enable_service_portal": False}
        with patch.object(d, "CM", self.station):
            self.assertIsNone(d.project_record("trial", "/docker/test"))
            (registry / "one.config.json").write_text(json.dumps(record))
            self.assertEqual(d.project_record("trial", "/docker/test"), record["id"])
            for project, path in (("trial", "/docker/another"), ("another", "/docker/test")):
                with self.assertRaises(d.DeployError):
                    d.project_record(project, path)
            (registry / "two.config.json").write_text(json.dumps(record))
            with self.assertRaises(d.DeployError):
                d.project_record("trial", "/docker/test")

    def test_fresh_install_blocks_before_build_if_registration_fails(self):
        self.path.write_bytes(self.bundle)
        settings = d.setting_values(self.bundle, self.template)
        conf = {"name": settings[0], "services": {k: {"image": self.refs[v]} for k, v in d.IMAGES.items()}}
        trace = []
        def docker(*args, **kw):
            if args[0] != "compose":
                return ""
            if "--help" in args:
                return "--no-build --pull"
            if "config" in args:
                return json.dumps(conf)
            self.assertEqual(args[-4:], ("create", "--no-build", "--pull", "never"))
            trace.append("precreate")
        def api(kind, method, **kw):
            trace.append(kind + "." + method)
            if method == "get_share_info":
                return {"is_docker_compose_yml_exist": True, "content": self.bundle.decode()}
            return {"id": "test"}
        with patch.object(d, "docker", docker), patch.object(d, "api", api), \
                patch.object(d, "project_record", side_effect=[None, None, "test"]), \
                patch.object(d, "inventory", return_value={"prepare": {"State": {"Status": "created"}}}), \
                patch.object(d, "image_ids"), patch.object(d.os.path, "lexists", return_value=False), \
                patch.object(d.socket, "socket"), patch.object(d, "bind", side_effect=d.DeployError("stale")), \
                self.assertRaisesRegex(d.DeployError, "stale"):
            d.deploy(self.station, self.bundle, settings, self.refs)
        self.assertEqual(trace, ["Project.get_share_info", "Project.create", "precreate"])

    def test_upgrade_rechecks_before_stop_and_verifies_retained_and_recreated_containers(self):
        self.path.write_bytes(self.bundle)
        settings = d.setting_values(self.bundle, self.template)
        project, ip, port, _ = settings
        services = {k: {"image": self.refs[v]} for k, v in d.IMAGES.items()}
        old = {}
        for k in d.ROLES:
            state = {"Status": "exited" if k in d.JOBS else "running", "ExitCode": 0, "OOMKilled": False,
                     "Health": {"Status": "healthy"}}
            old[k] = {"Id": k, "State": state}
        old["web"]["Config"] = {"Env": ["GIFTLEDGER_SITE_IP=" + ip, "GIFTLEDGER_HTTPS_PORT=" + port]}
        stopped = deepcopy(old)
        for rec in stopped.values():
            rec["State"]["Status"] = "exited"
        changed = deepcopy(stopped)
        for role in ("prepare", "initialize"):
            changed[role].update(Id="new-" + role, State={"Status": "created"})
        trace = []
        def api(kind, method, **kw):
            self.assertEqual(kind, "Project")
            if method == "get_share_info":
                return {"is_docker_compose_yml_exist": True, "content": self.bundle.decode()}
            self.assertEqual(kw["id"], "pid")
            trace.append(method)
        def docker(*args, **kw):
            self.assertEqual(args[0], "compose")
            if "--help" in args:
                return "--no-build --pull"
            if "config" in args:
                return json.dumps({"name": project, "services": services})
            trace.append("precreate")
        def bind(rows, enabled):
            self.assertEqual(d.identities(rows), d.identities(changed))
            trace.append("checked" if enabled else "bound")
        def build(*args):
            trace.append("build")
            return changed
        def check(repeated_backup):
            with patch.object(d, "project_record", return_value="pid"), \
                    patch.object(d, "site_id", return_value="same-instance"), \
                    patch.object(d, "protected_root"), patch.object(d, "idle"), \
                    patch.object(d, "receipt", side_effect=["backup", repeated_backup]), \
                    patch.object(d, "inventory", side_effect=[old, old, stopped, changed, changed]), \
                    patch.object(d, "check_https"), patch.object(d, "confirm_upgrade"), \
                    patch.object(d, "image_ids"), patch.object(d, "docker", docker), \
                    patch.object(d, "api", api), patch.object(d, "bind", bind), \
                    patch.object(d, "registered", return_value=True), patch.object(d, "build", build), \
                    patch.object(d, "install") as install:
                d.deploy(self.station, self.bundle, settings, self.refs)
                install.assert_called_once_with(self.station, project, "https://" + ip + ":" + port,
                                                "same-instance", "new-prepare")
        with self.assertRaisesRegex(d.DeployError, "已变化"):
            check("replaced")
        self.assertEqual(trace, [])
        check("backup")
        self.assertEqual(trace, ["stop", "update", "precreate", "bound", "build", "checked"])
