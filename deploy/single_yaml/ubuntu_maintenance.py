"""Ubuntu systemd boot and independent monitoring for a single bound site."""
import hashlib
import os
from pathlib import Path

import dsm_maintenance as shared
import maintenance_host as host
import owner_login_code as owner

need = host.require
BOOT = Path("/etc/giftledger-maintenance")

# Keep both the verifier and its digest in the root-owned service definition.
# This runs before importing any code from the installed site or the rescue package.
VERIFY = (
    "import hashlib,os,pathlib,stat,sys; "
    "p=pathlib.Path(sys.argv[2]); "
    "all(stat.S_ISDIR(i.st_mode) and i.st_uid==0 and not i.st_mode & 0o022 "
    "for i in (a.lstat() for a in p.parents)) or sys.exit(78); "
    "s=p.lstat(); "
    "(stat.S_ISREG(s.st_mode) and s.st_uid==0 and stat.S_IMODE(s.st_mode)==0o400 and s.st_nlink==1 "
    "and s.st_size<=8388608 and hashlib.sha256(p.read_bytes()).hexdigest()==sys.argv[1]) or sys.exit(78); "
    "os.execv(sys.executable,[sys.executable,'-IB']+sys.argv[2:])"
)


def rescue(record):
    need(host.PROJECT.fullmatch(record["project"]) and host.SHA.fullmatch(record["installer_sha256"]),
         "invalid_host_install_record")
    return BOOT / record["project"] / (record["installer_sha256"] + ".pyz")


def entry(api, record, action):
    argv = (api.PYTHON, "-IB", "-c", VERIFY, record["installer_sha256"], rescue(record),
            action, "--project", record["project"], "--instance", record["instance"])
    return "ExecStart=" + " ".join(host.unit_arg(a) for a in argv) + "\n"


def watch_name(project):
    return "giftledger-health-" + project


def protected_units(api, record, plain):
    project = record["project"]
    worker = api.service(project)
    check = watch_name(project)
    alarm = "giftledger-alert-maintenance-" + project + ".service"
    units = dict(plain)
    script = units[worker].decode()
    old, = [line for line in script.splitlines(keepends=True) if line.startswith("ExecStart=")]
    units[worker] = script.replace(old, entry(api, record, "ubuntu-boot")).encode()
    units[check + ".service"] = (
        "[Unit]\nDescription=Check GiftLedger maintenance (" + project + ")\nOnFailure=" + alarm +
        "\n[Service]\nType=oneshot\nUser=root\nUMask=0077\nNoNewPrivileges=yes\nTimeoutStartSec=90\n"
        + entry(api, record, "ubuntu-health")).encode()
    units[check + ".timer"] = (
        "[Unit]\nDescription=Check GiftLedger maintenance every five minutes (" + project + ")\n"
        "[Timer]\nOnActiveSec=7min\nOnUnitActiveSec=5min\nAccuracySec=5s\n"
        "[Install]\nWantedBy=timers.target\n").encode()
    units[alarm] = (
        "[Unit]\nDescription=Report GiftLedger maintenance failure (" + project + ")\n"
        "[Service]\nType=oneshot\nNoNewPrivileges=yes\nStandardOutput=journal+console\nSyslogLevel=err\n"
        "ExecStart=/usr/bin/echo GiftLedger " + project + " maintenance check failed. Inspect "
        + check + ".service\n").encode()
    return units


def install_rescue(api, root, record):
    dest = rescue(record)
    for folder in (BOOT, dest.parent):
        api.managed_dir(folder)
        shared.private(folder)
    raw = api.verified_bytes(root / api.ARCHIVE, 0o400)
    need(hashlib.sha256(raw).hexdigest() == record["installer_sha256"], "modified_existing_site_tool")
    api.same_file(dest, raw, 0o400)


def write_units(api, root, record, plain):
    """Adopt only byte-identical units or this project's exact pre-migration units."""
    files = protected_units(api, record, plain)
    saved = api.BASE / (".previous-" + record["instance"])
    old = {}
    if os.path.lexists(saved):
        shared.private(saved)
        if api.verified_bytes(saved / "installation.json", 0o600) == host.encoded(record):
            old = {k: v.replace(str(root).encode(), str(api.BASE / root.name).encode()) for k, v in plain.items()}
    for name, data in files.items():
        path = api.UNIT_DIR / name
        if os.path.lexists(path):
            need(api.verified_bytes(path, 0o644) in (data, old.get(name)), "modified_existing_site_tool")
            need(not api.command([api.SYSTEMCTL, "show", "--property=DropInPaths", "--value", name], text=True),
                 "systemd_unit_definition_changed")
    install_rescue(api, root, record)
    for name, data in files.items():
        path = api.UNIT_DIR / name
        if name in old and os.path.lexists(path):
            api.replace_owned(path, old[name], data, 0o644)
        else:
            api.same_file(path, data, 0o644)
    return files


def scheduled(api, args, package):
    """Run from a separately pinned copy, never from the shared station."""
    root = shared.UBUNTU_HOME / args.project
    need(os.path.lexists(root) and os.path.lexists(root / "state/binding.json"), "dsm_binding_missing")
    for folder in (root.parent, root, BOOT, BOOT / args.project):
        shared.private(folder)
    with shared.locked(root / "install.lock"):
        record = api.read_record(root)
        need(record["platform"] == "ubuntu" and record["instance"] == args.instance
             and package == rescue(record), "existing_site_or_version_differs")
        data, members = api.read_package(package)
        need(hashlib.sha256(data).hexdigest() == record["installer_sha256"]
             and hashlib.sha256(members["dsm-backup.pyz"]).hexdigest() == record["archive_sha256"],
             "modified_existing_site_tool")
        need((root / "state/binding.json").is_file(), "dsm_binding_missing")
        cfg = shared.verified_config(root, record)
        files = {api.ARCHIVE: data, **members}
        check = args.action == "ubuntu-health"
        for name, expected in files.items():
            file = root / name
            if os.path.lexists(file):
                need(api.verified_bytes(file, 0o400) == expected, "modified_existing_site_tool")
            else:
                need(not check, "dsm_program_missing")
        if check:
            need(shared.canonical_root(api, api.BASE / args.project) == root, "dsm_link_mismatch")
            shared.monitor(api, root, record, cfg)
            return 0
        need(args.action == "ubuntu-boot", "unknown_maintenance_action")
        driver = [str(host.ubuntu_docker()), "--host", owner.DOCKER_SOCKET]
        site, ip, port = owner.binding(args.project, args.instance, record["origin"])
        prepare = owner.service(driver, args.project, "prepare")
        owner.verify_prepare(prepare, Path(record["station"]), site, ip, port)
        need(prepare["Image"] == record["image"], "prepare_image_changed")
        need(not api.worker_pids(api.worker_args(root, record)), "site_worker_still_finishing")
        with shared.locked(root / "state/worker.lock"):
            for name, expected in files.items():
                api.same_file(root / name, expected, 0o400)
            shared.link_tools(api, root)
            shared.before_start(api, root, record)
        # The launcher's CLOEXEC lock closes on exec. systemd tracks the worker's actual PID.
        os.execv(api.PYTHON, api.worker_args(root, record))
