"""Exercise the actual profile reader and preflight with a fake local Docker/CM pair."""
from copy import deepcopy
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX host maintenance")


@pytest.fixture
def control(tmp_path, monkeypatch):
    for path in ("deploy/single_yaml", "deploy/release/backup_ops"):
        monkeypatch.syspath_prepend(str(ROOT / path))
    import dsm_backup as backup

    package = SimpleNamespace(profiles=tmp_path.resolve(), build="test", identity=lambda: ("test",))
    discovery = Mock(return_value=package)
    monkeypatch.setattr(backup.target.Package, "discover", discovery)
    if os.geteuid() != 0:
        # Also executed as real root under Linux without replacing these checks.
        monkeypatch.setattr(backup.io, "checked_directory", lambda p: p.stat())
        actual = os.fstat
        def root_owned(fd):
            st = actual(fd)
            return SimpleNamespace(**{k: getattr(st, k) for k in (
                "st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns", "st_mode", "st_nlink")}, st_uid=0)
        monkeypatch.setattr(backup.target.os, "fstat", root_owned)
    station = Mock()
    station.docker.call.return_value = json.dumps("test-engine")
    profile = dict(project="demo", instance_id="site", containers={})
    services, files, docs = {}, {}, {}
    for role, c in (("api", "a"), ("web", "b"), ("db", "d")):
        name = "demo-" + role + "-1"
        entry = dict(name=name, id=c*64, mounts=[], image="sha256:" + c*64)
        profile["containers"][role] = entry
        services[name] = dict(entry, name="/" + name, running=True, status="running", health="healthy",
                              oom=False, project="demo", service=role)
        files[role] = package.profiles / (name + ".config")
        docs[role] = {"id": c*64, "name": name, "enabled": True,
                      "labels": {"com.docker.compose.project": "demo", "com.docker.compose.service": role}}
    station.docker.inspect.side_effect = lambda name: dict(services[name])
    station.services.side_effect = lambda p, d: backup.ops.bound_services(p, d, mount_validator=lambda *args: None)
    def publish(role, **changes):
        files[role].write_text(json.dumps(dict(docs[role], **changes)))
        files[role].chmod(0o600)
    def get(argv, **kw):
        assert argv[:5] == [str(backup.target.API), "--exec", "api=SYNO.Docker.Container", "version=1", "method=get"]
        assert len(argv) == 6 and argv[5] in ('name="demo-web-1"', 'name="demo-api-1"')
        assert kw["timeout"] == 15 and kw["stderr"] == subprocess.DEVNULL
        role = argv[5].split("-")[1]
        assert not files[role].exists()
        publish(role)
        return subprocess.CompletedProcess(argv, 0, '{"success":true}')
    native = Mock(side_effect=get)
    monkeypatch.setattr(backup, "subprocess", SimpleNamespace(
        run=native, DEVNULL=subprocess.DEVNULL, PIPE=subprocess.PIPE, SubprocessError=subprocess.SubprocessError))
    monkeypatch.setattr(backup, "time", SimpleNamespace(sleep=lambda _: None))
    return SimpleNamespace(backup=backup, station=station, profile=profile, files=files, docs=docs,
                           package=package, services=services, put=publish, get=get, native=native, discovery=discovery,
                           check=lambda pkg=package: backup.check_service_control(station, profile, pkg))


@pytest.mark.parametrize("missing", [[], ["web"], ["api"], ["web", "api"]])
def test_only_missing_bound_profiles_are_synced_once(control, missing):
    c = control
    before = deepcopy(c.services)
    for role in ("web", "api"):
        if role not in missing:
            c.put(role)
    c.check()
    c.check()
    assert [call.args[0][-1] for call in c.native.call_args_list] == ['name="demo-' + k + '-1"' for k in missing]
    assert not c.files["db"].exists() and c.services == before
    assert all(call.args[0] == "info" for call in c.station.docker.call.call_args_list)


@pytest.mark.parametrize("condition", ["stale", "disabled", "invalid", "foreign", "link", "unsafe", "malformed"])
def test_conflict_in_second_profile_prevents_even_first_lookup(control, condition):
    c = control
    c.put("api")
    if condition == "stale":
        c.put("api", id="f"*64)
    elif condition == "disabled":
        c.put("api", enabled=False)
    elif condition == "invalid":
        c.put("api", name="other-api-1")
    elif condition == "foreign":
        c.put("api", labels=c.docs["web"]["labels"])
    elif condition == "link":
        c.files["api"].unlink()
        c.files["api"].symlink_to(c.files["db"])
    elif condition == "unsafe":
        c.files["api"].chmod(0o666)
    else:
        c.files["api"].write_text("not json")
    with pytest.raises(c.backup.ControlPreflightError) as caught:
        c.check()
    assert caught.value.control_preflight_only
    if condition == "stale":
        assert caught.value.code == "container_manager_identity_outdated"
    c.native.assert_not_called()


