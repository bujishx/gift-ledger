"""Protected site state and review shared by DSM and Ubuntu, plus DSM scheduled tasks."""
import contextlib
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time

import maintenance_host as host
import owner_login_code as owner

need = host.require
PRIVATE = "@giftledger-maintenance"
UBUNTU_HOME = Path("/var/lib/giftledger-maintenance")
VOLUME = re.compile(r"volume[1-9][0-9]*")
STABLE = {"idle", "failed", "succeeded", "cancelled", "expired"}


def volume_path(station):
    path = host.absolute(station)
    need(len(path.parts) >= 4 and VOLUME.fullmatch(path.parts[1]) and path.parts[2] != PRIVATE,
         "dsm_volume_unavailable")
    return Path("/") / path.parts[1]


def durable_root(station, project):
    volume = volume_path(station)
    host.trusted_chain(volume)
    need(volume.is_mount() and not has_acl(volume), "dsm_volume_unavailable")
    return volume / PRIVATE / project


def has_acl(path):
    return any("acl" in name.lower() for name in os.listxattr(path))


def private(path):
    host.trusted_chain(path)
    info = path.lstat()
    need(info.st_gid == 0 and stat.S_IMODE(info.st_mode) == 0o700 and not has_acl(path),
         "dsm_private_directory_untrusted")


def canonical_root(api, alias):
    if not alias.is_symlink():
        return alias
    private(api.BASE)
    path = Path(os.readlink(alias))
    need(alias.lstat().st_uid == 0 and path.is_absolute() and path.name == alias.name
         and (path.parent == UBUNTU_HOME or (len(path.parts) == 4 and path.parent.name == PRIVATE
                                             and VOLUME.fullmatch(path.parts[1]))),
         "dsm_link_mismatch")
    private(path.parent)
    private(path)
    return path


def link_tools(api, root):
    # The boot and monitoring tasks run independently and can repair or report a missing link.
    alias = api.BASE / root.name
    if alias == root:
        return
    api.managed_dir(api.BASE)
    private(api.BASE)
    if not os.path.lexists(alias):
        alias.symlink_to(root, target_is_directory=True)
        host.sync_dir(api.BASE)
    need(canonical_root(api, alias) == root, "dsm_link_mismatch")


@contextlib.contextmanager
def locked(path, *, engine_fd=None):
    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CREAT, 0o600, dir_fd=engine_fd)
    with os.fdopen(fd, "r+b") as stream:
        meta = os.fstat(fd)
        # Earlier manual backups create an empty coordinator lock with the administrator's umask.
        modes = (0o600, 0o640, 0o644) if engine_fd is not None else (0o600,)
        need(stat.S_ISREG(meta.st_mode) and (meta.st_uid, meta.st_gid, meta.st_nlink) == (0, 0, 1)
             and stat.S_IMODE(meta.st_mode) in modes and not has_acl(fd), "untrusted_install_lock")
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def copy_private(api, src, dst):
    # Only a stopped root-owned tree, with no links, sockets, user-controlled paths or ACLs.
    private(src)
    dst.mkdir(mode=0o700, exist_ok=True)
    private(dst)
    for path in src.iterdir():
        info = path.lstat()
        target = dst / path.name
        if stat.S_ISDIR(info.st_mode):
            copy_private(api, path, target)
        else:
            mode = stat.S_IMODE(info.st_mode)
            need(mode in (0o600, 0o400) and not has_acl(path), "untrusted_existing_site_tool")
            api.same_file(target, api.verified_bytes(path, mode), mode)
    host.sync_dir(dst)


