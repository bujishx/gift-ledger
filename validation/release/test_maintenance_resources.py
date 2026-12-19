"""Resource checks and preflight retirement with fake procfs and a local, in-memory Docker double."""
from contextlib import nullcontext
from io import StringIO
import json
import os
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(os.name != "posix", reason="Linux host IPC")
LEGACY = {"MemTotal": 7903, "MemFree": 268, "Inactive(file)": 3902, "Active(file)": 1556,
          "Cached": 5559, "Buffers": 64, "Shmem": 163, "SReclaimable": 402, "SwapFree": 6791}
ZONES = "Node 0, zone      DMA\n  low      0\nNode 0, zone   Normal\n  low      16384\n"


def memory(**changes):
    return "".join(f"{name}: {n * 1024} kB\n" for name, n in dict(LEGACY, **changes).items() if n is not None)


@pytest.fixture
def runtime(monkeypatch):
    for directory in ("backend/app/services", "deploy/single_yaml", "deploy/release/backup_ops"):
        monkeypatch.syspath_prepend(str(ROOT / directory))
    import maintenance_restore_queue as queue
    import maintenance_host as host
    ops = queue.engine.ops
    proc = {"/proc/meminfo": memory(), "/proc/zoneinfo": ZONES}

    def read(path, **kwargs):
        if path not in proc:
            raise OSError
        return StringIO(proc[path])

    monkeypatch.setattr(ops, "open", read, raising=False)
    monkeypatch.setattr(os, "sysconf", lambda key: 4096)
    return queue, host, ops, proc


def test_kernel_precedence_and_legacy_estimate(runtime, monkeypatch):
    _, _, ops, proc = runtime
    assert ops._available_memory_mib() == 268 + 3902 // 2 - 64
    monkeypatch.setattr(os, "sysconf", lambda key: 16384)
    assert ops._available_memory_mib() == 268 + 3902 // 2 - 256
    del proc["/proc/zoneinfo"]
    proc["/proc/meminfo"] = memory(MemAvailable=512)
    assert ops.private_worker_resources()[:4] == ["--memory", "256m", "--memory-swap", "256m"]
    assert ops.private_worker_resources()[-1].endswith("size=64m")
    proc["/proc/meminfo"] = memory(MemAvailable=6000)
    assert ops.private_worker_resources()[1:4] == ["1728m", "--memory-swap", "1728m"]
    assert ops.private_worker_resources()[-1].endswith("size=1536m")


@pytest.mark.parametrize("mem", [
    memory(MemAvailable=511), memory(MemAvailable=0), memory(Cached=163),
    memory(Dirty=3800, Writeback=100), memory(**{"Inactive(file)": 0}),
])
def test_low_memory_never_borrows_swap_or_active_cache(runtime, mem):
    _, _, ops, proc = runtime
    proc["/proc/meminfo"] = mem
    with pytest.raises(ops.BackupOpsError, match="maintenance_memory_headroom_low"):
        ops.private_worker_resources()


@pytest.mark.parametrize("mem,zones", [
    (memory() + "MemAvailable: -1 kB\n", ZONES), (memory() + "MemAvailable: 999999 MB\n", ZONES),
    (memory() + "MemAvailable 999999 kB\n", ZONES),
    (memory(MemAvailable=1024) + "MemAvailable: 100 kB\n", ZONES), (memory(MemAvailable=9000), ZONES),
    (memory(Cached=7904), ZONES), (memory(Shmem=None), ZONES), (memory(), None),
    (memory(), ZONES + "  low  202\n"), (memory(), ZONES + "Node 1, zone Normal\n"),
    (memory(), ""), (memory(), ZONES.replace("16384", "-4")), ("", ZONES),
])
def test_untrusted_statistics_fail_closed(runtime, mem, zones):
    _, _, ops, proc = runtime
    proc["/proc/meminfo"] = mem
    if zones is None:
        del proc["/proc/zoneinfo"]
    else:
        proc["/proc/zoneinfo"] = zones
    with pytest.raises(ops.BackupOpsError, match="maintenance_memory_unavailable"):
        ops.private_worker_resources()


