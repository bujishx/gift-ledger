"""Single-file DSM deployment. The release guide pins this program independently.

Only the published four values may vary. No executable input is taken from a
project, station guide, .env file or network response. Requires Python 3.8+.
"""
import fcntl
import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import stat
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

CM = Path("/var/packages/ContainerManager")
MAINTENANCE = Path("/root/.giftledger-maintenance")
DOCKER = str(CM / "target/usr/bin/docker")
DSM = "/usr/syno/bin/synowebapi"
PYTHON = "/usr/bin/python3"
ENV = {"PATH": str(Path(DOCKER).parent) + ":/usr/syno/bin:/usr/bin:/bin:/usr/sbin:/sbin",
       "HOME": "/root", "LANG": "C.UTF-8", "DOCKER_HOST": "unix:///var/run/docker.sock"}
ROLES = ("prepare", "db", "initialize", "api", "web")
JOBS = ("prepare", "initialize")
IMAGES = {"prepare": "backup", "db": "db", "initialize": "installer", "api": "api", "web": "web"}
SETTINGS = re.compile(r'^(  site_(name|ip|port|url): +&\w+ +")([^"\n]*)"$', re.MULTILINE)
MARK = b"\n# giftledger-dsm-v1\n"
ID = re.compile("[a-f0-9]{64}")
STABLE = {"idle", "succeeded", "failed", "expired", "cancelled"}


class DeployError(Exception):
    pass


def need(ok, message):
    if not ok:
        raise DeployError(message)


def read(path, limit=131072):
    need(path.resolve() == path, "文件路径含链接，请核对站点目录。")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as h:
        st = os.fstat(fd)
        need(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_size <= limit,
             "文件类型或大小不符。")
        data = h.read(limit + 1)
        need(len(data) == st.st_size, "文件正在变化。")
        return data


def sha(data):
    return hashlib.sha256(data).hexdigest()


def setting_values(data, template_hash):
    text = data.split(MARK, 1)[0].decode("utf-8")
    pairs = [(m[2], m[3]) for m in SETTINGS.finditer(text)]
    masked = SETTINGS.sub(lambda m: m[1] + '"', text)
    need([k for k, _ in pairs] == ["name", "ip", "port", "url"] and sha(masked.encode()) == template_hash,
         "YAML 与本版不符。请只改四项引号内的值。")
    name, ip, port, url = (v for k, v in pairs)
    need(re.fullmatch("[a-z0-9][a-z0-9_-]{0,62}", name), "项目名无效。")
    addr = ipaddress.IPv4Address(ip)
    need(str(addr) == ip and not (addr.is_loopback or addr.is_multicast or addr.is_unspecified)
         and re.fullmatch("[1-9][0-9]{0,4}", port) and int(port) <= 65535, "内网地址或端口无效。")
    if url:
        need(re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[1-9][0-9]{0,4})?", url)
             and urlsplit(url).hostname and (urlsplit(url).port or 443) <= 65535, "请核对外网 HTTPS 地址。")
    return name, ip, port, url


def call(args, label, timeout=60, cwd="/"):
    try:
        proc = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              cwd=cwd, env=ENV, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        raise DeployError(label + "超时。操作可能仍在进行，请先核对项目状态。") from None
    need(not proc.returncode, label + "失败，退出码 " + str(proc.returncode) + "。请核对该项目的日志。")
    return proc.stdout.decode("utf-8").strip()


def docker(*args, **kw):
    return call([DOCKER, "--host", ENV["DOCKER_HOST"], *args], "Docker " + args[0], **kw)


def api(kind, method, **params):
    label = "DSM " + kind + "." + method
    raw = call([DSM, "--exec", "api=SYNO.Docker." + kind, "version=1", "method=" + method,
                *(k + "=" + json.dumps(v, ensure_ascii=True) for k, v in params.items())],
               label, timeout=900 if method == "build" else 120)
    result = json.loads(raw[raw.index("{"):])
    code = (result.get("error") or {}).get("code")
    need(result.get("success") is True, label + " 失败" + ("，错误码 " + str(code) if type(code) is int else "")
         + "。请保留现场，在群晖核对项目和构建记录。")
    return result.get("data")