def migrate(api, legacy, root, prepared):
    record, data, members = prepared
    saved = legacy.with_name(".previous-" + record["instance"])
    need(not os.path.lexists(saved) and not os.path.lexists(root), "dsm_link_mismatch")
    private(legacy)
    with locked(legacy / "install.lock"):
        previous = api.read_record(legacy)
        if record["platform"] == "ubuntu":
            need(previous["platform"] == "ubuntu", "existing_site_or_version_differs")
            # Do not retire the old root until both the private worker and public queue are idle.
            with host.ipc_handles(verified_config(legacy, previous)) as handles:
                need(not os.listdir(handles["requests"]), "dsm_queue_requires_review")
            api.require_idle(legacy, previous)
        if previous != record:
            api.upgrade_installed(legacy, previous, record, data, members)
        need(not api.worker_pids(api.worker_args(legacy, record)), "site_worker_still_finishing")
        with locked(legacy / "state/worker.lock"):
            api.require_idle(legacy, record)
            cfg = verified_config(legacy, record)
            with host.ipc_handles(cfg) as handles:
                need(not os.listdir(handles["requests"]), "dsm_queue_requires_review")
            need(not os.path.lexists(saved) and not os.path.lexists(root), "dsm_link_mismatch")
            stage = Path(tempfile.mkdtemp(dir=root.parent, prefix=".migrate-"))
            copy_private(api, legacy, stage)
            cfg["archive"] = str(root / "dsm-backup.pyz")
            host.atomic_file(stage / "state/binding.json", host.encoded(cfg), 0o600)
            host.sync_dir(stage)
            # Both renames are local to their respective filesystems. Keep the original for review.
            legacy.rename(saved)
            host.sync_dir(legacy.parent)
            try:
                stage.rename(root)
            except OSError:
                saved.rename(legacy)
                host.sync_dir(legacy.parent)
                raise
            host.sync_dir(root.parent)


def install_location(api, args, prepared):
    record = prepared[0]
    if record["platform"] == "ubuntu":
        root = UBUNTU_HOME / record["project"]
        station = host.absolute(record["station"])
        need(station != UBUNTU_HOME and station not in UBUNTU_HOME.parents
             and UBUNTU_HOME not in station.parents, "private_state_overlaps_station")
    else:
        need(record["platform"] == "dsm", "unknown_maintenance_platform")
        root = durable_root(record["station"], record["project"])
    api.managed_dir(root.parent)
    private(root.parent)
    api.managed_dir(api.BASE)
    private(api.BASE)
    alias = api.BASE / root.name
    with locked(root.parent / ("." + root.name + ".lock")):
        if alias.is_symlink():
            need(os.readlink(alias) == str(root) and alias.lstat().st_uid == 0, "dsm_link_mismatch")
        elif os.path.lexists(alias):
            need(args.action == "install", "dsm_rebind_not_safe")
            migrate(api, alias, root, prepared)
        if os.path.lexists(root):
            private(root)
        state = root / "state"
        if os.path.lexists(state):
            private(state)
        if args.action == "rebind":
            need(all(os.isatty(i) for i in (0, 1, 2)), "interactive_server_administrator_required")
            need(not os.path.lexists(state / "binding.json"), "dsm_rebind_not_safe")
        elif not (state / "binding.json").exists():
            with host.directories(Path(record["station"])) as station:
                with host.directories(Path(host.IPC), station) as ipc:
                    allowed = {"requests"}
                    if (state / "init.json").exists():
                        allowed.update(("status", "owner.sha256"))
                    need(not set(os.listdir(ipc)) - allowed, "dsm_binding_missing")
    return root