def test_initial_check_before_transfer_and_subsequent_request(runtime, tmp_path, monkeypatch):
    queue, host, ops, proc = runtime
    state = tmp_path.resolve()
    cfg = dict(project="qa", instance="test", station=str(state))
    record = {"public": {"state": "idle", "operation_id": None}}
    helper = Mock(state=state)
    monkeypatch.setattr(queue.Task, "key_helper", lambda self: helper)
    stage = Mock(side_effect=ValueError("test_before_transfer"))
    monkeypatch.setattr(queue.Task, "stage", stage)
    monkeypatch.setattr(host, "atomic_file", Mock())
    monkeypatch.setattr(host, "publish", Mock())
    retire = Mock()
    monkeypatch.setattr(queue, "retire_submission", retire)
    monkeypatch.setattr(queue.enroll, "marker", lambda *a: op if a[-1] == queue.MARKER else None)
    for op, sample, code in [("a"*32, "", "maintenance_memory_unavailable"),
                             ("b"*32, memory(MemAvailable=150), "maintenance_memory_headroom_low"),
                             ("c"*32, memory(), "test_before_transfer")]:
        proc["/proc/meminfo"] = sample
        assert queue.tick(host, state, {"requests": 1, "status": 2}, cfg, record, queue.engine.dsm_backup, "image")
        assert record["public"]["operation_id"] == op and record["public"]["state"] == "failed"
        assert record["public"]["code"] == code and record["public"]["cleanup"] == "not_started"
        assert "key_started" not in record and not (state / "restore.json").exists()
    stage.assert_called_once()
    assert not helper.mock_calls and retire.call_count == 3


def test_review_exit_does_not_look_like_an_unrelated_shutdown(runtime, monkeypatch):
    _, host, _, _ = runtime
    marker = Mock()
    monkeypatch.setattr(host, "ipc_handles", lambda cfg: nullcontext({}))
    monkeypatch.setattr(host, "worker_state", marker)
    with host.listening({}, True, 78) as (_, review):
        assert review() == 78
    marker.assert_called_once_with({}, {}, "review")
    with host.listening({}, True, 78):
        pass
    marker.assert_called_with({}, {}, "offline")