def image_ids(refs):
    result = {}
    for role, ref in refs.items():
        try:
            info = json.loads(docker("image", "inspect", ref))[0]
        except DeployError:
            docker("pull", "--platform", "linux/amd64", ref, timeout=900)
            info = json.loads(docker("image", "inspect", ref))[0]
        need(info["Os"] == "linux" and info["Architecture"] == "amd64"
             and re.fullmatch("sha256:[a-f0-9]{64}", info["Id"]), "镜像平台不匹配。")
        result[role] = info["Id"]
    return result


def registration(name):
    path = (CM / "etc").resolve() / (name + ".config")
    try:
        obj = json.loads(read(path))
        return obj["id"], obj["enabled"]
    except (FileNotFoundError, KeyError, ValueError):
        return None, None


def registered(rows, enabled):
    return all(registration_ok(row, enabled) for row in rows.values())


def registration_ok(row, enabled):
    cid, flag = registration(row["Name"][1:])
    return cid == row["Id"] and flag is enabled


def bind(rows, enabled):
    for row in rows.values():
        api("Container", "get", name=row["Name"][1:])
    for n in range(3):
        if registered(rows, enabled):
            return
        if n < 2:
            # A cached same-name entry can still point at the replaced ID.
            api("Container", "list", type="all", limit=-1, offset=0)
            time.sleep(1)
    missing = [k for k, row in rows.items() if not registration_ok(row, enabled)]
    raise DeployError("无法确认群晖登记的容器 ID 和启用状态：" + "、".join(missing) + "。请保留现场并检查项目。")


def verify_volumes(project, rows, engine):
    mounts = [(role, m) for role, row in rows.items() for m in row["Mounts"] if m["Type"] == "volume"]
    name = project + "_mysql_socket"
    need(sorted((k, m["Destination"]) for k, m in mounts) ==
         [("db", "/var/run/mysqld"), ("initialize", "/work/mysql"), ("prepare", "/work/mysql")]
         and all(m["Name"] == name for _, m in mounts), "数据库套接字卷归属不符。")
    volume = json.loads(engine("volume", "inspect", name))[0]
    labels = volume["Labels"]
    need(volume["Name"] == name and volume["Driver"] == "local" and not volume.get("Options")
         and labels["com.docker.compose.project"] == project
         and labels["com.docker.compose.volume"] == "mysql_socket", "数据库套接字卷登记不符。")


def inventory(project, station, pins=None, *, engine=None, working_dir=None):
    engine = engine or docker
    ids = engine("ps", "-aq", "--no-trunc", "--filter", "label=com.docker.compose.project=" + project).split()
    need(len(ids) == len(ROLES) and all(ID.fullmatch(x) for x in ids), "项目容器缺失、重复或有额外任务。")
    rows = {}
    for row in json.loads(engine("inspect", "--type", "container", *ids)):
        labels = row["Config"]["Labels"]
        role = labels["com.docker.compose.service"]
        need(role in ROLES and role not in rows and row["Id"] in ids
             and labels["com.docker.compose.project"] == project
             and labels["com.docker.compose.oneoff"] == "False"
             and labels["com.docker.compose.project.working_dir"] == (working_dir or str(station))
             and row["Name"] == "/" + project + "-" + role + "-1", "项目、容器或目录归属不符。")
        for mount in row["Mounts"]:
            if mount["Type"] == "bind":
                src = Path(mount["Source"])
                need(src.resolve() == src and (src == station or station in src.parents), "挂载超出本站目录。")
        if pins:
            need(row["Image"] == pins[IMAGES[role]], role + " 镜像与本版不符。")
        rows[role] = row
    need(set(rows) == set(ROLES) and rows["prepare"]["HostConfig"]["ReadonlyRootfs"]
         and all(m["Destination"] in {"/station", "/work/mysql"} or
                 (m["Type"] == "tmpfs" and m["Destination"] in {"/tmp", "/var/lib/mysql"})
                 for m in rows["prepare"]["Mounts"])
         and any(m["Destination"] == "/station" and m["Source"] == str(station)
                 for m in rows["prepare"]["Mounts"])
         and any(m["Destination"] == "/var/lib/mysql" and m["Source"] == str(station / "data/mysql_data")
                 for m in rows["db"]["Mounts"]), "准备容器或数据库挂载不符。")
    verify_volumes(project, rows, engine)
    return rows


