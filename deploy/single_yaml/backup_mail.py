"""Per-site Synology backup mail. DSM owns the SMTP credentials and sender."""
import contextlib
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from email.utils import formatdate
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import time

SSMTP = "/usr/bin/ssmtp"
SYNO_WEBAPI = "/usr/syno/bin/synowebapi"
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LC_ALL": "C"}
SETTINGS = "backup-mail.json"
ENGINE = ".giftledger-backup-state"
QUEUE = "backup-mail-failures"
WEEK = 7 * 86400
YEAR = 365 * 86400
LOCAL = re.compile(r"[A-Za-z0-9][A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{0,63}")
DOMAIN_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def valid_recipient(value):
    if not isinstance(value, str) or len(value) > 254 or value.count("@") != 1:
        return False
    local, domain = value.split("@")
    labels = domain.split(".")
    return bool(LOCAL.fullmatch(local) and ".." not in local and not local.endswith(".")
                and len(labels) > 1 and all(DOMAIN_LABEL.fullmatch(label) for label in labels))


def private_json(host, folder, name):
    info = os.stat(name, dir_fd=folder, follow_symlinks=False)
    host.require(info.st_nlink == 1 and 0 < info.st_size <= 4096, "invalid_backup_mail_file")
    return json.loads(host.read_at(folder, name, info.st_size, expected_uid=0))


