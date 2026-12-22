"""Install or rescue one site from the release's maintenance-install.pyz on its Docker host."""
import argparse
import contextlib
import fcntl
import hashlib
import getpass
import http.client
import io
import json
import os
from pathlib import Path
import re
import resource
import secrets
import shlex
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
from urllib.parse import urlsplit

import maintenance_host as host
import owner_login_code as owner
import dsm_maintenance as dsm
import ubuntu_maintenance as ubuntu

BASE = Path("/root/.giftledger-maintenance")
PYTHON = "/usr/bin/python3"
SYSTEMCTL = "/usr/bin/systemctl"
ARCHIVE = "maintenance-install.pyz"
KEY_ACTIONS = ("recover-key", "prepare-key-change", "prepare-existing-key-change", "finish-key-change", "cancel-key-change")
MEMBERS = ("maintenance_host.py", "ubuntu_certificate_timer.py", "owner_login_code.py", "dsm-backup.pyz")
MAX_BYTES = 8 * 1024**2
RESULT_FILES = {"backup": "result.json", "enrollment": "enrollment.json", "restore": "web-restore.json"}
WORKER = "maintenance_host.py"
UNIT_DIR = Path("/etc/systemd/system")
DSM = Path("/var/packages/ContainerManager/target/usr/bin/docker")
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C", "HOME": "/root"}
need = host.require


def command(argv, *, text=False):
    result = subprocess.run([str(v) for v in argv], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, env=ENV, timeout=120)
    need(result.returncode == 0, "host_command_failed_" + Path(argv[0]).name)
    return result.stdout.decode("utf-8").strip() if text else result.stdout