def identities(rows):
    return {k: v["Id"] for k, v in rows.items()}


def wait_job(row):
    return "GIFTLEDGER_JOB_WAIT=1" in row.get("Config", {}).get("Env", [])


def started(row):
    stamp = row["State"]["StartedAt"]
    need(stamp.endswith("Z") and not stamp.startswith("0001-"), "容器启动时间无效。")
    date, _, fraction = stamp[:-1].partition(".")
    return int(datetime.fromisoformat(date + "+00:00").timestamp()) * 10**9 + int(fraction.ljust(9, "0"))


def proof(row, role, project=None, instance=None):
    health = row["State"]["Health"]
    log = health.get("Log") or []
    need(health["Status"] == "healthy" and log and log[-1]["ExitCode"] == 0,
         role + " 缺少本次成功回执。")
    try:
        name, site, sid, container, when = json.loads(log[-1]["Output"])
    except (TypeError, ValueError, KeyError):
        raise DeployError(role + " 成功回执无法核实。") from None
    need(name == role and site == row["Config"]["Labels"]["com.docker.compose.project"]
         and (project is None or site == project) and (instance is None or instance == sid)
         and container == row["Id"][:12] and type(when) is int and started(row) <= when <= time.time_ns(),
         role + " 回执不属于本站本次启动。")
    return when


def phase(rows, before):
    pending = []
    for name in ROLES:
        rec = rows[name]
        need(rec["Id"] == before[name]["Id"], name + " 在构建时被替换，无法核实。")
        state = rec["State"]
        need(not state["OOMKilled"], name + " 被内存不足终止。")
        need(state["StartedAt"] != before[name]["State"]["StartedAt"]
             and not state["StartedAt"].startswith("0001-"), name + " 没有本轮执行记录，无法核实。")
        if name in JOBS and not wait_job(rec):
            need(state["Status"] == "exited" and state["ExitCode"] == 0 and rec["RestartCount"] == 0,
                 name + " 未成功完成，退出码 " + str(state["ExitCode"]) + "。请查容器日志。")
            need(not state["FinishedAt"].startswith("0001-"), name + " 没有完成记录，无法核实。")
        else:
            need(state["Status"] == "running" and rec["RestartCount"] == 0, name + " 未正常持续运行。")
            if state.get("Health", {}).get("Status") != "healthy":
                pending.append(name)
    if any(wait_job(rows[k]) for k in JOBS):
        need(all(wait_job(rows[k]) for k in JOBS), "两项任务的版本不一致。")
        if not pending:
            need(proof(rows["prepare"], "prepare") <= started(rows["db"]) <= started(rows["initialize"])
                 and proof(rows["initialize"], "initialize") <= started(rows["api"]) <= started(rows["web"]),
                 "无法核对本次任务完成时间与服务启动顺序。")
        return pending
    def stamp(role, field="StartedAt"):
        return datetime.fromisoformat(rows[role]["State"][field].split(".")[0].rstrip("Z"))
    need(stamp("prepare") <= stamp("prepare", "FinishedAt") <= stamp("db") <= stamp("initialize")
         <= stamp("initialize", "FinishedAt") <= stamp("api") <= stamp("web"),
         "无法确认本轮准备、数据库、初始化、API 和网页的启动顺序。")
    return pending


def site_id(station, project):
    row = json.loads(read(station / "data/root_config/site/control/identity.json"))
    instance = row["instance_id"]
    need(row["project"] == project and str(UUID(instance)) == instance, "站点实例与项目不符。")
    return instance