def verified_config(root, record):
    state = root / "state"
    private(state)
    binding = (state / "binding.json").lstat()
    need(stat.S_ISREG(binding.st_mode) and (binding.st_uid, binding.st_gid, binding.st_nlink) == (0, 0, 1)
         and stat.S_IMODE(binding.st_mode) == 0o600 and not has_acl(state / "binding.json"),
         "existing_worker_binding_differs")
    cfg = host.read_config(state)
    need(all(cfg[k] == record[k] for k in ("project", "station", "instance", "station_inode"))
         and cfg.get("platform", "dsm") == record["platform"] and cfg["sha256"] == record["archive_sha256"]
         and cfg["archive"] == str(root / "dsm-backup.pyz"), "existing_worker_binding_differs")
    site = owner.binding(record["project"], record["instance"], record["origin"])[0]
    owner.verify_site_metadata(Path(record["station"]), site)
    owner.store_binding(Path(record["station"]), site, setup=False)
    with host.ipc_handles(cfg) as handles:
        need(host.read_at(handles["base"], "owner.sha256", 65, expected_uid=0, expected_mode=0o640)
             == (cfg["owner_digest"] + "\n").encode(), "owner_registration_mismatch")
    return cfg


mark = host.worker_state


def before_start(api, root, record):
    cfg = verified_config(root, record)
    with host.ipc_handles(cfg) as handles:
        fd = handles["requests"]
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        mark(handles, cfg, "offline")
        if os.listdir(fd) or any(r.get("state") not in STABLE for r in api.outcomes(root).values()):
            mark(handles, cfg, "review")
            raise host.HostError("dsm_queue_requires_review")


def public_json(fd, name):
    data, _ = owner.read_file(fd, name, private_config=True)
    value = json.loads(data)
    need(isinstance(value, dict), "dsm_rebind_not_safe")
    return value


def health(api, root, record, cfg):
    with host.ipc_handles(cfg) as handles:
        tasks = api.outcomes(root)
        if any(row.get("state") == "needs_review" for row in tasks.values()):
            mark(handles, cfg, "review")
            raise host.HostError("original_operation_requires_review")
        if not api.accepting(root, record):
            mark(handles, cfg, "review" if os.listdir(handles["requests"]) else "offline")
            raise host.HostError("dsm_listener_offline")
        # The synchronous worker cannot sample during a long backup/restore. Do not kill or restart it.
        if any(row.get("state") in ("running", "applying", "verifying", "preflighting")
               for row in tasks.values()):
            print("本站维护任务正在执行，保留原进程。")
            return
        sample = public_json(handles["status"], "overview.json")
        check_sample(sample, cfg)
        age = time.time() - datetime.fromisoformat(sample["sampled_at"].replace("Z", "+00:00")).timestamp()
        need(-5 <= age <= 300, "dsm_sample_stale")
        for name, role in (("backup.request", "backup"), ("restore.request", "restore"),
                           ("enroll.request", "enrollment")):
            try:
                stamp = os.stat(name, dir_fd=handles["requests"], follow_symlinks=False).st_mtime
            except FileNotFoundError:
                continue
            if tasks.get(role, {}).get("state") not in ("eligible", "awaiting_packet"):
                need(time.time() - stamp <= 300, "dsm_queue_requires_review")
        print("本站维护服务运行正常。")


def monitor(api, root, record, cfg):
    # Keep a bounded, non-sensitive observation in the private home, independent of the worker.
    observation = root / "health.json"
    report = {"instance": record["instance"], "checked_at": datetime.now(timezone.utc).isoformat()}
    try:
        health(api, root, record, cfg)
    except host.HostError as exc:
        code = str(exc)
        if code not in ("dsm_listener_offline", "dsm_sample_stale"):
            raise
        prior = {}
        if observation.exists():
            prior = json.loads(api.verified_bytes(observation, 0o600))
            need(prior["instance"] == record["instance"], "dsm_link_mismatch")
        report.update(failure=code, last_ok=prior.get("last_ok"))
        host.atomic_file(observation, host.encoded(report), 0o600)
        print("上次巡检通过时间（UTC）", report["last_ok"] or "未知")
        if prior.get("failure"):
            raise
        print("首次探测异常，下次巡检将再次核对。", code)
        return
    report.update(failure=None, last_ok=report["checked_at"])
    host.atomic_file(observation, host.encoded(report), 0o600)