def same_file(path, data, mode):
    """Only create a complete file or adopt previously installed identical root-owned bytes."""
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        # install.lock serializes project actions; atomically publish without replacing another file.
        # A fixed sibling also lets us finish the link/unlink pair after a power loss.
        tmp = path.with_name("." + path.name + ".giftledger-installing")
        try:
            fd = os.open(str(tmp), os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            fd = os.open(str(tmp), os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW)
            old = os.fstat(fd)
            if not (stat.S_ISREG(old.st_mode) and old.st_nlink == 1 and old.st_uid == 0 and not old.st_mode & 0o022):
                os.close(fd)
                raise host.HostError("untrusted_install_staging_file")
            os.ftruncate(fd, 0)
        try:
            with os.fdopen(fd, "wb") as out:
                os.fchmod(out.fileno(), mode)
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            try:
                os.link(tmp, str(path), follow_symlinks=False)
            except FileExistsError:
                pass
        finally:
            if os.path.lexists(tmp):
                os.unlink(tmp)
        host.sync_dir(path.parent)
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        tmp = path.with_name("." + path.name + ".giftledger-installing")
        if info.st_nlink == 2 and os.path.lexists(tmp) and host.identity(tmp.lstat()) == host.identity(info):
            os.unlink(tmp)
            host.sync_dir(path.parent)
            info = os.fstat(fd)
        need(stat.S_ISREG(info.st_mode) and (info.st_uid, info.st_gid) == (0, 0)
             and stat.S_IMODE(info.st_mode) == mode and info.st_nlink == 1
             and info.st_size == len(data) and stream.read(len(data) + 1) == data, "installed_file_conflict")


def managed_dir(path):
    host.trusted_chain(path.parent)
    try:
        path.mkdir(mode=0o700)
        host.sync_dir(path.parent)
    except FileExistsError:
        pass
    host.trusted_chain(path)
    need(stat.S_IMODE(path.stat().st_mode) == 0o700, "host_install_directory_permissions")


def platform():
    if os.path.lexists("/etc.defaults/synoinfo.conf") or os.path.lexists("/var/packages/ContainerManager"):
        need(os.access(DSM, os.X_OK), "container_manager_not_ready")
        return "dsm", str(DSM)
    return "ubuntu", str(host.ubuntu_docker())


def read_package(package):
    for parent in package.parents:
        info = parent.lstat()
        sticky_tmp = parent in (Path("/tmp"), Path("/var/tmp")) and bool(info.st_mode & stat.S_ISVTX)
        need(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and
             (not info.st_mode & 0o022 or (parent != package.parent and sticky_tmp)), "untrusted_install_directory")
    fd = os.open(str(package), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        need(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022
             and 0 < info.st_size <= MAX_BYTES, "untrusted_install_archive")
        data = stream.read(MAX_BYTES+1)
        need(len(data) == info.st_size, "untrusted_install_archive")
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        allowed = set(MEMBERS) | {"__main__.py", "maintenance_install.py"}
        items = z.infolist()
        # Previously installed archives predate the DSM recovery module.
        if "finish_jobs.py" in z.namelist():
            allowed.update(("finish_jobs.py", "dsm_deploy.py"))
        if "dsm_maintenance.py" in z.namelist():
            allowed.add("dsm_maintenance.py")
        if "ubuntu_maintenance.py" in z.namelist():
            allowed.add("ubuntu_maintenance.py")
        need(len(items) == len(allowed) and {i.filename for i in items} == allowed
             and sum(i.file_size for i in items) < MAX_BYTES, "install_archive_layout_invalid")
        return data, {n: z.read(n) for n in MEMBERS}


def verify_image_copy(driver, prepare, package):
    # docker cp to stdout is a tar. Inspect the single regular file without extracting anything.
    limit = len(package) + 65536
    def limit_export():
        resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
    with tempfile.TemporaryFile() as output:
        process = subprocess.run([*driver, "cp", prepare + ":/opt/gift-ledger-install/" + ARCHIVE, "-"],
            stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
            preexec_fn=limit_export, env=ENV, timeout=90)
        need(process.returncode == 0 and output.tell() <= limit, "prepare_install_archive_invalid")
        output.seek(0)
        with tarfile.open(fileobj=output, mode="r:") as tar:
            members = tar.getmembers()
            need(len(members) == 1 and members[0].isreg() and members[0].name in (ARCHIVE, "./" + ARCHIVE)
                 and members[0].size == len(package) and tar.extractfile(members[0]).read() == package,
                 "prepare_install_archive_mismatch")


def discover(project, instance, origin, station, package):
    binding, ip, port = owner.binding(project, instance, origin)
    kind, binary = platform()
    driver = [binary, "--host", owner.DOCKER_SOCKET]
    prepare = owner.service(driver, project, "prepare")
    import dsm_deploy as deploy
    pending = deploy.wait_job(prepare) and prepare["State"]["Status"] == "running"
    owner.verify_prepare(prepare, station, binding, ip, port, pending=pending)
    need(prepare.get("Name") == "/" + project + "-prepare-1" and not prepare["State"].get("OOMKilled")
         and host.IMAGE.fullmatch(prepare["Image"]), "prepare_identity_mismatch")
    need(all(m["Destination"] in {"/station","/work/mysql","/tmp","/var/lib/mysql"} for m in prepare["Mounts"]),
         "unexpected_prepare_mount")
    verify_image_copy(driver, prepare["Id"], package)
    owner.verify_site_metadata(station, binding)
    owner.verify_services(owner.service(driver, project, "api"), owner.service(driver, project, "web"),
                          station, binding, ip, port)
    with owner.directory(station) as fd:
        inode = host.identity(os.fstat(fd))
    record = {"project": project, "instance": instance, "origin": origin, "station": str(station),
            "station_inode": inode, "platform": kind, "image": prepare["Image"],
            "installer_sha256": hashlib.sha256(package).hexdigest()}
    release = host.release_metadata(prepare["Config"]["Labels"])
    if release is not None:
        record["release_images"] = release
    if deploy.wait_job(prepare):
        import finish_jobs
        try:
            finish_jobs.finish(driver, kind, project, station, instance, ip, port, prepare, release)
        except deploy.DeployError as exc:
            raise owner.RecoveryError(str(exc)) from None
        final = owner.service(driver, project, "prepare")
        need(finish_jobs.identity(final) == finish_jobs.identity(prepare), "prepare_image_changed")
        owner.verify_prepare(final, station, binding, ip, port)
    return record


def read_record(root):
    host.trusted_chain(root)
    info = (root / "installation.json").lstat()
    need(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and stat.S_IMODE(info.st_mode) == 0o600
         and info.st_nlink == 1 and 0 < info.st_size < 4096, "invalid_host_install_record")
    record = json.loads((root / "installation.json").read_bytes())
    need(record["project"] == root.name and host.PROJECT.fullmatch(root.name)
         and host.IMAGE.fullmatch(record["image"]), "host_install_project_changed")
    return record


def bootstrap_mounts(record):
    """Seal only the empty bind sources created by Compose, before issuing any site credential."""
    with host.directories(Path(record["station"])) as station, contextlib.ExitStack() as opened:
        need(host.identity(os.fstat(station)) == record["station_inode"], "station_identity_changed")
        rows = []

        def child(parent, name, allowed):
            try:
                os.mkdir(name, 0o700, dir_fd=parent)
                os.fsync(parent)
            except FileExistsError:
                pass
            fd = os.open(name, host.DIR | os.O_RDONLY, dir_fd=parent)
            opened.callback(os.close, fd)
            rows.append((fd, parent, name, allowed))
            return fd

        ipc = child(station, host.IPC, {"requests"})
        child(ipc, "requests", set())
        child(station, owner.OWNER, set())

        def validate(fd, parent, name, allowed):
            info = os.fstat(fd)
            entry = os.stat(name, dir_fd=parent, follow_symlinks=False)
            need(info.st_uid == 0 and host.identity(info) == host.identity(entry)
                 and set(os.listdir(fd)) <= allowed, "initial_maintenance_mount_already_in_use")

        for row in rows:
            validate(*row)
        for fd, parent, name, allowed in rows:
            # DSM uses chmod to switch new directories out of inherited ACL mode.
            os.fchmod(fd, 0o700)
            for acl in os.listxattr(fd):
                if acl in {"system.posix_acl_access", "system.posix_acl_default"}:
                    os.removexattr(fd, acl)
            need(not any("acl" in acl.lower() for acl in os.listxattr(fd))
                 and stat.S_IMODE(os.fstat(fd).st_mode) == 0o700, "unexpected_maintenance_mount_acl")
            validate(fd, parent, name, allowed)
            os.fsync(fd)


def verified_bytes(path, mode):
    fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        need(stat.S_ISREG(info.st_mode) and (info.st_uid, info.st_gid, info.st_nlink) == (0, 0, 1)
             and stat.S_IMODE(info.st_mode) == mode and info.st_size <= MAX_BYTES, "untrusted_existing_site_tool")
        return stream.read(MAX_BYTES + 1)


def replace_owned(path, before, after, mode):
    actual = verified_bytes(path, mode)
    need(actual in (before, after), "modified_existing_site_tool")
    if actual != after:
        host.atomic_file(path, after, mode)


def require_idle(root, record):
    station_state = Path(record["station"]) / ".giftledger-backup-state"
    stable = {"idle", "succeeded", "failed", "cancelled", "expired"}
    need(all(r.get("state") in stable for r in outcomes(root).values()), "finish_site_tasks_before_upgrade")
    for name, final in (("certificate.json", {"completed", "rolled-back"}),
                        ("restore.json", {"completed", "rejected", "preflight"})):
        p = station_state / name
        need(not p.exists() or json.loads(verified_bytes(p,0o600))["stage"] in final, "finish_site_tasks_before_upgrade")
    runs = station_state / "runs"
    for p in runs.iterdir() if runs.exists() else ():
        need(host.HEX_ID.fullmatch(p.name), "foreign_site_run")
        row = json.loads(verified_bytes(p / "run.json", 0o600))
        need((row["project"], row["instance_id"], row["session_id"]) ==
             (record["project"], record["instance"], p.name), "foreign_site_run")
        need(row["stage"] in ("finished","preflight-failed") and not row.get("private_cleanup_pending"),
             "finish_site_tasks_before_upgrade")
    change = station_state / "key-change.json"
    if change.exists():
        row = json.loads(verified_bytes(change, 0o600))
        need((row["project"], row["instance"]) == (record["project"], record["instance"]), "foreign_site_run")
        if row["stage"] == "testing":
            trial = row.get("trial", row["operation"])
            need(host.HEX_ID.fullmatch(trial), "foreign_site_run")
            trial_file = runs / trial / "run.json"
            if trial_file.exists():
                failed = json.loads(verified_bytes(trial_file, 0o600))
                need((failed["project"], failed["instance_id"], failed["session_id"]) ==
                     (record["project"], record["instance"], trial) and failed["stage"] == "preflight-failed"
                     and not failed.get("worker_id") and not failed.get("bundle_id"),
                     "finish_site_tasks_before_upgrade")
        else:
            need(row["stage"] in ("prepared", "completed", "cancelled"), "finish_site_tasks_before_upgrade")


def upgrade_installed(root, previous, record, data, members):
    """Resume a same-instance update from the root-owned original release archive."""
    pinned = ("project", "instance", "origin", "station", "station_inode", "platform")
    need(all(previous[k] == record[k] for k in pinned), "existing_site_or_version_differs")
    state = root / "state"
    binding = host.read_config(state)
    need(binding["project"] == record["project"] and binding["instance"] == record["instance"]
         and binding["station"] == record["station"] and binding["station_inode"] == record["station_inode"]
         and binding["archive"] == str(root / "dsm-backup.pyz") and binding.get("platform", "dsm") == record["platform"]
         and binding["sha256"] in (previous["archive_sha256"], record["archive_sha256"]), "existing_worker_binding_differs")
    token = previous["installer_sha256"]
    need(host.SHA.fullmatch(token), "previous_installer_digest_invalid")
    folder = root / ("previous-" + token)
    managed_dir(folder)
    saved = folder / ARCHIVE
    if not saved.exists():
        original = verified_bytes(root / ARCHIVE, 0o400)
        need(hashlib.sha256(original).hexdigest() == token, "previous_installer_digest_mismatch")
        same_file(saved, original, 0o400)
    original, older = read_package(saved)
    need(hashlib.sha256(original).hexdigest() == token
         and hashlib.sha256(older["dsm-backup.pyz"]).hexdigest() == previous["archive_sha256"],
         "previous_installer_digest_mismatch")
    same_file(folder/"installation.json", host.encoded(previous), 0o400)
    plan = folder / "update-target.json"
    same_file(plan, host.encoded(record), 0o400)
    station = Path(record["station"])
    station_state = station / ".giftledger-backup-state"
    def private_engine_dir(fd):
        st = os.fstat(fd)
        need((st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)) == (0, 0, 0o700)
             and not any("acl" in item.lower() for item in os.listxattr(fd)), "untrusted_engine_state")
    with owner.directory(station_state) as engine:
        private_engine_dir(engine)
    require_idle(root, record)
    for name, expected in {ARCHIVE:original, **older}.items():
        need(verified_bytes(root/name,0o400) in (expected, (data if name == ARCHIVE else members[name])),
             "modified_existing_site_tool")
    # TERM requests graceful shutdown after the active operation. Avoid signalling a
    # worker by name, or using an unverified administrator-customized service command.
    pids = worker_pids(worker_args(root, previous))
    need(len(pids) <= 1, "multiple_site_workers")
    if pids:
        need(worker_pids(worker_args(root, previous)) == pids, "site_worker_changed")
        os.kill(pids[0], signal.SIGTERM)
        end = time.monotonic() + 30
        while worker_pids(worker_args(root, previous)):
            need(time.monotonic() < end, "site_worker_still_finishing")
            time.sleep(.2)
    with owner.directory(station_state) as engine, contextlib.ExitStack() as stack:
        private_engine_dir(engine)
        fd = os.open("coordinator.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=engine)
        engine_lock = stack.enter_context(os.fdopen(fd, "r+b"))
        st = os.fstat(fd)
        need(stat.S_ISREG(st.st_mode) and st.st_uid == 0 and st.st_nlink == 1
             and not st.st_mode & 0o022, "untrusted_engine_lock")
        worker_lock = stack.enter_context((state / "worker.lock").open("rb"))
        fcntl.flock(worker_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(engine_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        require_idle(root, record)
        for name, new_content in members.items():
            replace_owned(root/name, older[name], new_content, 0o400)
        replace_owned(root/ARCHIVE, original, data, 0o400)
        binding["sha256"] = record["archive_sha256"]
        host.atomic_file(state / "binding.json", host.encoded(binding), 0o600)
        if record["platform"] == "ubuntu":
            current = unit_files(root, record)
            old = {k: v.replace(record["image"].encode("ascii"), previous["image"].encode("ascii"))
                   for k, v in current.items()}
            if root.parent == dsm.UBUNTU_HOME:
                api = sys.modules[__name__]
                ubuntu.install_rescue(api, root, record)
                current = ubuntu.protected_units(api, record, current)
                old = ubuntu.protected_units(api, previous, old)
            for name, expected in current.items():
                replace_owned(UNIT_DIR/name, old[name], expected, 0o644)
        host.atomic_file(root/"installation.json", host.encoded(record), 0o600)


def prepare_install(args, package):
    data, members = read_package(package)
    record = discover(args.project, args.instance, args.origin, host.absolute(args.station), data)
    record["archive_sha256"] = hashlib.sha256(members["dsm-backup.pyz"]).hexdigest()
    return record, data, members


def install(root, args, package, prepared=None, *, launch=True):
    record, data, members = prepared or prepare_install(args, package)
    digest = record["archive_sha256"]
    first = root / "installation.json"
    if first.exists():
        previous = read_record(root)
        if previous != record:
            upgrade_installed(root, previous, record, data, members)
    else:
        need(set(os.listdir(root)) == {"install.lock"}, "host_install_directory_in_use")
        host.atomic_file(first, host.encoded(record), 0o600)
    same_file(root / ARCHIVE, data, 0o400)
    for name, raw in members.items():
        same_file(root / name, raw, 0o400)
    cfg = {"archive": str(root / "dsm-backup.pyz"), "sha256": digest}
    archive = host.archive_module(cfg)
    if record["platform"] == "dsm":
        pkg = archive.target.Package.discover(backup_events=True)
        need(DSM.resolve() == (pkg.target / "usr/bin/docker").resolve(), "dsm_engine_changed")
        binary = DSM
    else:
        binary = host.ubuntu_docker()
    site = archive.HostSite(archive.ops.Docker(binary), args.project, record["station"])
    profile = site.runtime_profile()
    need(site.coordinator["image"] == record["image"] == profile["maintenance_image"], "prepare_image_changed")
    archive.check_service_control(site, dict(profile, instance_id=record["instance"]),
                                  pkg if record["platform"] == "dsm" else None)
    state = root / "state"
    if getattr(args, "action", "install") == "rebind":
        dsm.rebind(sys.modules[__name__], root, record)
    if (state / "binding.json").exists():
        bound = host.read_config(state)
        need(all(bound[k] == v for k, v in dict(cfg, project=args.project, instance=args.instance,
                 station=record["station"], station_inode=record["station_inode"]).items())
             and bound.get("platform", "dsm") == record["platform"], "existing_worker_binding_differs")
        with host.ipc_handles(bound) as handles:
            # init may have persisted its private binding immediately before losing power.
            try:
                owner_bytes = host.read_at(handles["base"], "owner.sha256", 65, expected_uid=0, expected_mode=0o640)
            except FileNotFoundError:
                owner_bytes = (bound["owner_digest"]+"\n").encode()
                host.publish(handles["base"], "owner.sha256", owner_bytes)
            need(owner_bytes == (bound["owner_digest"]+"\n").encode(), "owner_registration_mismatch")
    else:
        # No legacy bearer is issued. Only the site's one-time code or configured password can authorize the owner.
        # A fixed, unpredictable digest also lets the operator retry an interrupted bootstrap.
        secret_file = root / "bootstrap-digest"
        if not secret_file.exists():
            host.atomic_file(secret_file, (secrets.token_hex(32)+"\n").encode(), 0o600)
        if not (state / "init.json").exists():
            bootstrap_mounts(record)
        host.init(argparse.Namespace(project=args.project, state=str(state), instance=args.instance,
            station=record["station"], archive=cfg["archive"], sha256=digest, platform=record["platform"],
            owner_digest=secret_file.read_text().strip()))
    binding, _, _ = owner.binding(args.project, args.instance, args.origin)
    owner.store_binding(Path(record["station"]), binding, setup=True)
    bound = host.read_config(state)
    if bound.get("release_images") != record.get("release_images"):
        if "release_images" in record:
            bound["release_images"] = record["release_images"]
        else:
            bound.pop("release_images", None)
        host.atomic_file(state / "binding.json", host.encoded(bound), 0o600)
    host.refresh_release_tags(state, bound, record["image"])
    if record["platform"] == "ubuntu":
        units(root, record)
    if record["platform"] == "dsm" or root.parent == dsm.UBUNTU_HOME:
        dsm.link_tools(sys.modules[__name__], root)
    if launch:
        return start(root, record)


def service(project):
    return "giftledger-maintenance-" + project + ".service"


def backup_alert_units(root, project):
    name = "giftledger-backup-alert-" + project
    return {
        name + ".service": (
            "[Unit]\nDescription=Check GiftLedger backup health\nAfter=network-online.target\n"
            "[Service]\nType=oneshot\nExecStart=" + site_command(root, "check-backup") +
            " --scheduled\nTimeoutStartSec=120\nNoNewPrivileges=yes\n").encode(),
        name + ".timer": (
            "[Unit]\nDescription=Check GiftLedger backup health every 15 minutes\n"
            "[Timer]\nOnCalendar=*:0/15\nPersistent=true\n"
            "[Install]\nWantedBy=timers.target\n").encode(),
    }


def unit_files(root, record):
    state, image, p = root / "state", record["image"], record["project"]
    worker = command([PYTHON, "-I", root / WORKER, "systemd-unit", "--state", state, "--key-image", image])
    cert = "giftledger-certificate-" + p
    timer = root / "ubuntu_certificate_timer.py"
    files = {service(p): worker}
    for kind in ("service", "timer"):
        files[cert+"."+kind] = command([PYTHON, "-I", timer, kind+"-unit", "--state", state, "--key-image", image])
    return files


def units(root, record):
    p = record["project"]
    cert = "giftledger-certificate-" + p
    files = unit_files(root, record)
    files.update(backup_alert_units(root, p))
    host.trusted_chain(UNIT_DIR)
    files = ubuntu.write_units(sys.modules[__name__], root, record, files)
    command([SYSTEMCTL, "daemon-reload"])
    for name in files:
        loaded = command([SYSTEMCTL, "show", "--property=FragmentPath", "--value", name], text=True)
        dropins = command([SYSTEMCTL, "show", "--property=DropInPaths", "--value", name], text=True)
        need(loaded == str(UNIT_DIR / name) and not dropins, "systemd_unit_definition_changed")
    command([SYSTEMCTL, "enable", "--now", cert+".timer"])
    command([SYSTEMCTL, "enable", "--now", "giftledger-backup-alert-" + p + ".timer"])
    command([SYSTEMCTL, "enable", "--now", ubuntu.watch_name(p) + ".timer"])
    command([SYSTEMCTL, "enable", service(p)])


def worker_args(root, record):
    return [PYTHON, "-I", str(root / WORKER), "serve", "--state", str(root / "state"), "--persistent",
            "--key-enrollment", "--web-restore", "--key-image", record["image"]]


def worker_pids(args):
    expected = [v.encode() for v in args]
    found=[]
    for proc in Path("/proc").iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            if proc.stat().st_uid == 0 and (proc / "cmdline").read_bytes().split(b"\0") == expected + [b""] and (
                    proc / "exe").resolve() == Path(PYTHON).resolve():
                found.append(int(proc.name))
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
    return found


def accepting(root, record):
    pids = worker_pids(worker_args(root, record))
    need(len(pids) <= 1, "multiple_site_workers")
    if not pids:
        return False
    with (root / "state/worker.lock").open("rb") as probe:
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return worker_pids(worker_args(root, record)) == pids
    return False


def dsm_ready(record, timeout=300):
    # DSM may deliver its boot event before the site's volume and Container Manager are available.
    station = Path(record["station"])
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        try:
            identity = host.identity(station.lstat())
        except FileNotFoundError:
            identity = None
        if identity is not None:
            need(identity == record["station_inode"], "station_directory_mismatch")
            if os.access(DSM, os.X_OK):
                try:
                    probe = subprocess.run([str(DSM), "--host", owner.DOCKER_SOCKET, "version", "--format",
                                            "{{.Server.Version}}"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                           stderr=subprocess.DEVNULL, env=ENV, timeout=3)
                    if probe.returncode == 0 and probe.stdout.strip():
                        return
                except (FileNotFoundError, subprocess.TimeoutExpired):
                    pass
        time.sleep(2)
    raise host.HostError("container_manager_or_site_volume_not_ready")


def start(root, record):
    need(not any(row.get("state") == "needs_review" for row in outcomes(root).values()),
         "original_operation_requires_review")
    if accepting(root, record):
        return
    if record["platform"] == "ubuntu":
        command([SYSTEMCTL, "start", service(record["project"])])
    else:
        if not worker_pids(worker_args(root, record)):
            dsm_ready(record)
            dsm.before_start(sys.modules[__name__], root, record)
            logfile = root / "worker.log"
            if logfile.exists() and logfile.stat().st_size > 65536:
                os.replace(str(logfile), str(root / "worker.previous.log"))
            with logfile.open("ab") as out:
                subprocess.Popen(worker_args(root, record), stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                                 close_fds=True, start_new_session=True, env=ENV)
    until = time.monotonic() + 15
    while time.monotonic() < until:
        if accepting(root, record):
            need(not any(row.get("state") == "needs_review" for row in outcomes(root).values()),
                 "original_operation_requires_review")
            return
        time.sleep(.25)
    raise host.HostError("worker_not_listening_check_status")


def outcomes(root):
    state = root / "state"
    info = {}
    for role, name in RESULT_FILES.items():
        path = state / name
        if path.exists():
            row = json.loads(path.read_bytes())
            public = row.get("public", row)
            keys = ("operation_id", "state", "code", "backup_id", "cleanup", "cleanup_code")
            info[role] = {k: public[k] for k in keys if k in public}
    return info


def site_command(root, action, operation=None):
    args = [PYTHON, "-I", str(root / ARCHIVE), action, "--project", root.name]
    if operation:
        args.extend(("--operation", operation))
    return shlex.join(args)


def status(root, record):
    info = outcomes(root)
    active = accepting(root, record)
    paused = False
    for role, row in info.items():
        op = row.get("operation_id")
        state = row.get("state")
        interrupted = not active and (role, state) in {("backup", "running"), ("restore", "applying")}
        if (state == "needs_review" or interrupted) and isinstance(op, str) and host.HEX_ID.fullmatch(op):
            row["review_command"] = site_command(root, "review-" + role, op)
        paused |= state == "needs_review" or (record.get("platform") in ("dsm", "ubuntu") and state not in dsm.STABLE)
    if not active and record.get("platform") in ("dsm", "ubuntu"):
        cfg = dsm.verified_config(root, record)
        with host.ipc_handles(cfg) as handles:
            pending = set(os.listdir(handles["requests"]))
            if pending:
                info["queue_requires_review"] = True
                if not paused and pending == {host.REQUEST}:
                    info["pending_backup"] = host.request_id(handles["requests"])
                    info["queue_review_command"] = site_command(root, "review-queue")
                paused = True
    if not active and not paused:
        info["start_command"] = site_command(root, "start")
    info.update(project=record["project"], instance_id=record["instance"], origin=record["origin"],
                worker_listening=active)
    evidence = root / "state/image-tags.json"
    if record.get("release_images") and evidence.exists():
        info["image_tags"] = json.loads(evidence.read_bytes())
    return info


ALERT_MESSAGES = {"failed": "最近的整站备份失败，请在内网维护页查看回执。",
                  "overdue": "已达到设定的最长无成功备份时间，请安排备份。",
                  "never": "本站尚无通过实际解密核验的整站备份。",
                  "unknown": "无法确认最近的成功备份，请检查本站维护状态。",
                  "delivery": "站外监测未确认收到本次状态，请检查监测地址与网络。"}


def heartbeat_url(value):
    if not value:
        return None
    parts = urlsplit(value)
    need(len(value) <= 2048 and value.isascii() and not any(ord(c) <= 32 or ord(c) == 127 for c in value)
         and parts.scheme == "https" and parts.hostname and not parts.username and not parts.password
         and parts.path not in ("", "/") and not parts.query and not parts.fragment
         and parts.port in (None, 443), "invalid_heartbeat_url")
    return parts


def configure_backup_alerts(root):
    need(sys.stdin.isatty() and sys.stderr.isatty(), "interactive_server_administrator_required")
    state = root / "state"
    settings = host.backup_alert_settings(state)
    text = input("最长多少天没有成功整站备份时提醒（1–365，回车保留 %d 天）： " % settings["days"]).strip()
    if text:
        need(text.isascii() and text.isdigit() and 1 <= int(text) <= 365, "invalid_backup_alert_days")
        settings["days"] = int(text)
    value = getpass.getpass("站外监测 HTTPS 心跳地址（不回显；回车保留，输入 - 关闭）： ").strip()
    if value:
        settings["heartbeat"] = "" if value == "-" else value
        heartbeat_url(settings["heartbeat"])
    host.atomic_file(state / "backup-alerts.json", host.encoded(settings), 0o600)
    print("本站备份提醒已保存。阈值 %d 天，站外监测%s。" %
          (settings["days"], "已设置" if settings["heartbeat"] else "未设置"))


def send_heartbeat(value, failed):
    parts = heartbeat_url(value)
    if parts:
        destination = parts.path.rstrip("/") + "/fail" if failed else parts.path
        conn = http.client.HTTPSConnection(parts.hostname, timeout=8)
        try:
            conn.request("POST", destination, body=b"")
            if not 200 <= conn.getresponse().status < 300:
                raise OSError("heartbeat_delivery_failed")
        finally:
            conn.close()


def check_backup_alerts(root, scheduled):
    state = root / "state"
    settings = host.backup_alert_settings(state)
    cfg = dict(host.read_config(state), backup_alert_days=settings["days"])
    try:
        health = host.owner_snapshot(cfg)["backup_health"]
    except (OSError, TypeError, KeyError, ValueError, host.HostError):
        health = {"issues": ["unknown"], "last_verified_at": None}
    issues = list(health["issues"])
    if settings["heartbeat"]:
        try:
            send_heartbeat(settings["heartbeat"], bool(issues))
        except (OSError, ValueError, http.client.HTTPException, host.HostError):
            issues.append("delivery")
    # A scheduled DSM mail fires on a transition, and once a day if still outstanding.
    if scheduled:
        lock_path = state / "backup-alert-delivery.lock"
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "r+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            path = state / "backup-alert-last.json"
            try:
                old = json.loads(verified_bytes(path, 0o600))
            except FileNotFoundError:
                old = {}
            now = int(time.time())
            if old.get("issues") == issues and (not issues or 0 <= now - old.get("at", 0) < 86400):
                return 0
            host.atomic_file(path, host.encoded({"issues": issues, "at": now}), 0o600)
    print(root.name + " 整站备份提醒 · " + (" ".join(ALERT_MESSAGES[k] for k in issues) if issues else "正常"))
    print("最近成功核验：" + (health["last_verified_at"] or "未能确认") + "；提醒阈值 %d 天。" % settings["days"])
    return 1 if issues else 0


def run(args):
    need(os.geteuid() == 0 and sys.flags.isolated, "root_and_isolated_python_required")
    os.umask(0o077)
    need(host.PROJECT.fullmatch(args.project), "invalid_project")
    package = Path(sys.argv[0]).absolute()
    api = sys.modules[__name__]
    if args.action in ("boot", "health"):
        return dsm.scheduled(api, args, package)
    if args.action in ("ubuntu-boot", "ubuntu-health"):
        return ubuntu.scheduled(api, args, package)
    prepared = None
    root = BASE / args.project
    if args.action in ("install", "rebind"):
        prepared = prepare_install(args, package)
        root = dsm.install_location(api, args, prepared)
        managed_dir(BASE)
        managed_dir(root)
    else:
        root = dsm.canonical_root(api, root)
        record = read_record(root)
        need(package.resolve(strict=True) == root / ARCHIVE and hashlib.sha256(package.read_bytes()).hexdigest() == record["installer_sha256"],
             "use_installed_site_tool")
        if args.action == "status":
            print(json.dumps(status(root, record), ensure_ascii=False, sort_keys=True))
            return 0
        if args.action == "check-backup":
            return check_backup_alerts(root, args.scheduled)
        if args.action == "configure-backup-alerts":
            configure_backup_alerts(root)
            return 0
        if args.action in ("configure-backup-mail", "test-backup-mail", "deliver-backup-mail"):
            need(record["platform"] == "dsm", "dsm_backup_mail_required")
            state = root / "state"
            cfg = host.read_config(state)
            need(cfg.get("platform", "dsm") == "dsm" and cfg["project"] == record["project"]
                 and cfg["instance"] == record["instance"], "existing_worker_binding_differs")
            host.archive_module(cfg)
            import backup_mail
            need(str(backup_mail.__file__).startswith(cfg["archive"] + "/"), "unexpected_backup_mail_module")
            if args.action == "deliver-backup-mail":
                return backup_mail.deliver(host, state, cfg, args.event)
            if args.action == "configure-backup-mail":
                backup_mail.configure(host, state, cfg, args.use_dsm_recipient)
            else:
                backup_mail.test_delivery(host, state, cfg)
            return 0
        if args.action == "login-code":
            return subprocess.call([PYTHON, "-I", str(root / "owner_login_code.py"), "issue", "--project", args.project,
                    "--instance", record["instance"], "--station", record["station"], "--origin", record["origin"]], env=ENV)
    lockfd = os.open(str(root / "install.lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(lockfd, "r+b") as lock:
        meta = os.fstat(lockfd)
        need(stat.S_ISREG(meta.st_mode) and (meta.st_uid, meta.st_gid, meta.st_nlink) == (0, 0, 1)
             and stat.S_IMODE(meta.st_mode) == 0o600, "untrusted_install_lock")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        def launch(record):
            # systemd's verified entry takes this lock itself before repairing the worker.
            if record["platform"] == "ubuntu":
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            start(root, record)
        if args.action in ("install", "rebind"):
            install(root, args, package, prepared, launch=False)
            record = read_record(root)
            launch(record)
            print("本站维护服务已就绪。 " + record["origin"] + "/maintenance")
            if record["platform"] == "dsm":
                print("请从新版《本站维护说明》复制本站开机脚本和独立巡检脚本。升级后请同步更新两项任务。")
        elif args.action == "review-queue":
            dsm.review_queue(api, root, record)
            launch(record)
            print("已留存撤销回执，原请求未执行。本站维护服务已恢复接单。")
        elif args.action in KEY_ACTIONS:
            host.archive_module({"archive": str(root / "dsm-backup.pyz"), "sha256": record["archive_sha256"]})
            import key_lifecycle
            key_lifecycle.run(sys.modules[__name__], root, record, args.action)
        elif args.action == "start":
            launch(record)
            print("本站维护服务已开始监听。")
        else:
            need(host.HEX_ID.fullmatch(args.operation), "invalid_operation")
            command_args = [PYTHON, "-I", root / WORKER, args.action, "--state", root / "state",
                            "--key-image", record["image"], "--operation", args.operation]
            need(subprocess.call([str(a) for a in command_args], env=ENV) == 0, "original_job_still_requires_review")
            launch(record)
            print("本站维护服务已恢复接单。")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="安装本站宿主维护服务、查询离线回单或收尾原任务")
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("install", "rebind", "review-queue", "boot", "health", "ubuntu-boot", "ubuntu-health",
                   "status", "check-backup", "configure-backup-alerts", "configure-backup-mail",
                   "test-backup-mail", "deliver-backup-mail", "login-code", "start",
                   "review-backup", "review-enrollment", "review-restore", *KEY_ACTIONS):
        sub=commands.add_parser(action)
        sub.add_argument("--project", required=True)
        if action=="check-backup":
            sub.add_argument("--scheduled", action="store_true")
        if action=="deliver-backup-mail":
            sub.add_argument("--event", help=argparse.SUPPRESS)
        if action=="configure-backup-mail":
            sub.add_argument("--use-dsm-recipient", action="store_true", help="采用 DSM 通知中唯一的收件邮箱")
        if action in ("install", "boot", "health", "rebind"):
            for flag in ("station", "instance", "origin"):
                sub.add_argument("--"+flag, required=True)
        if action in ("ubuntu-boot", "ubuntu-health"):
            sub.add_argument("--instance", required=True)
        if action.startswith("review-") and action != "review-queue":
            sub.add_argument("--operation", required=True)
    args=parser.parse_args(argv)
    try:
        return run(args)
    except Exception as exc:
        code = str(exc) if isinstance(exc, owner.RecoveryError) else host.machine_code(exc,"host_install_environment_invalid")
        help_text = {
            "initial_maintenance_mount_already_in_use": "发现旧站维护资料，已停止。请先核对宿主绑定，再按《本站维护说明》处理。",
            "dsm_binding_missing": "缺少本站私有维护资料。请保留原站，按《本站维护说明》核实后重新绑定。",
            "dsm_program_missing": "本站维护程序缺失。请先核对原站及任务，再按本站说明检查开机服务。",
            "dsm_link_mismatch": "本站维护目录或兼容入口冲突。请保留两处资料，核实绑定与卷位置。",
            "dsm_private_directory_untrusted": "私有目录权限不符合要求，请检查所属用户、用户组和访问控制列表。",
            "modified_existing_site_tool": "维护程序内容已变化，已停止。请核对发行包与原站安装记录。",
            "dsm_queue_requires_review": "发现未收尾的请求，已暂停接单。请核对任务，只有待执行备份时可使用 review-queue。",
            "dsm_listener_offline": "维护进程未运行。请核对开机任务和站点身份，再按说明处理。",
            "dsm_sample_stale": "维护采样超过五分钟未更新。请核查卷、任务进度和维护进程。",
            "dsm_release_changed": "维护程序与本站安装记录不符。请按新说明核实安装版本并更新开机及巡检脚本。",
            "dsm_volume_unavailable": "无法确认受保护的数据卷，请核对本站目录、挂载及权限。",
            "dsm_rebind_not_safe": "旧站资料不完整或仍有任务，不能自动接管。请保留现场并核查原任务。",
            "operator_cancelled": "已退出本站管理员操作。",
            "invalid_heartbeat_url": "请输入有效的 HTTPS 监测地址（443 端口，使用路径中的令牌）。",
            "invalid_backup_alert_days": "提醒天数须为 1–365 的整数。",
            "invalid_backup_mail_recipient": "请输入一个完整的收件邮箱地址。",
            "backup_mail_not_configured": "请先运行 configure-backup-mail 设置本站收件人。",
            "backup_mail_sender_missing": "请在 DSM「控制面板 → 通知 → 电子邮件」设置有效的发件人邮箱。",
            "backup_mail_program_missing": "群晖未提供所需的本机 ssmtp 发信程序，待发提醒已保留。",
            "backup_mail_config_missing": "群晖发信程序无法读取 SMTP 配置，请核对 DSM 通知的自定义 SMTP 发件人。",
            "backup_mail_connection_timeout": "连接 DSM 配置的邮件服务超时，待发提醒已保留。",
            "backup_mail_connection_failed": "群晖发信程序未能连接邮件服务，请核对 SMTP 服务器、端口和网络。",
            "backup_mail_tls_failed": "SMTP 的安全连接失败，请核对 DSM 的邮件服务器、加密设置和系统时间。",
            "backup_mail_auth_failed": "邮件服务拒绝 SMTP 身份验证，请核对 DSM 的发件人及邮件服务授权。",
            "backup_mail_rejected": "邮件服务拒收，请核对 DSM 的发件人、本站收件人及邮件服务限制。",
            "backup_mail_delivery_failed": "邮件服务未确认接收。请核对 DSM 通知中的 SMTP 发件人及网络，待发提醒会保留重试。",
            "dsm_backup_mail_required": "此命令适用于群晖 DSM。",
            "dsm_recipient_not_unique": "DSM 通知中没有唯一可用的收件人。可在本机交互终端仅为本站指定一个邮箱。",
            "dsm_recipient_unavailable": "无法从 DSM 读取收件人。可在本机交互终端仅为本站指定一个邮箱。",
            "interactive_server_administrator_required": "请在本站服务器交互式管理员终端运行这条命令。",
            "a_matching_backup_is_required": "请先做一份本站常规备份，再从维护页开始补领。",
            "matching_published_site_backup_required": "本站找不到该编号的已核验备份。可先运行常规备份，再用新编号补领。",
            "recovery_private_key_or_backup_failed_verification": "用登记钥匙核验该备份失败。请选与当前登记钥匙匹配的本站备份，或先做一次常规备份。",
            "saved_key_confirmation_mismatch": "确认码与本站这次换钥不符。请在原维护页重新选中刚保存的钥匙，使用本次确认码。",
            "cancel_other_key_change_first": "已准备另一种换钥方式。请先完成原换钥或运行 cancel-key-change 取消。",
            "encrypted_key_package_required": "请在同一维护页打开加密回执，并复制完整的加密钥匙包。",
            "prepare_key_change_first": "请先在本站准备换钥并保存新钥匙。",
            "key_change_backup_not_verified": "首份新备份尚未通过核验。请核对本站备份和服务状态，再在本次操作上继续或取消。",
            "rotation_requires_completion": "此次换钥已进入备份或提交阶段。请用完成换钥命令核对并继续同一次操作。",
            "container_manager_identity_outdated": "群晖登记的本站 Web 或 API 容器编号已过期。请保留原容器，按《站主升级》核对。若正在换钥，请保留原钥匙、新钥匙和确认码，核实后再继续原操作。",
            "container_manager_not_ready": "请先核对群晖 Container Manager 是否已安装并运行。",
            "ubuntu_docker_not_trusted": "请核对 Ubuntu 本机 Docker 的安装路径、属主及权限。",
        }
        registration = re.fullmatch(r"dsm_(web|api)_registration_(missing|sync_failed|disabled|invalid)", code)
        if registration:
            role = "Web" if registration[1] == "web" else "API"
            help_text[code] = ("无法核实群晖 " + role + " 容器登记。请保留原容器、备份和钥匙，"
                               "在 Container Manager 核对本站项目、容器编号及运行状态。")
        print(help_text.get(code, "本站维护操作未完成。请核对本站资料和离线状态。") + " (" + code + ")", file=sys.stderr)
        if args.action == "ubuntu-boot" and code in (
                "dsm_queue_requires_review", "original_operation_requires_review", "dsm_binding_missing",
                "existing_site_or_version_differs", "modified_existing_site_tool", "existing_worker_binding_differs"):
            return 78
        return 1
