"""Validate the current one-shot work before asking the host to stop only its two waiters."""
import fcntl
import json
import re
import time

import dsm_deploy as deploy
import owner_login_code as owner

need = deploy.need
ROLES = deploy.ROLES
JOBS = deploy.JOBS


def identity(row):
    return row["Id"], row["Image"], row["State"]["StartedAt"]


def stopped(row):
    state = row["State"]
    return (state["Status"] == "exited" and state["ExitCode"] == 0
            and not state["OOMKilled"] and row["RestartCount"] == 0
            and not state["StartedAt"].startswith("0001-")
            and not state["FinishedAt"].startswith("0001-"))


def validate(rows, original, project, instance, station, done):
    for role in ROLES:
        row = rows[role]
        state = row["State"]
        need(identity(row) == identity(original[role]), role + " 容器或启动时间发生变化，暂停收尾。")
        if role in done:
            need(stopped(row), role + " 未正常退出，暂停收尾。")
            continue
        need(state["Status"] == "running" and state.get("Health", {}).get("Status") == "healthy"
             and not state["OOMKilled"] and row["RestartCount"] == 0, role + " 尚未就绪或曾异常重启。")
    for role in JOBS:
        row = rows[role]
        cfg, host = row["Config"], row["HostConfig"]
        need(deploy.wait_job(row) and cfg["Cmd"] == [role] and host["ReadonlyRootfs"]
             and not host["Privileged"] and host["NetworkMode"] == "none"
             and host.get("Tmpfs", {}).get("/tmp") and cfg["Healthcheck"]["Test"] ==
             ["CMD", "cat", "/tmp/giftledger-ready.json"], role + " 的任务配置与本站不符。")
        if role not in done:
            deploy.proof(row, role, project, instance)
    need(owner.has_mount(rows["initialize"], "/work/site", station / "data/root_config", True),
         "初始化目录与本站不符。")
    need(deploy.started(rows["prepare"]) <= deploy.started(rows["initialize"]),
         "两个任务的启动顺序不符，请核对本次构建。")
    # While both jobs are live the earlier receipt must predate the later job.
    if not done:
        need(deploy.proof(rows["prepare"], "prepare", project, instance) <= deploy.started(rows["initialize"]),
             "准备任务和初始化任务来自不同轮次。")


def align(rows, done):
    """Two complete snapshots. Never write a vendor record or stop a whole project."""
    good = 0
    for attempt in range(10):
        wrong = []
        stale = False
        for role, row in rows.items():
            cid, enabled = deploy.registration(row["Name"][1:])
            if cid != row["Id"] or enabled is not (role not in done):
                wrong.append(role)
                stale |= cid is not None and cid != row["Id"]
        if not wrong:
            good += 1
            if good == 2:
                return
        else:
            good = 0
            if attempt < 4:
                if stale:
                    deploy.api("Container", "list", type="all", limit=-1, offset=0)
                    time.sleep(1)
                for role in wrong:
                    deploy.api("Container", "get", name=rows[role]["Name"][1:])
        time.sleep(1)
    raise deploy.DeployError("群晖容器登记尚未稳定：" + "、".join(wrong or JOBS) + "。请保留现场，稍后再运行安装命令。")


def finish(driver, kind, project, station, instance, ip, port, prepare, release):
    def docker(*args):
        return deploy.call([*driver, *args], "Docker " + args[0], timeout=25)

    def snapshot():
        return deploy.inventory(project, station, engine=docker, working_dir=working_dir)

    working_dir = prepare["Config"]["Labels"]["com.docker.compose.project.working_dir"]
    with owner.directory(station) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        rows = snapshot()
        need(identity(prepare) == identity(rows["prepare"]) and deploy.site_id(station, project) == instance,
             "站点或准备容器已变化。")
        if release:
            for role, row in rows.items():
                image = deploy.IMAGES[role]
                ref = row["Config"]["Image"]
                needle = release["namespace"] + "/giftledger-" + image + "@" + release["digests"][image]
                need(re.fullmatch(r"(?:(?:docker\.io|127\.0\.0\.1:[0-9]{1,5})/)?" + re.escape(needle), ref),
                     role + " 镜像与本站发行记录不符。")
                image_data = json.loads(docker("image", "inspect", ref))[0]
                need(image_data["Id"] == row["Image"] and
                     any(tag == ref or tag in (needle, "docker.io/" + needle)
                         for tag in image_data.get("RepoDigests") or []),
                     role + " 镜像身份已变化。")
        done = {k for k in JOBS if stopped(rows[k])}
        need(done in (set(), {"initialize"}, set(JOBS)), "任务停止顺序不符，请核对构建。")
        if done == set(JOBS):
            return
        # The GUI may report a successful build just before the first web health probe.
        original = rows
        for attempt in range(31):
            waiting = [k for k in ROLES if k not in done and rows[k]["State"]["Status"] == "running"
                       and rows[k]["State"].get("Health", {}).get("Status") == "starting"]
            if not waiting or attempt == 30:
                break
            need(all(identity(row) == identity(original[k]) for k, row in rows.items()),
                 "等待期间容器已变化，请重新核对网站。")
            if not attempt:
                print("正在等待本站健康检查完成。", flush=True)
            time.sleep(2)
            rows = snapshot()
        validate(rows, original, project, instance, station, done)
        deploy.check_https(station, project, instance, ip, port)
        if kind == "dsm":
            align(rows, done)
        for role in ("initialize", "prepare"):
            if role in done:
                continue
            current = snapshot()
            validate(current, rows, project, instance, station, done)
            if kind == "dsm":
                need(all(deploy.registration_ok(row, k not in done) for k, row in current.items()),
                     "群晖登记发生变化，暂停收尾。")
                deploy.api("Container", "stop", name=current[role]["Name"][1:])
            else:
                need(kind == "ubuntu", "未知主机类型。")
                docker("stop", current[role]["Id"])
            done.add(role)
            validate(snapshot(), rows, project, instance, station, done)
        if kind == "dsm":
            align(rows, done)
        validate(snapshot(), rows, project, instance, station, done)
        print("已核对本站两项任务并正常收尾。数据库、API 和网页保持健康。", flush=True)