def dsm_notification_settings(host, api, method):
    try:
        response = subprocess.run([SYNO_WEBAPI, "--exec", "api=SYNO.Core.Notification." + api,
                                   "method=" + method, "version=1"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, timeout=15, env=ENV)
        result = json.loads(response.stdout)
        if result.get("success") is False and result.get("error", {}).get("code") in (102, 103, 104):
            return None  # This DSM generation does not expose the requested API.
        host.require(response.returncode == 0 and result.get("success") is True and isinstance(result.get("data"), dict),
                     "dsm_recipient_unavailable")
        return result["data"]
    except (AttributeError, OSError, ValueError, TypeError, subprocess.TimeoutExpired) as exc:
        raise host.HostError("dsm_recipient_unavailable") from exc


def unique_dsm_recipient(host):
    settings = dsm_notification_settings(host, "Advance.FilterSettings.Profile", "list")
    if settings is None:
        # Older DSM exposes recipients through Mail.Conf. Only consult its
        # recipient field. Sender and SMTP account addresses are unrelated.
        settings = dsm_notification_settings(host, "Mail.Conf", "get")
        host.require(settings is not None, "dsm_recipient_unavailable")
        addresses = settings.get("mail")
        if isinstance(addresses, str):
            addresses = [addresses]
        host.require(isinstance(addresses, list), "dsm_recipient_unavailable")
    else:
        profiles = settings.get("profiles")
        host.require(isinstance(profiles, list), "dsm_recipient_unavailable")
        addresses = []
        for profile in profiles:
            host.require(isinstance(profile, dict), "dsm_recipient_unavailable")
            if profile.get("target_type") not in ("mail", "email"):
                continue
            target = profile.get("target_config")
            host.require(isinstance(target, dict) and "mail" in target, "dsm_recipient_unavailable")
            addresses.append(target["mail"])
    host.require(bool(addresses) and all(valid_recipient(address) for address in addresses)
                 and len(set(addresses)) == 1, "dsm_recipient_not_unique")
    return addresses[0]


def configure(host, state, cfg, use_dsm_recipient=False):
    if use_dsm_recipient:
        address = unique_dsm_recipient(host)
    else:
        host.require(sys.stdin.isatty() and sys.stderr.isatty(), "interactive_server_administrator_required")
        print("发件人及 SMTP 授权在 DSM 控制面板的通知设置中管理。")
        address = input("本站收件邮箱（一个完整地址，输入 - 关闭）： ").strip()
    host.require(address == "-" or valid_recipient(address), "invalid_backup_mail_recipient")
    host.atomic_file(state / SETTINGS, host.encoded({"project": cfg["project"], "instance": cfg["instance"],
                     "recipient": "" if address == "-" else address}), 0o600)
    print("本站备份邮件已关闭。" if address == "-" else "收件人已保存，可运行 test-backup-mail 发送测试邮件。")


def recipient(host, state, cfg):
    try:
        with host.directories(state) as folder:
            row = private_json(host, folder, SETTINGS)
    except FileNotFoundError:
        return ""
    host.require((row.get("project"), row.get("instance")) == (cfg["project"], cfg["instance"])
                 and (row.get("recipient") == "" or valid_recipient(row.get("recipient"))), "invalid_backup_mail_settings")
    return row["recipient"]


def configured_sender(host):
    try:
        settings = dsm_notification_settings(host, "Mail.Conf", "get")
    except host.HostError as exc:
        raise host.HostError("backup_mail_sender_missing") from exc
    sender = settings.get("sender_mail") if settings else None
    host.require(valid_recipient(sender), "backup_mail_sender_missing")
    return sender


def relay_error(detail):
    # Never return relay-supplied text. Error replies may repeat an address,
    # hostname or authentication information from the NAS.
    value = detail.lower() if isinstance(detail, bytes) else b""
    if re.search(rb"\b(530|534|535|538)\b|authentication failed|authorization failed", value):
        return "backup_mail_auth_failed"
    if b"cannot open" in value and b"conf" in value:
        return "backup_mail_config_missing"
    if b"certificate" in value or b"ssl" in value or b"tls" in value:
        return "backup_mail_tls_failed"
    if b"cannot open" in value or b"connect" in value or b"resolve" in value:
        return "backup_mail_connection_failed"
    if re.search(rb"\b55[0-4]\b|sender rejected|recipient rejected", value):
        return "backup_mail_rejected"
    return "backup_mail_delivery_failed"


def submit(host, cfg, address, key, subject, body):
    # Use one explicit envelope recipient. No shell, recipient options, header
    # extraction, user-controlled headers or project copy of DSM credentials.
    host.require(valid_recipient(address), "invalid_backup_mail_recipient")
    sender = configured_sender(host)
    message = EmailMessage(policy=policy.SMTP.clone(linesep="\n"))
    message["From"] = sender
    message["To"] = address
    message["Date"] = formatdate(localtime=False, usegmt=True)
    token = hashlib.sha256((cfg["instance"] + ":" + key).encode("ascii")).hexdigest()
    message["Message-ID"] = "<" + token + "@giftledger.invalid>"
    message["Subject"] = "往来有礼 · " + cfg["project"] + " · " + subject
    message.set_content(body, charset="utf-8", cte="base64")
    try:
        sent = subprocess.run([SSMTP, "-f", sender, address], input=message.as_bytes(),
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=45,
                              env=ENV)
    except FileNotFoundError as exc:
        raise host.HostError("backup_mail_program_missing") from exc
    except subprocess.TimeoutExpired as exc:
        raise host.HostError("backup_mail_connection_timeout") from exc
    except OSError as exc:
        raise host.HostError("backup_mail_delivery_failed") from exc
    if sent.returncode:
        raise host.HostError(relay_error(sent.stderr))


def private_directory(host, fd):
    entry = os.fstat(fd)
    host.require(entry.st_uid == 0 and stat.S_IMODE(entry.st_mode) == 0o700, "untrusted_backup_mail_queue")


@contextlib.contextmanager
def queue(host, cfg):
    with host.directories(Path(cfg["station"])) as station, contextlib.ExitStack() as opened:
        host.require(host.identity(os.fstat(station)) == cfg["station_inode"], "station_identity_changed")
        parent = station
        for name in (ENGINE, QUEUE):
            try:
                child = opened.enter_context(host.directories(Path(name), parent))
            except FileNotFoundError:
                yield None
                return
            private_directory(host, child)
            parent = child
        yield parent


def notify_failure(project, event_id):
    """Wake the DSM sender for this event only. Delivery never blocks the backup."""
    if not (isinstance(project, str) and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", project)
            and isinstance(event_id, str) and re.fullmatch(r"[0-9a-f]{32}", event_id)):
        return
    root = Path("/root/.giftledger-maintenance") / project
    if not (root / "state" / SETTINGS).is_file():
        return
    try:
        subprocess.Popen(["/usr/bin/python3", "-I", str(root / "maintenance-install.pyz"), "deliver-backup-mail",
                          "--project", project, "--event", event_id], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, env=ENV, start_new_session=True)
    except OSError:
        pass  # The weekly scheduler still owns retries for the durable event.


def deliver_failures(host, cfg, address, event_id=None):
    count = 0
    with queue(host, cfg) as folder, contextlib.ExitStack() as opened:
        if folder is None:
            return count
        sent = None
        candidates = [event_id + ".json"] if event_id else sorted(os.listdir(folder))
        for name in candidates:
            if not name.endswith(".json") or not host.HEX_ID.fullmatch(name[:-5]):
                continue  # A producer may still be staging an atomic write.
            try:
                row = private_json(host, folder, name)
            except FileNotFoundError:
                continue  # A simultaneous weekly delivery already acknowledged the event.
            event = name[:-5]
            host.require((row.get("project"), row.get("instance_id"), row.get("event_id")) ==
                         (cfg["project"], cfg["instance"], event), "invalid_backup_mail_event")
            if sent is None:
                try:
                    os.mkdir("sent", 0o700, dir_fd=folder)
                    os.fsync(folder)
                except FileExistsError:
                    pass
                sent = opened.enter_context(host.directories(Path("sent"), folder))
                private_directory(host, sent)
            try:
                previous = private_json(host, sent, name)
            except FileNotFoundError:
                previous = None
            if previous is not None:
                host.require((previous.get("project"), previous.get("instance_id"), previous.get("event_id")) ==
                             (cfg["project"], cfg["instance"], event), "invalid_backup_mail_event")
                os.unlink(name, dir_fd=folder)
                os.fsync(folder)
                continue
            when = datetime.fromisoformat(row["attempted_at"])
            host.require(when.tzinfo is not None and isinstance(row.get("code"), str) and
                         re.fullmatch(r"[A-Za-z0-9_-]{1,100}", row["code"]), "invalid_backup_mail_event")
            attempt = "." + event + ".attempted"
            if event_id:
                try:
                    marker = os.open(attempt, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=sent)
                except FileExistsError:
                    continue  # Immediate tries are per event; SMTP retries belong to the weekly task.
                os.close(marker)
                os.fsync(sent)
            body = ("本站的一次整站备份失败。即使随后重试成功，本次失败也会通知。\n"
                    "项目：" + cfg["project"] + "\n失败时间：" + when.astimezone().isoformat(timespec="seconds")
                    + "\n原因代码：" + row["code"] + "\n事件编号：" + event + "\n请在内网维护页查看备份回执。")
            submit(host, cfg, address, event, "整站备份失败", body)
            # Move rather than unlink so a resumed backup coordinator cannot
            # accidentally send a second email for the same failure.
            os.rename(name, name, src_dir_fd=folder, dst_dir_fd=sent)
            try:
                os.unlink(attempt, dir_fd=sent)
            except FileNotFoundError:
                pass
            os.fsync(sent)
            os.fsync(folder)
            count += 1
    return count


def deliver_overdue(host, state, cfg, address):
    oldest = host.first_unbacked(cfg)
    now = int(time.time())
    if oldest is None or now - oldest["changed_at"] < YEAR:
        return 0
    path = state / "backup-mail-overdue.json"
    with host.directories(state) as folder:
        try:
            last = private_json(host, folder, path.name)
        except FileNotFoundError:
            last = {}
    change = "%s:%d" % (oldest["stream_id"], oldest["id"])
    if last.get("change") == change and now - last["sent_at"] < WEEK:
        return 0
    # One stable message ID per reminder, also if the host lost power after
    # SMTP acceptance and before the local delivery receipt was committed.
    key = "overdue:%s:%s" % (change, last.get("sent_at", 0))
    first = datetime.fromtimestamp(oldest["changed_at"], timezone.utc).astimezone().isoformat(timespec="seconds")
    body = ("本站有账目变动已满 365 天仍未被成功的整站备份覆盖。\n项目：" + cfg["project"]
            + "\n最早未备份变动：" + first + "\n请从内网维护页完成整站备份，并核对解密核验结果。")
    submit(host, cfg, address, key, "请备份账目", body)
    host.atomic_file(path, host.encoded({"change": change, "sent_at": now}), 0o600)
    return 1


def deliver(host, state, cfg, event_id=None):
    host.require(event_id is None or (isinstance(event_id, str) and host.HEX_ID.fullmatch(event_id)),
                 "invalid_backup_mail_event")
    address = recipient(host, state, cfg)
    if not address and event_id:
        return 0
    host.require(address, "backup_mail_not_configured")
    fd = os.open(str(state / "backup-mail.lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b") as lock:
        info = os.fstat(lock.fileno())
        host.require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == 0
                     and stat.S_IMODE(info.st_mode) == 0o600, "invalid_backup_mail_file")
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            count = deliver_failures(host, cfg, address, event_id)
            if event_id is None:
                count += deliver_overdue(host, state, cfg, address)
                print("本站备份提醒检查完成，已向邮件服务提交 %d 封。" % count)
        except host.HostError as exc:
            # Immediate delivery runs without a terminal. Retain only a symbolic
            # local diagnosis; the relay response can contain email addresses.
            code = str(exc)
            if re.fullmatch(r"backup_mail_[a-z_]{1,40}", code):
                host.atomic_file(state / "backup-mail-last-error.json", host.encoded({
                    "event_id": event_id, "at": int(time.time()), "code": code}), 0o600)
            raise
    return 0


def test_delivery(host, state, cfg):
    address = recipient(host, state, cfg)
    host.require(address, "backup_mail_not_configured")
    submit(host, cfg, address, "test:" + secrets.token_hex(16), "备份提醒测试邮件",
           "本站备份提醒发信测试。收到这封邮件表示此收件地址可用。\n项目：" + cfg["project"])
    print("邮件服务已接受本站测试邮件，请在收件箱核对。")