def check_sample(sample, cfg):
    need((sample["format"], sample["project"], sample["instance"]) ==
         ("giftledger-owner-overview-v1", cfg["project"], cfg["instance"]), "dsm_rebind_not_safe")
    need(datetime.fromisoformat(sample["sampled_at"].replace("Z", "+00:00")).tzinfo is not None,
         "dsm_rebind_not_safe")


def scheduled(api, args, package):
    # This entry point is copied from prepare and hashed by the independent DSM task.
    if args.action == "boot":
        volume = volume_path(args.station)
        until = time.monotonic() + 120
        while not (volume.is_mount() and Path(args.station).is_dir()):
            need(time.monotonic() < until, "dsm_volume_unavailable")
            time.sleep(2)
    root = durable_root(args.station, args.project)
    need((root / "state/binding.json").is_file(), "dsm_binding_missing")
    private(root.parent)
    private(root)
    data, members = api.read_package(package)
    with locked(root / "install.lock"):
        record = api.read_record(root)
        need((record["platform"], record["instance"], record["origin"], record["station"])
             == ("dsm", args.instance, args.origin, args.station), "existing_site_or_version_differs")
        need(hashlib.sha256(data).hexdigest() == record["installer_sha256"] and
             hashlib.sha256(members["dsm-backup.pyz"]).hexdigest() == record["archive_sha256"],
             "dsm_release_changed")
        cfg = verified_config(root, record)
        if args.action == "boot":
            api.dsm_ready(record)
            site, ip, port = owner.binding(args.project, args.instance, args.origin)
            prepare = owner.service([str(api.DSM), "--host", owner.DOCKER_SOCKET], args.project, "prepare")
            owner.verify_prepare(prepare, Path(args.station), site, ip, port)
            need(prepare["Image"] == record["image"], "prepare_image_changed")
        files = {api.ARCHIVE: data, **members}
        # Reject any conflicting bytes before replenishing even one file.
        for name, expected in files.items():
            path = root / name
            if args.action == "health":
                need(os.path.lexists(path), "dsm_program_missing")
            if args.action == "health" or os.path.lexists(path):
                need(api.verified_bytes(path, 0o400) == expected, "modified_existing_site_tool")
        if args.action == "health":
            need(canonical_root(api, api.BASE / args.project) == root, "dsm_link_mismatch")
            monitor(api, root, record, cfg)
        else:
            for name, expected in files.items():
                api.same_file(root / name, expected, 0o400)
            link_tools(api, root)
            api.start(root, record)
            print("本站维护服务已开始监听。")
    return 0


def orphan_config(root, record):
    """Only reconnect an intact, previously initialized IPC tree. Never chmod or replace it."""
    site = owner.binding(record["project"], record["instance"], record["origin"])[0]
    station = Path(record["station"])
    owner.verify_site_metadata(station, site)
    owner.store_binding(station, site, setup=False)
    cfg = {k: record[k] for k in ("project", "instance", "station", "station_inode")}
    if record["platform"] == "ubuntu":
        cfg["platform"] = "ubuntu"
    cfg.update(archive=str(root / "dsm-backup.pyz"), sha256=record["archive_sha256"], ipc_inodes={})
    with host.directories(station) as directory:
        need(host.identity(os.fstat(directory)) == record["station_inode"], "station_identity_changed")
        with host.directories(Path(host.IPC), directory) as base:
            cfg["ipc_inodes"]["base"] = host.identity(os.fstat(base))
            for name in ("requests", "status"):
                with host.directories(Path(name), base) as child:
                    cfg["ipc_inodes"][name] = host.identity(os.fstat(child))
    with host.ipc_handles(cfg) as handles:
        digest, _ = owner.read_file(handles["base"], "owner.sha256", private_config=True)
        need(re.fullmatch(rb"[0-9a-f]{64}\n", digest), "owner_registration_mismatch")
        cfg["owner_digest"] = digest[:-1].decode("ascii")
    return cfg


