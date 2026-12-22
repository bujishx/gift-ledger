"""One-shot Compose jobs: publish completion only from a fresh, unprivileged waiter."""
import json
import os
from pathlib import Path
import signal
import socket
import sys
import time

READY = Path("/tmp/giftledger-ready.json")
TASKS = {"prepare": Path("/station/data/root_config"), "initialize": Path("/work/site")}
NOBODY = 65534


def completed(role):
    # Older YAML and manual one-shot commands retain their original exit semantics.
    if os.environ.get("GIFTLEDGER_JOB_WAIT") != "1":
        return
    if os.getpid() != 1 or os.geteuid() != 0 or sys.argv[1:] != [role]:
        raise RuntimeError("unexpected Compose job invocation")
    identity = json.loads((TASKS[role] / "site/control/identity.json").read_bytes())
    if identity["project"] != os.environ["GIFTLEDGER_PROJECT"]:
        raise RuntimeError("job identity changed")
    proof = json.dumps([role, identity["project"], identity["instance_id"],
                        socket.gethostname(), time.time_ns()], separators=(",", ":"))
    # The worker has returned and its locks have been released. Discard all open
    # application files, imported modules, environment and root credentials.
    sys.stdout.flush()
    sys.stderr.flush()
    os.chdir("/")
    os.setgroups([])
    os.setresgid(NOBODY, NOBODY, NOBODY)
    os.setresuid(NOBODY, NOBODY, NOBODY)
    os.closerange(3, os.sysconf("SC_OPEN_MAX"))
    os.execve(sys.executable, [sys.executable, "-IB", __file__, proof], {})


def wait_for_host():
    if (os.getpid() != 1 or os.getresuid() != (NOBODY,) * 3
            or os.getresgid() != (NOBODY,) * 3 or os.getgroups()):
        raise RuntimeError("not an unprivileged waiter")
    # No timeout that would turn a successful job into an unsolicited exit.
    # tmpfs is empty on every start, even when Docker reuses a container ID.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    with READY.with_suffix(".writing").open("x") as stream:
        stream.write(sys.argv[1] + "\n")
        os.fchmod(stream.fileno(), 0o444)
    READY.with_suffix(".writing").replace(READY)
    print("任务已完成，等待本站维护安装程序正常收尾。", flush=True)
    while True:
        signal.pause()


if __name__ == "__main__":
    wait_for_host()