def verify_bundle(bundle, row):
    bid = row["bundle_id"]
    body = read(bundle / "BUNDLE.json")
    manifest = json.loads(body)
    cipher = "backup-" + bid + ".glgui.age"
    hashes = manifest["files"]
    need(isinstance(hashes, dict) and set(hashes) == {cipher, "backup.json", "verify.json"}
         and manifest["backup_operation_id"] == bid
         and all(manifest[k] == row[k] for k in ("project", "instance_id", "server_uuid")),
         "备份清单与本站回执不符。")
    for file, expected in hashes.items():
        path = bundle / file
        value = hashlib.sha256()
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            st = os.fstat(fd)
            need(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_size > 0, "备份文件异常。")
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                value.update(block)
        need(value.hexdigest() == expected, "备份文件摘要不符，请核对原备份。")
    hashes = {**hashes, "BUNDLE.json": sha(body)}
    sums = "".join(v + "  " + k + "\n" for k, v in sorted(hashes.items()))
    need(read(bundle / "SHA256SUMS") == sums.encode("ascii"), "备份校验表不符。")


def receipt(station, project, instance):
    base = station / ".giftledger-backup-state"
    row = json.loads(read(base / "last-result.json"))
    bid = row["bundle_id"]
    need(row["project"] == project and row["instance_id"] == instance
         and re.fullmatch("[a-f0-9]{32}", bid) and row["local_verified"] is True
         and row["success"] is True and row["services_restored"] is True
         and row["private_cleanup_pending"] is False, "需要本站成功、已实际解密核验的备份。")
    bundle = station / "backups/artifacts" / bid
    need(bundle.resolve() == bundle and bundle.is_dir() and len(list(bundle.iterdir())) == 5
         and all(x.is_file() and not x.is_symlink() and x.stat().st_size for x in bundle.iterdir()),
         "请核对本站最新备份的五个文件。")
    verify_bundle(bundle, row)
    finished = False
    for f in (base / "runs").iterdir():
        run = json.loads(read(f / "run.json", 2097152))
        need((run["project"], run["instance_id"], run["session_id"]) == (project, instance, f.name)
             and run["stage"] in ("finished", "preflight-failed") and not run.get("private_cleanup_pending"),
             "有未收尾的备份，请先核对。")
        if f.name == row["session_id"]:
            finished = run["stage"] == "finished" and run["bundle_id"] == bid
    need(finished, "最新备份缺少对应的完成记录。")
    for name, done in (("restore.json", ("completed", "rejected")), ("certificate.json", ("completed", "rolled-back")),
                       ("key-change.json", ("completed", "cancelled"))):
        f = base / name
        if f.exists():
            need(json.loads(read(f, 2097152))["stage"] in done, "有恢复、证书或钥匙任务未收尾。")
    return bid


def idle(station, project, origin, instance, installed):
    queue = station / ".giftledger-maintenance/requests"
    need(queue.resolve() == queue and not any(queue.iterdir()), "有维护请求排队，请先处理原任务。")
    record = json.loads(read(installed / "installation.json"))
    st = station.stat()
    need(record["station_inode"] == [st.st_dev, st.st_ino] and record["platform"] == "dsm"
         and (record["project"], record["instance"], record["station"], record["origin"]) ==
         (project, instance, str(station), origin), "原站维护绑定与当前目录、实例或网址不一致。")
    helper = installed / "maintenance-install.pyz"
    need(helper.lstat().st_uid == 0 and not helper.lstat().st_mode & 0o022
         and sha(read(helper, 33554432)) == record["installer_sha256"], "原维护程序校验失败。")
    status = json.loads(call([PYTHON, "-IB", str(helper), "status", "--project", project], "核对原维护任务"))
    need(status.get("worker_listening") is True, "原站维护服务未运行，请先按原版维护说明检查。")
    need(status["project"] == project and status["instance_id"] == instance and status["origin"] == origin
         and not status.get("queue_requires_review") and not status.get("pending_backup")
         and all(status[k]["state"] in STABLE for k in ("backup", "enrollment", "restore") if k in status),
         "有未完成的维护任务，请在维护页核对。")


def project_record(project, share):
    hits = []
    registry = (CM / "etc/projects").resolve(strict=True)
    for p in registry.iterdir():
        if not p.name.endswith(".config.json"):
            continue
        r = json.loads(read(p, 2097152))
        if r.get("name") == project or r.get("share_path") == share:
            hits.append(r)
    if not hits:
        return None
    r = hits[0]
    need(len(hits) == 1 and r["name"] == project and r["share_path"] == share
         and str(UUID(r["id"])) == r["id"] and not r["is_package"] and not r["enable_service_portal"],
         "已有同名项目或目录被占用，请核对群晖项目。")
    return r["id"]