def previous_results(fd, cfg):
    sample = public_json(fd, "overview.json")
    check_sample(sample, cfg)
    stamp = datetime.fromisoformat(sample["sampled_at"].replace("Z", "+00:00"))
    need(time.time() - stamp.timestamp() > 300, "dsm_rebind_not_safe")
    result = public_json(fd, "result.json")
    need(result["project"] == cfg["project"] and result["format"] == host.FORMAT
         and result["state"] in ("idle", "succeeded", "failed"), "dsm_rebind_not_safe")
    rows = {"result.json": result}
    for name, dest in (("restore.json", "web-restore.json"), ("enrollment.json", "enrollment.json")):
        row = public_json(fd, name)
        need((row["project"], row["instance_id"]) == (cfg["project"], cfg["instance"])
             and row["state"] in STABLE, "dsm_rebind_not_safe")
        rows[dest] = {"public": row}
    for row in rows.values():
        value = row.get("public", row)
        operation = value["operation_id"]
        need(operation is None if value["state"] == "idle" else host.HEX_ID.fullmatch(operation),
             "dsm_rebind_not_safe")
    return rows


def confirm(record, operation, rebind):
    need(all(os.isatty(i) for i in (0, 1, 2)), "interactive_server_administrator_required")
    print("项目", record["project"], "网址", record["origin"], "实例", record["instance"])
    if rebind:
        print("将用本站已核实的身份重建私有绑定，保留原账本、站主登录和已登记钥匙。请另行核对提醒设置。")
    if operation:
        print("将留存并撤销以下待执行的备份请求，不执行备份。任务编号", operation)
    challenge = ("重新绑定 " if rebind else "撤销排队 ") + record["instance"]
    if operation:
        challenge += " " + operation
    need(input("核实无误后输入「" + challenge + "」，其他输入退出\n").strip() == challenge,
         "operator_cancelled")


def queue_id(fd):
    need(set(os.listdir(fd)) <= {host.REQUEST}, "dsm_queue_requires_review")
    return host.request_id(fd)


def unstarted(root, handles):
    operation = queue_id(handles["requests"])
    if operation:
        result = public_json(handles["status"], "result.json")
        need(result["operation_id"] != operation and result["state"] in ("idle", "succeeded", "failed")
             and not os.path.lexists(root / "state/jobs" / operation), "dsm_queue_requires_review")
    return operation


def retire(api, root, handles, cfg, operation):
    fd = handles["requests"]
    need(unstarted(root, handles) == operation, "dsm_queue_requires_review")
    if operation:
        receipt = dict(project=cfg["project"], instance=cfg["instance"], operation_id=operation,
                       state="cancelled", code="unexecuted_backup_retired_by_admin")
        api.same_file(root / "state/jobs" / ("cancelled-" + operation + ".json"),
                      host.encoded(receipt), 0o600)
        host.retire_marker(fd, operation)
    need(not os.listdir(fd), "dsm_queue_requires_review")


def no_worker(api, root):
    names = {str(base / api.WORKER).encode() for base in (root, api.BASE / root.name)}
    for path in Path("/proc").iterdir():
        if path.name.isdecimal():
            try:
                if path.stat().st_uid == 0:
                    args = (path / "cmdline").read_bytes().split(b"\0")
                    need(not (names.intersection(args) and b"serve" in args), "site_worker_still_finishing")
            except (FileNotFoundError, ProcessLookupError):
                continue