@pytest.fixture
def station(runtime, tmp_path, monkeypatch):
    queue, host, ops, proc = runtime
    engine = queue.engine
    root = tmp_path.resolve()
    state = root / "state"
    state.mkdir()
    inputs = root / "restore-input"
    inputs.mkdir()
    cfg = dict(project="qa", station=str(root), instance="test")
    profile = dict(project="qa", station=str(root), state_dir=str(state), containers={"web": {"id": "web"}},
                   store_dir=str(root), maintenance_image="image", server_uuid="db", instance_id="test", recipient="qa")
    for key, value in dict(PROJECT="qa", SITE_IP="192.0.2.3", HTTPS_PORT="8443").items():
        monkeypatch.setenv("GIFTLEDGER_" + key, value)
    site = Mock()
    site.runtime_profile.return_value = profile
    site.services.return_value = profile["containers"]
    op = "a"*32
    docker = Mock()
    volume = dict(Name="qa_restore_identity", Driver="local", Labels={
        "com.docker.compose.project": "qa", "org.gift-ledger.gui-v2-project": "qa",
        "com.docker.compose.volume": "restore_identity", "org.gift-ledger.gui-v2-role": "restore_identity",
        engine.KEY_LABEL: op})
    info = dict(held=True, creates=[], queries=0, mode="low", retired=False)
    selected = Mock(bundle_hash="c"*64)
    selected.options.return_value = {"source_project": "source", "source_instance_id": "original"}
    selected.backup = {"details": {"fingerprint": {"tables": {"gift_records": {"rows": 3}}}}}
    record = {"public": {"state": "idle", "operation_id": None}}

    def execute(*args, **kw):
        mode = info["mode"]
        if args[:2] == ("volume", "ls"):
            return volume["Name"] if info["held"] else ""
        if args[:2] == ("volume", "inspect"):
            return json.dumps(volume if "--format" in args else [volume])
        if args[:2] == ("ps", "-aq"):
            return "occupied" if mode == "busy" else ""
        if args[:2] == ("volume", "rm"):
            assert args[2] == volume["Name"] and info["held"]
            info["held"] = False
            return volume["Name"]
        if args[:2] == ("ps", "-a"):
            info["queries"] += 1
            if mode == "foreign":
                volume["Labels"][engine.KEY_LABEL] = "f"*32
            if mode == "changed":
                journal = state / "restore.json"
                ops.save_json(journal, dict(ops.read_json(journal), stage="applying"))
            if mode == "running" or (mode == "orphan" and info["queries"] > 1):
                return "d"*64
            return ""
        if args[0] == "create":
            info["creates"].append(args)
            if mode == "timeout":
                raise ops.BackupOpsError("docker_unavailable_or_timed_out")
            if mode in ("start", "inspect_failed", "preview"):
                return "d"*64
            raise ops.BackupOpsError("docker_command_failed")
        if mode == "preview" and args[0] == "start":
            target = dict(project="qa", instance_id="test", server_uuid="db", url="https://192.0.2.3:8443/",
                          identity_sha256="1"*64, leaf_pem_sha256="2"*64, root_pem_sha256="3"*64)
            return json.dumps({"ok": True, "result": {"target": target}})
        if mode == "preview" and args == ("rm", "d"*64):
            return args[1]
        if args[0] == "start" and mode in ("start", "inspect_failed"):
            if mode == "inspect_failed":
                monkeypatch.setattr(engine.restore_site.Job, "owned",
                                    Mock(side_effect=ops.BackupOpsError("docker_command_failed")))
            raise ops.BackupOpsError("docker_unavailable_or_timed_out")
        raise AssertionError(args[0])

    def configure(auth, config, image, *, manifest=None, key_operation=None):
        auth.project, auth.manifest, auth.key_operation = config["project"], manifest, key_operation
        auth.state, auth.inputs, auth.host, auth.docker = state, inputs, site, docker
        auth.expected_web = ("192.0.2.3", 8443)
        auth.site, auth.server_uuid = dict(instance_id="test", origin="https://192.0.2.3:8443"), "db"

    def received(task):
        task.record.update(received=True, key_started=True, input_inode=[1, 2],
                           bundle=dict(id="b"*32, digest=selected.bundle_hash, source=selected.options(), count=3))
        task.set("preflighting")

    def tick(mode):
        info["mode"] = mode
        if mode in ("low", "foreign", "busy", "changed"):
            proc["/proc/meminfo"] = memory(MemAvailable=511)
        if mode == "invalid":
            proc["/proc/meminfo"] = ""
        assert queue.tick(host, state, {"requests": 1, "status": 2}, cfg, record, engine.dsm_backup, "image")
        assert not record.get("confirmed") and bool(record.get("engine_op")) == (mode == "preview")
        assert not any(call.args[0] in ("stop", "restart", "exec") for call in docker.call.call_args_list)
        return record["public"], ops.read_json(state / "restore.json")["stage"]

    docker.call.side_effect = execute
    monkeypatch.setattr(engine.Authority, "__init__", configure)
    monkeypatch.setattr(engine.restore_site.site, "check_web_endpoint", Mock())
    monkeypatch.setattr(engine.restore_site, "RestoreInput", lambda *a: selected)
    monkeypatch.setattr(engine.restore_site.Job, "owned",
                        lambda self, identifier: dict(running=info["mode"] != "preview", status="created", exit_code=0))
    monkeypatch.setattr(queue.enroll, "marker", lambda *a: op if a[-1] == queue.MARKER else None)
    monkeypatch.setattr(host, "atomic_file", Mock())
    monkeypatch.setattr(host, "publish", Mock())
    monkeypatch.setattr(queue, "retire_submission", lambda *a: info.update(retired=True))
    monkeypatch.setattr(queue.Task, "check_input", lambda self: [1, 2])
    monkeypatch.setattr(queue.Task, "begin", received)
    return tick, info, profile, docker, state