@pytest.mark.parametrize("fault", ["timeout", "refused", "absent", "wrong", "replaced", "other_changed"])
def test_no_blind_trust_or_retry_of_get(control, fault):
    c = control
    c.put("web")
    def respond(argv, **kw):
        if fault == "timeout":
            raise subprocess.TimeoutExpired(argv, 15)
        if fault == "refused":
            return subprocess.CompletedProcess(argv, 0, '{"success":false,"error":{"reason":"private"}}')
        if fault == "absent":
            return subprocess.CompletedProcess(argv, 0, '{"success":true}')
        answer = c.get(argv, **kw)
        if fault == "wrong":
            c.put("api", id="e"*64)
        elif fault == "replaced":
            c.services["demo-api-1"]["id"] = "d"*64
        else:
            c.put("web", enabled=False)
        return answer
    c.native.side_effect = respond
    with pytest.raises(c.backup.ControlPreflightError) as caught:
        c.check()
    assert "private" not in str(caught.value)
    assert c.native.call_count == 1
    assert not any(row.args[0] in ("start", "stop") for row in c.station.docker.call.call_args_list)


def test_ubuntu_uses_docker_only_and_rechecks_the_live_target(control):
    c = control
    c.check(None)
    c.services["demo-api-1"]["id"] = "e"*64
    with pytest.raises(c.backup.ControlPreflightError, match="service_identity_changed"):
        c.check(None)
    c.discovery.assert_not_called()
    c.native.assert_not_called()
    c.station.docker.call.assert_not_called()


@pytest.mark.parametrize("web", [False, True])
def test_new_backup_checks_profiles_before_journal_or_stop(control, web):
    c = control
    c.station.profile.return_value = c.profile
    c.station.settings = {}
    state = c.package.profiles / "backup-state"
    c.station.directories.return_value = (state, state.parent / "backups")
    c.put("api", id="f"*64)
    args = (c.station, "demo", c.package, c.station.docker, "site", "c"*32 if web else None, False, None)
    with patch.object(c.backup.site.single_yaml_site, "project_host"), patch.object(c.backup, "run_with_events") as run:
        with pytest.raises(c.backup.ControlPreflightError, match="container_manager_identity_outdated"):
            c.backup.run_bound(*args)
        run.assert_not_called()
        c.native.assert_not_called()
        assert not list((state / "runs").iterdir())
        assert not (state / "dsm-events/active.json").exists()
        c.put("api")
        c.backup.run_bound(*args)
        run.assert_called_once()
        assert c.native.call_count == 1
        assert c.native.call_args.args[0][-1] == 'name="demo-web-1"'


def test_missing_registration_on_stopped_container_never_triggers_native_sync(control):
    c = control
    c.services["demo-api-1"].update(status="exited", running=False)
    with pytest.raises(c.backup.ControlPreflightError, match="dsm_api_registration_missing"):
        c.check()
    c.native.assert_not_called()


def test_platform_is_bound_and_never_inferred_from_an_alternative_docker(control):
    c = control
    with patch.object(c.backup.os, "access", return_value=False):
        for cfg in ({}, {"platform": "dsm"}):
            with pytest.raises(c.backup.ops.BackupOpsError, match="container_manager_not_ready"):
                c.backup.bound_engine(cfg)
    with patch.object(c.backup.sys, "platform", "linux"), patch.object(os.path, "lexists", return_value=True):
        with pytest.raises(c.backup.ops.BackupOpsError, match="ubuntu_host_required"):
            c.backup.bound_engine({"platform": "ubuntu"})
    metadata = SimpleNamespace(st_mode=stat.S_IFREG | 0o755, st_uid=0)
    folder = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=0)
    with patch.object(c.backup.sys, "platform", "linux"), patch.object(os.path, "lexists", return_value=False), \
            patch.object(Path, "lstat", side_effect=[metadata, folder, folder, folder]), patch.object(os, "access", return_value=True):
        assert c.backup.bound_engine({"platform": "ubuntu"}) == (Path("/usr/bin/docker"), None)
    c.discovery.assert_not_called()
    c.native.assert_not_called()