def check_files(station, data):
    need(station.resolve() == station and read(station / "docker-compose.yml") == data, "YAML 在操作期间发生变化。")
    for f in station.iterdir():
        need(not f.is_symlink(), "站点根目录含链接，请核实。")
        if f.name != "docker-compose.yml":
            need(not re.fullmatch(r"(?:docker-)?compose(?:\.override)?\.ya?ml", f.name, re.IGNORECASE),
                 "同目录有其他 Compose 配置。")
    if (station / ".env").exists():
        for line in read(station / ".env", 16384).decode().splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            need(re.fullmatch(r"(?:GIFTLEDGER_REVERSE_PROXY_(?:IP|KEY)|GIFT_LEDGER_REGISTRATION_ENABLED)=[a-zA-Z0-9._:/+=-]*",
                              line), "请核实 .env，自动流程只接受反向代理和注册设置。")


def confirm_upgrade(project, instance, backup):
    prompt = ("已有站点 " + project + " · 实例 " + instance[:8] + " · 备份 " + backup[:8] +
              "。确认已离机保存、原钥匙可用且备份后未再记账。升级将短暂停站，输入项目名继续，回车取消：")
    need(input(prompt) == project, "已取消，未停止项目。")


def build(project, station, pid, pins, before):
    try:
        api("Project", "build", id=pid)
    except DeployError as original:
        # On failure only collect evidence. A second build could replay a migration.
        try:
            rows = inventory(project, station, pins)
        except (DeployError, OSError, KeyError, TypeError, ValueError):
            raise original from None
        for role in JOBS:
            state = rows[role]["State"]
            if (rows[role]["Id"] == before[role]["Id"]
                    and state["StartedAt"] != before[role]["State"]["StartedAt"]
                    and state["Status"] == "exited" and (state["ExitCode"] or state["OOMKilled"])):
                why = "内存不足" if state["OOMKilled"] else "退出码 " + str(state["ExitCode"])
                raise DeployError(role + " 本次执行失败，" + why + "。请查看该容器的日志，保留原站资料。") from None
        raise
    for _ in range(90):
        rows = inventory(project, station, pins)
        pending = phase(rows, before)
        if not pending:
            return rows
        time.sleep(2)
    raise DeployError("未能确认服务健康：" + "、".join(pending) + "。请查相应容器的健康检查记录。")


def check_https(station, project, instance, ip, port):
    identity = json.loads(read(station / "data/root_config/site/control/identity.json"))
    tls = identity["tls"]
    need(identity["project"] == project and identity["instance_id"] == instance and tls["host"] == ip,
         "站点实例或证书地址不一致。")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    if "profile" in tls or "root_sha256" in tls:
        ca = read(station / "data" / (project + "-" + instance[:8] + "-本站根证书.cer"))
        need(tls["root_sha256"] == sha(ca), "本站根证书与记录不一致。")
        ctx.load_verify_locations(cadata=ca)
    else:
        # Early sites pinned their public PEM certificate instead of a site CA.
        cert = read(station / "data/本站公开证书.crt")
        need(tls["certificate_sha256"] == sha(cert), "本站公开证书与记录不一致。")
        ctx.load_verify_locations(cadata=cert.decode("ascii"))
    conn = http.client.HTTPSConnection(ip, int(port), timeout=10, context=ctx)
    try:
        conn.request("GET", "/maintenance")
        need(conn.getresponse().status == 200, "内网 HTTPS 维护页未通过检查。")
    except (OSError, http.client.HTTPException):
        raise DeployError("内网 HTTPS 维护页无法核实。请检查网址、证书及网页服务。") from None
    finally:
        conn.close()