@pytest.mark.parametrize("modern", [False, True])
def test_preflight_stops_at_confirmation_on_both_memory_paths(runtime, station, monkeypatch, modern):
    queue, _, _, proc = runtime
    if modern:
        proc["/proc/meminfo"] = memory(MemAvailable=2048)
        del proc["/proc/zoneinfo"]
    control = Mock()
    monkeypatch.setattr(queue.engine.Authority, "check_control", control)
    tick, info, *_ = station
    receipt, phase = tick("preview")
    assert phase == receipt["state"] == "eligible" and receipt["preview"]["gift_count"] == 3
    assert info["held"] and not info["retired"] and len(info["creates"]) == 1
    assert info["creates"][0][-3] == "preflight"
    control.assert_called_once()


@pytest.mark.parametrize("mode,reason", [
    ("low", "maintenance_memory_headroom_low"), ("invalid", "maintenance_memory_unavailable"),
    ("refused", "docker_command_failed"),
])
def test_clean_rejection_after_key_transfer(station, mode, reason):
    tick, info, *_ = station
    receipt, phase = tick(mode)
    assert phase == "rejected" and receipt["state"] == "failed" and receipt["code"] == reason
    assert receipt["cleanup"] == "completed" and "cleanup_code" not in receipt
    assert not info["held"] and info["retired"] and len(info["creates"]) == int(mode == "refused")


@pytest.mark.parametrize("mode,reason,cleanup", [
    ("foreign", "maintenance_memory_headroom_low", "restore_temporary_key_not_owned"),
    ("busy", "maintenance_memory_headroom_low", "restore_key_volume_still_in_use"),
    ("changed", "maintenance_memory_headroom_low", "restore_web_job_changed"),
    ("orphan", "docker_command_failed", "restore_worker_not_retired"),
    ("running", "restore_worker_still_active", "restore_operation_retains_temporary_key"),
    ("timeout", "docker_unavailable_or_timed_out", "restore_operation_retains_temporary_key"),
    ("start", "docker_unavailable_or_timed_out", "restore_operation_retains_temporary_key"),
    ("inspect_failed", "docker_unavailable_or_timed_out", "docker_command_failed"),
])
def test_uncertainty_keeps_original_job_and_both_errors(station, mode, reason, cleanup):
    tick, info, *_ = station
    receipt, phase = tick(mode)
    assert receipt["state"] == receipt["cleanup"] == "needs_review"
    assert receipt["code"] == reason and receipt["cleanup_code"] == cleanup
    assert info["held"] and not info["retired"]
    assert phase == ("applying" if mode == "changed" else "preflight")


def test_failed_retirement_does_not_publish_false_terminal_receipt(runtime, station, monkeypatch):
    queue, host, _, _ = runtime
    tick, info, *_ = station
    monkeypatch.setattr(queue, "retire_submission", Mock(side_effect=ValueError("restore_upload_files_invalid")))
    receipt, _ = tick("low")
    assert receipt["state"] == "needs_review" and receipt["code"] == "maintenance_memory_headroom_low"
    assert receipt["cleanup_code"] == "restore_upload_files_invalid"
    assert not info["held"] and not info["retired"]
    assert all(c.args[1] == "restore.json" for c in host.publish.call_args_list)
    assert queue.wire.unpack(host.publish.call_args.args[2]) == receipt


def test_backup_and_restore_use_identical_limits_on_legacy_kernel(runtime, station):
    queue, _, ops, _ = runtime
    tick, info, profile, docker, state = station
    tick("refused")
    journal = dict(session_id="e"*32, backup_id="b"*32, verify_id="a"*32)
    with pytest.raises(ops.BackupOpsError, match="docker_command_failed"):
        queue.engine.dsm_backup.site.Worker(profile, docker, journal, state / "backup")
    assert len(info["creates"]) == 2
    for args in info["creates"]:
        i = args.index("--memory")
        assert list(args[i:i+6]) == ops.private_worker_resources()
        assert args[i+1] == args[i+3] == "1437m"