@contextlib.contextmanager
def offline_review(api, root, record, cfg):
    need(record["platform"] == ("ubuntu" if root.parent == UBUNTU_HOME else "dsm"),
         "existing_worker_binding_differs")
    engine = Path(record["station"]) / ".giftledger-backup-state"
    with host.directories(engine) as fd, host.ipc_handles(cfg) as handles:
        st = os.fstat(fd)
        need((st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)) == (0, 0, 0o700) and not has_acl(fd),
             "untrusted_engine_state")
        with locked("coordinator.lock", engine_fd=fd):
            fcntl.flock(handles["requests"], fcntl.LOCK_EX | fcntl.LOCK_NB)
            no_worker(api, root)
            api.require_idle(root, record)
            registration = engine / "site.json"
            if os.path.lexists(registration):
                entry = json.loads(api.verified_bytes(registration, 0o600))
                need((entry["project"], entry["instance_id"]) == (cfg["project"], cfg["instance"]),
                     "foreign_site_run")
            else:
                runs = engine / "runs"
                need(not (runs.exists() and any(runs.iterdir())) and not (engine / "last-result.json").exists(),
                     "dsm_rebind_not_safe")
            for name, allowed in (("key-change.json", {"completed", "cancelled"}),
                                  ("restore.json", {"completed", "rejected"})):
                path = engine / name
                if os.path.lexists(path):
                    need(json.loads(api.verified_bytes(path, 0o600))["stage"] in allowed,
                         "dsm_rebind_not_safe")
            yield handles


def check_surviving_state(api, state, cfg, receipts):
    # A lost binding alone is repairable only if the original, private bootstrap and
    # every remaining local result agree with the public, root-owned receipts.
    private(state)
    private(state / "jobs")
    need(not os.path.lexists(state / "binding.json"), "dsm_rebind_not_safe")
    initial = json.loads(api.verified_bytes(state / "init.json", 0o600))
    need(initial.get("platform", "dsm") == cfg.get("platform", "dsm"), "dsm_rebind_not_safe")
    need(all(initial[key] == cfg[key] for key in ("instance", "project", "station", "station_inode",
                                                "owner_digest")), "dsm_rebind_not_safe")
    for name, receipt in receipts.items():
        local = json.loads(api.verified_bytes(state / name, 0o600))
        need(local.get("public", local) == receipt.get("public", receipt), "dsm_rebind_not_safe")


def rebind(api, root, record):
    state = root / "state"
    surviving = os.path.lexists(state)
    cfg = orphan_config(root, record)
    # Never hold a live API submission lock while waiting for human input.
    with offline_review(api, root, record, cfg) as handles:
        receipts = previous_results(handles["status"], cfg)
        pending = unstarted(root, handles)
        if surviving:
            check_surviving_state(api, state, cfg, receipts)
    confirm(record, pending, True)
    need(orphan_config(root, record) == cfg, "dsm_rebind_not_safe")
    with offline_review(api, root, record, cfg) as handles:
        need(unstarted(root, handles) == pending
             and previous_results(handles["status"], cfg) == receipts, "dsm_rebind_not_safe")
        if surviving:
            with locked(state / "worker.lock"):
                check_surviving_state(api, state, cfg, receipts)
                mark(handles, cfg, "review")
                api.same_file(state / "binding.json", host.encoded(cfg), 0o600)
                retire(api, root, handles, cfg, pending)
            return
        stage = Path(tempfile.mkdtemp(dir=root, prefix=".rebind-"))
        private(stage)
        (stage / "jobs").mkdir(mode=0o700)
        for name, value in {**receipts, "binding.json": cfg, "init.json": cfg}.items():
            host.atomic_file(stage / name, host.encoded(value), 0o600)
        api.same_file(stage / "worker.lock", b"", 0o600)
        host.sync_dir(stage)
        need(not os.path.lexists(state), "dsm_rebind_not_safe")
        stage.rename(state)
        host.sync_dir(root)
        mark(handles, cfg, "review")
        retire(api, root, handles, cfg, pending)


def review_queue(api, root, record):
    cfg = verified_config(root, record)
    with offline_review(api, root, record, cfg) as handles:
        operation = unstarted(root, handles)
        need(operation, "dsm_queue_requires_review")
    confirm(record, operation, False)
    with offline_review(api, root, record, cfg) as handles:
        mark(handles, cfg, "review")
        retire(api, root, handles, cfg, operation)