def install(station, project, origin, instance, cid):
    # Source is the verified digest-pinned prepare container, ready for finalization.
    with tempfile.TemporaryDirectory(prefix="giftledger-deploy-", dir="/tmp") as folder:
        helper = Path(folder) / "maintenance-install.pyz"
        docker("cp", cid + ":/opt/gift-ledger-install/maintenance-install.pyz", str(helper))
        need(helper.is_file() and not helper.is_symlink() and helper.stat().st_uid == 0,
             "无法取得同版维护程序。")
        os.chmod(helper, 0o400)
        started = time.time()
        call([PYTHON, "-I", str(helper), "install", "--project", project, "--instance", instance,
              "--origin", origin, "--station", str(station)], "安装维护服务", timeout=240)
    for _ in range(75):
        try:
            value = json.loads(read(station / ".giftledger-maintenance/status/overview.json"))
            stamp = datetime.fromisoformat(value["sampled_at"].replace("Z", "+00:00"))
            if (value.get("instance") == instance and value.get("project") == project
                    and stamp.tzinfo and started - 1 <= stamp.timestamp() <= time.time() + 1):
                return
        except FileNotFoundError:
            pass
        time.sleep(1)
    raise DeployError("网站已启动，尚未取得新维护采样。请查看维护页和《本站维护说明》，不要重复建站。")


def protected_root(installed, volume, project):
    protected = installed.resolve(strict=True)
    need(protected in (installed, volume / "@giftledger-maintenance" / project)
         and protected.stat().st_uid == 0 and not protected.stat().st_mode & 0o077,
         "原站维护目录不可信。")
    return protected


