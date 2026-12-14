"""Exercise actual private files and IPC. Docker and NAS identities are synthetic."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
import sys
import tempfile
import time
from datetime import datetime, timezone
from unittest.mock import Mock
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "deploy/single_yaml"))
if os.name != "posix":
    pytest.skip("POSIX host only", allow_module_level=True)

import build_dsm_backup
import build_maintenance_install as builder
import dsm_maintenance as dsm
import maintenance_install as api
import maintenance_host as host
import owner_login_code as owner


def write(path, value, mode=0o640):
    host.atomic_file(path, host.encoded(value), mode)


@pytest.fixture
def fixture(monkeypatch, request):
    ubuntu = getattr(request, "param", "dsm") == "ubuntu"
    privileged = sys.platform == "linux" and os.geteuid() == 0 and Path("/root").is_dir()
    cross_volume = (privileged and os.getenv("GL_TEST_TMPFS") == "1" and Path("/.dockerenv").is_file()
                    and any(line.startswith("tmpfs /volume1 tmpfs ") for line in Path("/proc/mounts").read_text().splitlines()))
    if os.getenv("GL_TEST_TMPFS") == "1":
        assert cross_volume
    with tempfile.TemporaryDirectory(dir="/root" if privileged else None) as tmp, ExitStack() as pins:
        folder = Path(tmp).resolve()
        if not privileged:
            # Emulate container UIDs only on a non-root workstation; CI root containers use real modes.
            ids = {}
            fstat, lstat = os.fstat, Path.lstat
            def impersonate(meta):
                return os.stat_result(meta[:4] + ids.get((meta.st_dev, meta.st_ino), (0, 0)) + meta[6:])
            def chown(fd, uid, gid):
                meta = fstat(fd)
                key = meta.st_dev, meta.st_ino
                if (uid, gid) == (0, 0):
                    ids.pop(key, None)
                    return
                if key not in ids:
                    # Do not let Linux reuse a retired request's inode for a new
                    # link while the fake ownership table still references it.
                    pins.callback(os.close, os.dup(fd))
                ids[key] = uid, gid
            def trusted(path):
                for parent in (path, *path.parents):
                    if parent == folder:
                        return
                    host.require(parent.is_dir() and not parent.is_symlink()
                                 and not parent.stat().st_mode & 0o022, "private_parent_not_trusted")
                raise AssertionError(path)
            monkeypatch.setattr(host, "trusted_chain", trusted)
            monkeypatch.setattr(os, "fstat", lambda fd: impersonate(fstat(fd)))
            monkeypatch.setattr(Path, "lstat", lambda p: impersonate(lstat(p)))
            monkeypatch.setattr(os, "fchown", chown)
            if not hasattr(os, "listxattr"):
                monkeypatch.setattr(os, "listxattr", lambda *a, **kw: [], raising=False)
        base = folder / "system"
        base.mkdir(mode=0o700)
        monkeypatch.setattr(api, "BASE", base)
        volume = Path("/volume1") if cross_volume else folder / "volume"
        station = volume / ("share-" + folder.name) / "site"
        station.mkdir(parents=True)
        for child in (host.IPC + "/requests", owner.OWNER, ".giftledger-backup-state"):
            (station / child).mkdir(mode=0o700, parents=True)
        (station / host.IPC).chmod(0o700)
        args = argparse.Namespace(action="install", project="gl-" + uuid4().hex[:12], instance=str(uuid4()),
                                  origin="https://192.0.2.4:8443", station=str(station))
        control = station / "data/root_config/site/control"
        control.mkdir(parents=True)
        site = owner.binding(args.project, args.instance, args.origin)[0]
        write(control/"identity.json", site)
        address = station / "data/网站地址.txt"
        address.write_text(args.origin+"/")
        address.chmod(0o644)
        inner = folder / "engine.pyz"
        if cross_volume:
            build_dsm_backup.build(inner)
        else:
            inner.write_bytes(b"fake backup program")
        package = folder / "release.pyz"
        builder.build(inner, package)
        package.chmod(0o400)
        root = volume / dsm.PRIVATE / args.project
        if ubuntu:
            monkeypatch.setattr(dsm, "UBUNTU_HOME", volume / ("ubuntu-" + folder.name))
            monkeypatch.setattr(api.ubuntu, "BOOT", folder / "etc")
            monkeypatch.setattr(api, "UNIT_DIR", folder / "units")
            api.UNIT_DIR.mkdir(mode=0o700)
            root = dsm.UBUNTU_HOME / args.project
            monkeypatch.setattr(host, "ubuntu_docker", lambda: Path("/usr/bin/docker"))
            def command(argv, *, text=False):
                assert argv[0] == api.SYSTEMCTL
                return str(api.UNIT_DIR / argv[-1]) if "--property=FragmentPath" in argv else ""
            monkeypatch.setattr(api, "command", command)
            def plain(path, rec):
                return {api.service(args.project): ("[Service]\nExecStart=/usr/bin/python3 -I " +
                        str(path / api.WORKER) + " serve --key-image " + rec["image"] + "\n").encode(),
                        "giftledger-certificate-" + args.project + ".timer": b"[Timer]\nOnCalendar=daily\n",
                        "giftledger-certificate-" + args.project + ".service": str(path / "ubuntu_certificate_timer.py").encode()}
            monkeypatch.setattr(api, "unit_files", plain)
        alias = base / args.project
        def canonical(api, path):
            assert path == alias and alias.resolve() == root
            return root
        if not cross_volume and not ubuntu:
            monkeypatch.setattr(dsm, "volume_path", lambda path: Path("/"))
            monkeypatch.setattr(dsm, "durable_root", lambda station, project: root)
            monkeypatch.setattr(dsm, "canonical_root", canonical)
        original = api.read_package
        def read(path):
            if not privileged:
                # The tmpdir on macOS has user-writable parents. Re-use only the fixture ZIP.
                import zipfile
                with zipfile.ZipFile(path) as z:
                    return path.read_bytes(), {key: z.read(key) for key in api.MEMBERS}
            return original(path)
        monkeypatch.setattr(api, "read_package", read)
        image = "sha256:" + "a"*64
        record = dict(project=args.project, instance=args.instance, station=str(station),
                      origin=args.origin, platform="ubuntu" if ubuntu else "dsm", station_inode=host.identity(station.stat()),
                      image=image, installer_sha256=hashlib.sha256(package.read_bytes()).hexdigest())
        monkeypatch.setattr(api, "discover", lambda *a: record.copy())
        archive = Mock()
        archive.target.Package.discover.return_value.target = api.DSM.parents[2]
        archive.HostSite.return_value.coordinator = {"image": image}
        archive.HostSite.return_value.runtime_profile.return_value = {"maintenance_image": image}
        monkeypatch.setattr(host, "archive_module", lambda cfg: archive)
        monkeypatch.setattr(host, "refresh_release_tags", Mock())
        monkeypatch.setattr(owner, "service", lambda *a: {"Image": image})
        monkeypatch.setattr(owner, "verify_prepare", Mock())
        monkeypatch.setattr(api, "dsm_ready", Mock())
        actual_start, actual_pids = api.start, api.worker_pids
        monkeypatch.setattr(api, "worker_pids", lambda *a: [])
        if not privileged:
            monkeypatch.setattr(dsm, "no_worker", Mock())
        monkeypatch.setattr(os, "isatty", lambda fd: True)
        starts = Mock()
        monkeypatch.setattr(api, "start", starts)
        monkeypatch.setattr(os, "geteuid", lambda: 0)
        monkeypatch.setattr(sys, "argv", [str(package)])
        monkeypatch.setattr(api, "sys", argparse.Namespace(argv=[str(package)], modules=sys.modules,
                                                            flags=argparse.Namespace(isolated=True)))
        current = os.umask(0o077)
        try:
            api.run(args)
            starts.reset_mock()
            state = root / "state"
            status = station / host.IPC / "status"
            requests = station / host.IPC / "requests"
            for name, local in (("restore.json", "web-restore.json"), ("enrollment.json", "enrollment.json")):
                receipt = dict(project=args.project, instance_id=args.instance, operation_id=None, state="idle")
                write(status/name, receipt)
                write(state/local, {"public": receipt}, 0o600)
            def sample(age=0):
                write(status / "overview.json", dict(format="giftledger-owner-overview-v1",
                      project=args.project, instance=args.instance,
                      sampled_at=datetime.fromtimestamp(time.time() - age, timezone.utc).isoformat()))
            def queue():
                op = uuid4().hex
                with (requests / "backup.request").open("wb") as out:
                    os.fchmod(out.fileno(), 0o600)
                    os.fchown(out.fileno(), host.API_UID, 0)
                    out.write((op+"\n").encode())
                return op
            sample(600)
            yield argparse.Namespace(args=args, base=base, root=root, state=state, alias=alias, privileged=privileged,
                                     actual_start=actual_start, actual_pids=actual_pids,
                                     package=package, record=record, station=station, starts=starts,
                                     requests=requests, status=status, folder=folder, queue=queue, sample=sample)
        finally:
            os.umask(current)


def test_boot_rebuilds_only_verified_programs(fixture):
    f = fixture
    previous = (f.state / "binding.json").read_bytes()
    f.alias.unlink()
    f.base.rmdir()
    for path in (api.ARCHIVE, *api.MEMBERS):
        (f.root / path).unlink()
    f.args.action = "boot"
    api.run(f.args)
    assert f.alias.resolve() == f.root
    assert (f.root / api.ARCHIVE).read_bytes() == f.package.read_bytes()
    assert (f.state / "binding.json").read_bytes() == previous
    assert f.starts.call_count == 1
    dsm.before_start(api, f.root, api.read_record(f.root))
    f.queue()
    with pytest.raises(host.HostError, match="queue_requires_review"):
        dsm.before_start(api, f.root, api.read_record(f.root))
    assert (f.requests / host.REQUEST).exists()


def test_mismatch_fails_before_copy_or_launch(fixture):
    f = fixture
    (f.root / api.ARCHIVE).unlink()
    f.args.action = "boot"
    f.args.instance = str(uuid4())
    with pytest.raises(host.HostError, match="differs"):
        api.run(f.args)
    f.args.instance = f.record["instance"]
    host.atomic_file(f.root / api.WORKER, b"changed", 0o400)
    with pytest.raises(host.HostError, match="modified_existing"):
        api.run(f.args)
    assert not (f.root / api.ARCHIVE).exists()
    f.starts.assert_not_called()


def test_independent_check_reports_offline_stale_and_running(fixture, monkeypatch):
    f = fixture
    f.args.action = "health"
    assert api.run(f.args) == 0
    with pytest.raises(host.HostError, match="listener_offline"):
        api.run(f.args)
    assert json.loads((f.status / "worker.json").read_bytes())["state"] == "offline"
    monkeypatch.setattr(api, "accepting", lambda *a: True)
    f.sample()
    assert api.run(f.args) == 0
    f.sample(600)
    assert api.run(f.args) == 0
    with pytest.raises(host.HostError, match="sample_stale"):
        api.run(f.args)
    f.sample()
    monkeypatch.setattr(dsm, "canonical_root", lambda *a: f.root)
    assert api.run(f.args) == 0
    f.sample(900)
    write(f.state / "result.json", dict(state="running"), 0o600)
    assert api.run(f.args) == 0
    write(f.state / "result.json", dict(state="idle"), 0o600)
    write(f.state / "web-restore.json", dict(public=dict(state="applying")), 0o600)
    assert api.run(f.args) == 0
    (f.root / api.WORKER).unlink()
    with pytest.raises(host.HostError, match="program_missing"):
        api.run(f.args)
    f.starts.assert_not_called()


@pytest.mark.parametrize("fixture", ["dsm", "ubuntu"], indirect=True)
def test_binding_loss_requires_explicit_scoped_retirement(fixture, monkeypatch):
    f = fixture
    original = (f.station / host.IPC / "owner.sha256").read_bytes()
    (f.station / "data/ledger").write_bytes(b"unchanged")
    f.alias.unlink()
    f.root.rename(f.root.with_suffix(".lost"))
    op = f.queue()
    lock = f.station / ".giftledger-backup-state/coordinator.lock"
    lock.touch()
    lock.chmod(0o644)
    for action in (("boot", "install") if f.record["platform"] == "dsm" else ("install",)):
        f.args.action = action
        with pytest.raises(host.HostError, match="binding_missing"):
            api.run(f.args)
    f.args.action = "rebind"
    monkeypatch.setattr("builtins.input", lambda prompt: "no")
    with pytest.raises(host.HostError, match="operator_cancelled"):
        api.run(f.args)
    assert not f.state.exists()
    f.starts.assert_not_called()
    (f.requests / "restore.request").touch()
    with pytest.raises(host.HostError, match="queue_requires_review"):
        api.run(f.args)
    (f.requests / "restore.request").unlink()
    monkeypatch.setattr("builtins.input", lambda prompt: "重新绑定 " + f.args.instance + " " + op)
    api.run(f.args)
    assert f.starts.call_count == 1
    assert not (f.requests / "backup.request").exists()
    assert (f.state / "jobs" / ("cancelled-" + op + ".json")).exists()
    assert original == (f.station / host.IPC / "owner.sha256").read_bytes()
    assert (f.station / "data/ledger").read_bytes() == b"unchanged"
    dsm.verified_config(f.root, api.read_record(f.root))
    assert host.read_config(f.state).get("platform", "dsm") == f.record["platform"]
    assert host.read_config(f.state)["owner_digest"] == original.decode().strip()


@pytest.mark.parametrize("fixture", ["ubuntu"], indirect=True)
def test_ubuntu_verified_service_entry_rebuild_and_queue(fixture, monkeypatch):
    f = fixture
    import shlex
    unit = api.UNIT_DIR / api.service(f.args.project)
    rescue = api.ubuntu.rescue(f.record)
    assert len(list(api.UNIT_DIR.iterdir())) == 8
    assert rescue.read_bytes() == f.package.read_bytes()
    assert host.read_config(f.state)["platform"] == "ubuntu"
    assert f.alias.resolve() == f.root
    argv = shlex.split(unit.read_text().split("ExecStart=")[1])
    assert argv[4:] == [f.record["installer_sha256"], str(rescue), "ubuntu-boot",
                       "--project", f.args.project, "--instance", f.args.instance]
    compile(argv[3], "launcher", "exec")
    if sys.platform == "linux" and Path("/.dockerenv").is_file():
        result = subprocess.run([sys.executable, *argv[1:6], "--help"], capture_output=True)
        # The new interpreter sees the real owner. A non-root fixture in /tmp
        # must be rejected even when the digest is correct.
        assert result.returncode == (0 if f.privileged else 78), result.stderr
        bad = subprocess.run([sys.executable, *argv[1:4], "a"*64, str(rescue), "--help"], capture_output=True)
        assert bad.returncode == 78
    launch = Mock()
    monkeypatch.setattr(os, "execv", launch)
    monkeypatch.setattr(api.sys, "argv", [str(rescue)])
    f.args.action = "ubuntu-boot"
    before = (f.state / "binding.json").read_bytes()
    f.alias.unlink()
    f.base.rmdir()
    for path in (api.ARCHIVE, *api.MEMBERS):
        (f.root / path).unlink()
    api.run(f.args)
    launch.assert_called_once_with(api.PYTHON, api.worker_args(f.root, f.record))
    assert (f.state / "binding.json").read_bytes() == before
    assert (f.root / api.ARCHIVE).read_bytes() == rescue.read_bytes()
    assert f.alias.resolve() == f.root
    operation = f.queue()
    (f.root / api.ARCHIVE).unlink()
    f.alias.unlink()
    with pytest.raises(host.HostError, match="queue_requires_review"):
        api.run(f.args)
    assert (f.alias / api.ARCHIVE).read_bytes() == rescue.read_bytes()
    assert (f.requests / host.REQUEST).read_text().strip() == operation
    assert json.loads((f.status / "worker.json").read_bytes())["state"] == "review"
    assert launch.call_count == 1


@pytest.mark.parametrize("fixture", ["ubuntu"], indirect=True)
def test_ubuntu_watch_reports_and_never_repairs_or_restarts(fixture, monkeypatch):
    f = fixture
    name = api.ubuntu.watch_name(f.args.project)
    assert "OnUnitActiveSec=5min" in (api.UNIT_DIR / (name + ".timer")).read_text()
    assert "OnFailure=giftledger-alert-maintenance-" in (api.UNIT_DIR / (name + ".service")).read_text()
    f.args.action = "ubuntu-health"
    monkeypatch.setattr(api.sys, "argv", [str(api.ubuntu.rescue(f.record))])
    assert api.run(f.args) == 0
    with pytest.raises(host.HostError, match="listener_offline"):
        api.run(f.args)
    monkeypatch.setattr(api, "accepting", lambda *a: True)
    f.sample()
    assert api.run(f.args) == 0
    f.sample(600)
    assert api.run(f.args) == 0
    with pytest.raises(host.HostError, match="sample_stale"):
        api.run(f.args)
    write(f.state / "web-restore.json", dict(public=dict(state="applying")), 0o600)
    assert api.run(f.args) == 0
    (f.root / api.WORKER).unlink()
    with pytest.raises(host.HostError, match="program_missing"):
        api.run(f.args)
    assert not (f.root / api.WORKER).exists()
    f.starts.assert_not_called()


@pytest.mark.parametrize("fixture", ["ubuntu"], indirect=True)
def test_ubuntu_refuses_foreign_program_binding_or_unit(fixture, monkeypatch):
    f = fixture
    unit = api.UNIT_DIR / api.service(f.args.project)
    host.atomic_file(unit, b"administrator change", 0o644)
    with pytest.raises(host.HostError, match="modified_existing_site_tool"):
        api.run(f.args)
    assert unit.read_bytes() == b"administrator change"
    monkeypatch.setattr(api.sys, "argv", [str(api.ubuntu.rescue(f.record))])
    f.args.action = "ubuntu-boot"
    (f.root / api.ARCHIVE).unlink()
    host.atomic_file(f.root / api.WORKER, b"changed", 0o400)
    with pytest.raises(host.HostError, match="modified_existing_site_tool"):
        api.run(f.args)
    assert not (f.root / api.ARCHIVE).exists()
    (f.state / "binding.json").unlink()
    with pytest.raises(host.HostError, match="binding_missing"):
        api.run(f.args)
    assert not (f.state / "binding.json").exists()
    f.starts.assert_not_called()
    f.root.rename(f.root.with_name("missing-site"))
    with pytest.raises(host.HostError, match="binding_missing"):
        api.run(f.args)
    assert not f.root.exists()


@pytest.mark.parametrize("fixture", ["dsm", "ubuntu"], indirect=True)
def test_legacy_migration_preserves_state_and_retains_previous_home(fixture):
    f = fixture
    f.alias.unlink()
    shutil.copytree(f.root, f.alias)
    f.root.rename(f.root.with_suffix(".held"))
    cfg = host.read_config(f.alias / "state")
    cfg["archive"] = str(f.alias / "dsm-backup.pyz")
    write(f.alias / "state/binding.json", cfg, 0o600)
    (f.alias / "state/test-receipt").write_bytes(b"receipt")
    if f.record["platform"] == "ubuntu":
        for name, data in {**api.unit_files(f.alias, f.record), **api.backup_alert_units(f.alias, f.args.project)}.items():
            host.atomic_file(api.UNIT_DIR / name, data, 0o644)
    api.run(f.args)
    assert f.alias.resolve() == f.root
    assert (f.root / "state/test-receipt").read_bytes() == b"receipt"
    assert (f.base / (".previous-" + f.args.instance) / "state/test-receipt").exists()
    assert dsm.verified_config(f.root, api.read_record(f.root))["archive"] == str(f.root / "dsm-backup.pyz")
    if f.record["platform"] == "ubuntu":
        assert b"ubuntu-boot" in (api.UNIT_DIR / api.service(f.args.project)).read_bytes()
        assert not any(str(f.alias).encode() in unit.read_bytes() for unit in api.UNIT_DIR.iterdir())


def test_conflicting_homes_refused_before_legacy_update(fixture, monkeypatch):
    f = fixture
    f.alias.unlink()
    shutil.copytree(f.root, f.alias)
    patch = Mock()
    monkeypatch.setattr(api, "upgrade_installed", patch)
    f.record["image"] = "sha256:" + "b" * 64
    with pytest.raises(host.HostError, match="link_mismatch"):
        api.run(f.args)
    patch.assert_not_called()
    f.starts.assert_not_called()


@pytest.mark.parametrize("fixture", ["dsm", "ubuntu"], indirect=True)
def test_only_binding_missing_preserves_history_and_refuses_foreign_data(fixture, monkeypatch):
    f = fixture
    history = f.state / "jobs/old"
    history.write_bytes(b"unchanged")
    (f.state / "binding.json").unlink()
    with pytest.raises(host.HostError, match="binding_missing"):
        api.run(f.args)
    f.args.action = "rebind"
    registration = f.station / ".giftledger-backup-state/site.json"
    write(registration, dict(project=f.args.project, instance_id=str(uuid4())), 0o600)
    with pytest.raises(host.HostError, match="foreign_site_run"):
        api.run(f.args)
    assert not (f.state / "binding.json").exists()
    write(registration, dict(project=f.args.project, instance_id=f.args.instance), 0o600)
    monkeypatch.setattr("builtins.input", lambda prompt: "重新绑定 " + f.args.instance)
    api.run(f.args)
    assert history.read_bytes() == b"unchanged"
    dsm.verified_config(f.root, api.read_record(f.root))


@pytest.mark.parametrize("fixture", ["dsm", "ubuntu"], indirect=True)
def test_cancel_only_verified_unstarted_backup(fixture, monkeypatch):
    f = fixture
    operation = f.queue()
    record = api.read_record(f.root)
    f.args.action = "review-queue"
    monkeypatch.setattr(api.sys, "argv", [str(f.alias / api.ARCHIVE)])
    report = api.status(f.root, record)
    assert "start_command" not in report and report["pending_backup"] == operation
    assert report["queue_review_command"] == api.site_command(f.root, "review-queue")
    monkeypatch.setattr("builtins.input", lambda prompt: "撤销排队 " + f.args.instance + " " + operation)
    (f.requests / "enroll.request").touch()
    with pytest.raises(host.HostError, match="queue_requires_review"):
        api.run(f.args)
    (f.requests / "enroll.request").unlink()
    claim = f.state / "jobs" / operation
    claim.write_bytes(b"started")
    with pytest.raises(host.HostError, match="queue_requires_review"):
        api.run(f.args)
    claim.unlink()
    assert (f.requests / host.REQUEST).read_text().strip() == operation
    with dsm.locked(f.root / "install.lock"), pytest.raises(BlockingIOError):
        api.run(f.args)
    f.starts.assert_not_called()
    api.run(f.args)
    assert not list(f.requests.iterdir())
    dsm.before_start(api, f.root, record)
    assert f.starts.call_count == 1


@pytest.mark.skipif(os.getenv("GL_TEST_TMPFS") != "1", reason="requires disposable root container with tmpfs")
def test_packaged_installer_through_real_compatibility_entry(fixture):
    f = fixture
    assert f.root.stat().st_dev != f.base.stat().st_dev
    base = Path("/root/.giftledger-maintenance")
    base.mkdir(mode=0o700, exist_ok=True)
    alias = base / f.args.project
    alias.symlink_to(f.root)
    try:
        report = subprocess.check_output([sys.executable, "-IB", str(alias / api.ARCHIVE),
                                          "status", "--project", f.args.project], text=True)
        status = json.loads(report)
        assert status["instance_id"] == f.args.instance and not status["worker_listening"]
        command = [sys.executable, "-IB", str(f.package), "health", "--project", f.args.project,
                   "--station", f.args.station, "--instance", f.args.instance, "--origin", f.args.origin]
        assert subprocess.run(command).returncode == 0
        assert subprocess.run(command).returncode != 0
        # A process running as the app with the IPC group cannot read root's private binding.
        denied = subprocess.run([sys.executable, "-IB", "-c",
                                 "import os,sys; os.setgroups([]); os.setgid(0); os.setuid(10001); open(sys.argv[1])",
                                 str(f.state / "binding.json")], capture_output=True)
        assert denied.returncode != 0 and b"PermissionError" in denied.stderr
    finally:
        alias.unlink()


@pytest.mark.skipif(os.getenv("GL_TEST_TMPFS") != "1", reason="requires disposable root container with tmpfs")
def test_isolated_real_listener_starts_once_and_stops_before_old_request(fixture, monkeypatch):
    f = fixture
    monkeypatch.setattr(api, "PYTHON", sys.executable)
    monkeypatch.setattr(api, "start", f.actual_start)
    monkeypatch.setattr(api, "worker_pids", f.actual_pids)
    processes, popen = [], subprocess.Popen
    def launch(*a, **kw):
        process = popen(*a, **kw)
        processes.append(process)
        return process
    monkeypatch.setattr(subprocess, "Popen", launch)
    f.args.action = "boot"
    try:
        api.run(f.args)
        api.run(f.args)
        assert len(processes) == 1
        pid = processes[0].pid
        assert api.worker_pids(api.worker_args(f.root, f.record)) == [pid]
        marker = f.status / "worker.json"
        for _ in range(100):
            if json.loads(marker.read_bytes())["state"] == "ready":
                break
            time.sleep(0.05)
        assert json.loads(marker.read_bytes())["state"] == "ready"
        f.args.action = "health"
        assert api.run(f.args) == 0
        assert json.loads((f.root / "health.json").read_bytes())["last_ok"]
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)
    assert processes[0].returncode == 0
    assert json.loads(marker.read_bytes())["state"] == "offline"
    operation = f.queue()
    f.args.action = "boot"
    with pytest.raises(host.HostError, match="queue_requires_review"):
        api.run(f.args)
    assert len(processes) == 1 and (f.requests / host.REQUEST).read_text().strip() == operation
    assert json.loads(marker.read_bytes())["state"] == "review"