def deploy(station, data, settings, refs):
    project, ip, port, url = settings
    origin = "https://" + ip + ("" if port == "443" else ":" + port)
    # DSM Python 3.8 does not support negative indexing on Path.parents.
    volume = Path("/") / station.parts[1]
    share = "/" + str(station.relative_to(volume))
    check_files(station, data)
    pid = project_record(project, share)
    installed = MAINTENANCE / project
    previous = None
    if pid:
        previous = site_id(station, project)
        protected = protected_root(installed, volume, project)
        idle(station, project, origin, previous, protected)
        backup = receipt(station, project, previous)
        old = inventory(project, station)
        need(all(old[k]["State"]["Status"] == "running" and
                 old[k]["State"].get("Health", {}).get("Status") == "healthy" for k in ("db", "api", "web"))
             and all(old[k]["State"]["Status"] == "exited" and old[k]["State"]["ExitCode"] == 0
                     and not old[k]["State"]["OOMKilled"] for k in JOBS),
             "原站状态未通过核对，请先检查已有站点。")
        web = dict(line.split("=", 1) for line in old["web"]["Config"]["Env"] if "=" in line)
        need(web.get("GIFT_LEDGER_REVERSE_PROXY_ORIGIN", "") == url
             and web.get("GIFTLEDGER_SITE_IP") == ip and web.get("GIFTLEDGER_HTTPS_PORT") == port,
             "原站内网或外网地址不一致。")
        check_https(station, project, previous, ip, port)
        confirm_upgrade(project, previous, backup)
    else:
        need({p.name for p in station.iterdir()} <= {"docker-compose.yml", ".env", "@eaDir", ".DS_Store"}
             and not os.path.lexists(installed)
             and not os.path.lexists(volume / "@giftledger-maintenance" / project),
             "首次建站需要专用空目录，发现原站资料，请勿覆盖。")
        label = "label=com.docker.compose.project=" + project
        need(not docker("ps", "-aq", "--filter", label)
             and not docker("ps", "-aq", "--filter", "name=^/" + project + "-")
             and not docker("volume", "ls", "-q", "--filter", "name=^" + project + "_")
             and not docker("network", "ls", "-q", "--filter", "name=^" + project + "_"),
             "发现已有同名容器、卷或网络。")
        with socket.socket() as sock:
            sock.bind((ip, int(port)))
    help_text = docker("compose", "create", "--help")
    need("--no-build" in help_text and "--pull" in help_text, "本机 Compose 不支持预创建容器，请核对套件版本。")
    print("正在核对五个镜像，首次下载可能需要几分钟。", flush=True)
    pins = image_ids(refs)
    compose = ("compose", "--project-directory", str(station), "-p", project,
               "-f", str(station / "docker-compose.yml"))
    check_files(station, data)
    resolved = json.loads(docker(*compose, "config", "--format", "json", cwd=station))
    need(resolved["name"] == project and set(resolved["services"]) == set(ROLES)
         and all(resolved["services"][role]["image"] == refs[IMAGES[role]] for role in ROLES),
         "Compose 项目名、服务或镜像不匹配。")
    need(project_record(project, share) == pid, "项目登记已变化。")
    content = data.decode("utf-8")
    info = api("Project", "get_share_info", path=share)
    need(info and info.get("is_docker_compose_yml_exist") and info.get("content", "").strip() == content.strip(),
         "群晖共享目录中的 YAML 与本次文件不一致。请核对存储卷和项目目录。")
    if pid:
        idle(station, project, origin, previous, protected)
        need(receipt(station, project, previous) == backup and
             identities(inventory(project, station)) == identities(old), "原站容器或备份已变化。")
        check_files(station, data)
        print("开始停止并升级本站。若中断，请保留原站目录和原备份。", flush=True)
        api("Project", "stop", id=pid)
        idle(station, project, origin, previous, protected)
        stopped = inventory(project, station)
        need(identities(stopped) == identities(old) and all(v["State"]["Status"] == "exited" for v in stopped.values()),
             "项目尚未完全停止或容器已变化。")
        check_files(station, data)
        api("Project", "update", id=pid, content=content)
    else:
        result = api("Project", "create", name=project, share_path=share, content=content,
                     enable_service_portal=False, service_portal_name="", service_portal_port=0,
                     service_portal_protocol="")
        pid = result["id"]
    need(pid and project_record(project, share) == pid, "未确认群晖项目登记。")
    check_files(station, data)
    docker(*compose, "create", "--no-build", "--pull", "never", timeout=240, cwd=station)
    before = inventory(project, station, pins)
    for k, row in before.items():
        retained = previous and old[k]["Id"] == row["Id"]
        need(row["State"]["Status"] == ("exited" if retained else "created"), k + " 启动前状态不符。")
    bind(before, False)
    check_files(station, data)
    need(project_record(project, share) == pid and identities(inventory(project, station, pins)) == identities(before)
         and registered(before, False), "启动前容器或登记发生变化。")
    print("容器登记已核对。正在构建并等待网站就绪。", flush=True)
    rows = build(project, station, pid, pins, before)
    if not wait_job(rows["prepare"]):
        bind(rows, True)
    instance = site_id(station, project)
    need(not previous or previous == instance, "升级前后实例不一致，已停止后续步骤。")
    check_https(station, project, instance, ip, port)
    print("准备、初始化、三项服务健康和 HTTPS 已通过。正在核对维护服务。", flush=True)
    install(station, project, origin, instance, rows["prepare"]["Id"])
    print("升级完成" if previous else "建站完成", project, instance[:8], origin + "/maintenance")
    print("请核对账目，并按新版《本站维护说明》设置或更新群晖开机与巡检任务。")


def main(path, data, template_hash, refs):
    try:
        need(os.geteuid() == 0 and Path(DOCKER).is_file() and Path(DSM).is_file(), "请在群晖使用 sudo -i。")
        station = path.parent
        need(path.name == "docker-compose.yml" and path.is_absolute() and path.resolve() == path
             and re.fullmatch(r"/volume[1-9][0-9]*/[^/@.][^/]*(?:/[^/.][^/]*)+", str(station))
             and str(station).isprintable(), "请填写群晖共享文件夹内本站专用目录的完整路径。")
        settings = setting_values(data, template_hash)
        lock = "/run/giftledger-deploy-" + settings[0] + ".lock"
        with os.fdopen(os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "rb+") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            deploy(station, data, settings, refs)
    except DeployError as exc:
        raise SystemExit("未完成：" + str(exc)) from None
    except (OSError, ValueError, KeyError, TypeError, IndexError, EOFError, http.client.HTTPException) as exc:
        raise SystemExit("未完成。请核对目录、权限、端口、证书及项目状态，保留原站资料。诊断类别 " +
                         type(exc).__name__) from None
