"""Release and offline guides use the same bytes. Destructive examples run only with a mock Docker."""
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SITE = ROOT / "deploy/single_yaml"
sys.path.insert(0, str(SITE))
import station_guides

PROJECT = "family-check"
INSTANCE = "12341234-4444-4444-9444-123412341234"


def blocks(text):
    return re.findall(r"^\(\n.*?^\)$", text, flags=re.MULTILINE | re.DOTALL)


class Guides(unittest.TestCase):
    def test_retirement_preserves_tags_and_explains_platform_checks(self):
        docs = station_guides.documents(PROJECT, "https://192.0.2.10:18443/", INSTANCE)
        text = docs[f"{PROJECT}-{INSTANCE[:8]}-如何彻底删除本站.txt"].decode()
        before, removal = text.split("2　停止和删除项目　只选一个平台")
        self.assertIn("不要提前粘贴多行 y", before)
        inventory = "docker image ls -a --no-trunc --digests"
        self.assertIn(inventory, before)
        self.assertLess(removal.index(inventory), removal.index("docker image tag "))
        self.assertLess(removal.index("标签未被占用"), removal.index("docker image tag "))
        self.assertIn("不要覆盖已有标签", removal)
        self.assertIn("若只删了链接", removal)
        checks = removal.split("4　删除后复查　无需原容器或维护程序")[1]
        self.assertIn("刷新列表，稍等后再查", checks)
        self.assertIn("不手动删套件文件", checks)
        self.assertIn("0 unit files listed.", checks)
        self.assertIn("退出码为 1", checks)
        self.assertIn("权限或连接错误", checks)
        self.assertIn("\nsystemctl list-unit-files\n", checks)

    def test_docs_in_zipimport_and_on_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            package = Path(tmp) / "guides.pyz"
            with zipfile.ZipFile(package, "x") as archive:
                for name in ("station_guides.py", "owner_guide.py", station_guides.NETWORK_GUIDE):
                    archive.write(SITE / name, name)
                archive.writestr("__main__.py", (
                    "import sys; from station_guides import documents\n"
                    f"docs=documents('{PROJECT}', 'https://192.0.2.10:8443', '{INSTANCE}')\n"
                    "sys.stdout.buffer.write(docs['安装前检查端口与网络.txt'])\n"))
            raw = subprocess.check_output([sys.executable, "-I", str(package)])
            self.assertEqual(raw, (SITE / station_guides.NETWORK_GUIDE).read_bytes())
            for command in blocks(raw.decode()):
                subprocess.run(["/bin/sh", "-n"], input=command, text=True, check=True)

    def test_port_listing_checks_stopped_containers_and_host_tcp(self):
        command = blocks((SITE / station_guides.NETWORK_GUIDE).read_text())[0]
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            driver = folder / "docker"
            driver.write_text("""#!/bin/sh
[ "$1" = --host ] && [ "$2" = unix:///var/run/docker.sock ] || exit 2
shift 2
case "$*" in
    'ps -aq') printf 'a\\nb\\n' ;;
    inspect*' a') echo 'family running 192.0.2.1 8443 -> 443/tcp' ;;
    inspect*' b') echo 'family2 exited 0.0.0.0 8444 -> 443/tcp' ;;
    *) exit 2 ;;
esac
""")
            driver.chmod(0o755)
            ss = folder / "ss"
            ss.write_text("#!/bin/sh\n[ \"$1\" = -lnt ] && echo 'LISTEN 0 128 0.0.0.0:22'\n")
            ss.chmod(0o755)
            command = command.replace("d=" + station_guides.owner_guide.DSM_DOCKER, "d=" + shlex.quote(str(driver)))
            env = dict(os.environ, PATH=str(folder) + os.pathsep + os.environ["PATH"])
            found = subprocess.check_output(["/bin/sh", "-c", command], env=env, text=True)
            self.assertIn("0.0.0.0:22", found)
            self.assertIn("running 192.0.2.1 8443", found)
            self.assertIn("exited 0.0.0.0 8444", found)

    def test_retire_command_binds_the_instance_and_preserves_other_projects(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            station = base / "path with space and '"
            control = station / "data/root_config/site/control"
            control.mkdir(parents=True)
            config = station / "docker-compose.yml"
            config.touch()
            log = base / "docker.log"
            driver = base / "docker"
            driver.write_text("""#!/bin/sh
case "$1" in
  ps) echo f00ba4 ;;
  inspect)
    case "$3" in
      *working_dir*) echo "$STATION" ;;
      *config_files*) echo "$CONFIG" ;;
      *) echo "$STATION" ;;
    esac ;;
  compose) printf '%s\\n' "$@" > "$LOG" ;;
  *) exit 2 ;;
esac
""")
            driver.chmod(0o755)
            notes = station_guides.documents(PROJECT, "https://192.0.2.10:8443/", INSTANCE,
                                             project_dir=station, site_dir=station, config_file=config)
            self.assertEqual(set(notes), {"family-check-12341234-如何彻底删除本站.txt", station_guides.NETWORK_GUIDE})
            contents = notes["family-check-12341234-如何彻底删除本站.txt"].decode()
            self.assertIn(str(station), contents)
            commands = blocks(contents)
            self.assertGreaterEqual(len(commands), 4)
            self.assertNotIn("down --volumes", contents)
            self.assertNotIn("retire_check.py", contents)
            self.assertNotIn("docker cp ", contents)
            self.assertNotRegex(contents, r"(?m)^\s*(?:\S*/)?(?:python\d*|pip|curl|wget|jq)\b")
            for unsafe in ("docker system prune", "volume prune", "rm -rf", "kill -9", ".pyz ", "volume rm -f"):
                self.assertNotIn(unsafe, contents)
            self.assertEqual(len(station_guides.ubuntu_units(PROJECT)), 8)
            for unit in station_guides.ubuntu_units(PROJECT):
                self.assertIn("/etc/systemd/system/" + unit, contents)
            self.assertIn(f"/etc/giftledger-maintenance/{PROJECT}", contents)
            self.assertIn(f"/run/giftledger-deploy-{PROJECT}.lock", contents)
            self.assertIn("仍有遗留", contents)
            self.assertIn("未核实", contents)
            for command in commands:
                subprocess.run(["/bin/sh", "-n"], input=command, text=True, check=True)
            down = next(x for x in commands if "--profile maintenance down" in x)
            down = down.replace("d=" + station_guides.owner_guide.DSM_DOCKER, "d=" + shlex.quote(str(driver)))
            down = down.replace('"$(id -u)"', '"0"')
            env = dict(os.environ, STATION=str(station), CONFIG=str(config), LOG=str(log))

            def run(identity, answer):
                (control / "identity.json").write_text(json.dumps({"project": PROJECT, "instance_id": identity}))
                return subprocess.run(["/bin/sh", "-c", down], input=answer + "\n", text=True, check=False,
                                      env=env, capture_output=True)

            self.assertNotEqual(run("recreated-site", PROJECT).returncode, 0)
            self.assertFalse(log.exists())
            self.assertNotEqual(run(INSTANCE, "other-project").returncode, 0)
            self.assertFalse(log.exists())
            queue = station / ".giftledger-maintenance/requests"
            queue.mkdir(parents=True)
            (queue / "restore.request").touch()
            blocked = run(INSTANCE, PROJECT)
            self.assertNotEqual(blocked.returncode, 0)
            self.assertIn("尚有排队任务", blocked.stdout)
            self.assertFalse(log.exists())
            (queue / "restore.request").rename(base / "old.request")
            self.assertEqual(run(INSTANCE, PROJECT).returncode, 0)
            self.assertEqual(log.read_text().splitlines(),
                             ["compose", "--project-directory", str(station), "-f", str(config),
                              "-p", PROJECT, "--profile", "maintenance", "down"])

    def command(self, marker):
        guide = station_guides.retirement(PROJECT, "https://192.0.2.10:18443", INSTANCE, None, None, None)
        matches = [cmd for cmd in blocks(guide) if marker in cmd]
        self.assertEqual(len(matches), 1, marker)
        return matches[0]

    def read_only(self, cmd, preamble="", **variables):
        self.assertNotRegex(cmd, r"(?m)^\s*(?:rm|kill|systemctl|sudo)\b")
        return subprocess.run(["/bin/sh", "-c", "docker() { exit 81; }\n" + preamble + "\n" + cmd],
                              text=True, check=False, capture_output=True, stdin=subprocess.DEVNULL,
                              env=dict(os.environ, **variables))

    def test_pending_tasks_report_stages_without_opening_keys_or_dumping_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            control = root / "data/root_config/site/control"
            state = root / "private/state"
            queue = root / ".giftledger-maintenance/requests"
            engine = root / ".giftledger-backup-state"
            for folder in (control, state, queue, engine):
                folder.mkdir(parents=True)
            (control / "identity.json").write_text(json.dumps({"project": PROJECT, "instance_id": INSTANCE}))
            (state / "result.json").write_text('{"state":"idle"}')
            (state / "web-restore.json").write_text('{"public":{"state":"needs_review"},"hidden":"PRIVATE"}')
            (queue / "restore.request").write_text("PRIVATE")
            (engine / "restore.json").write_text('{"stage":"stopping","hidden":"PRIVATE"}')
            cmd = self.command("任务查询结束").replace("/root/.giftledger-maintenance/" + PROJECT,
                                                    shlex.quote(str(root / "private")))
            check = self.read_only(cmd, gl_site=tmp)
            self.assertEqual(check.returncode, 0, check.stderr)
            for item in ("restore.request", "stopping", "needs_review", "任务查询结束"):
                self.assertIn(item, check.stdout)
            self.assertNotIn("PRIVATE", check.stdout)
            (state / "result.json").write_text("{}")
            check = self.read_only(cmd, gl_site=tmp)
            self.assertNotEqual(check.returncode, 0)
            self.assertNotIn("任务查询结束", check.stdout)

    def test_volume_owner_stopped_reference_and_failure_are_visible(self):
        cmd = self.command("卷与网络查询结束")
        mock = """docker() {
  case "$*" in
    'volume ls -q --filter label=com.docker.compose.project=family-check') echo family-check_mysql_socket ;;
    'volume inspect '*family-check_mysql_socket) echo 'family-check_mysql_socket local family-check mysql_socket' ;;
    'ps -a --filter volume=family-check_mysql_socket '*) echo 'shared-container Exited' ;;
    'network ls --filter label=com.docker.compose.project=family-check '*) echo family-check_front ;;
    'network inspect '*family-check_front) echo 'family-check_front family-check front 成员数 1' ;;
    'ps -a --filter network=family-check_front '*) echo 'on-shared-network' ;;
    *) return 90 ;;
  esac
}"""
        found = self.read_only(cmd, mock)
        self.assertEqual(found.returncode, 0, found.stderr)
        for word in ("mysql_socket", "shared-container Exited", "成员数 1", "on-shared-network", "卷与网络查询结束"):
            self.assertIn(word, found.stdout)
        self.assertNotIn("卷与网络查询结束", self.read_only(cmd).stdout)

    def test_host_directory_confirmation_and_lock_checks_use_only_the_original_site(self):
        # No real removal command, host service or Docker socket is used in this test.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            station = root / "my site"
            control = station / "data/root_config/site/control"
            host = root / "home" / PROJECT
            link = root / "legacy" / PROJECT
            for folder in (control, host, link.parent):
                folder.mkdir(parents=True)
            (control / "identity.json").write_text(json.dumps({"project": PROJECT, "instance_id": INSTANCE}))
            record = {"project": PROJECT, "instance": INSTANCE, "station_inode": [12, 345]}
            installation = host / "installation.json"
            installation.write_text(json.dumps(record))
            link.symlink_to(host, target_is_directory=True)
            mock = r"""
docker() { [ "$1 $2" = 'ps -aq' ] || exit 90; printf '%s' "$CONTAINERS"; }
stat() { case "$2" in '%d, %i') echo '12, 345';; '%u:%h:%s') echo "$META";; *) exit 91;; esac; }
readlink() { if [ "$1" = -f ]; then echo "$2"; else command readlink "$@"; fi; }
ps() { echo "$WORKER"; }
flock() { [ "$1 $2" = '-n 9' ] && [ "$BUSY" = no ]; }
simulate_removal() { echo "WOULD_REMOVE $*"; return 97; }
"""
            def simulate(marker, answer, **values):
                script = self.command(marker).replace("/var/lib/giftledger-maintenance", str(host.parent))
                script = script.replace("/root/.giftledger-maintenance", str(link.parent))
                script = script.replace(station_guides.owner_guide.DSM_DOCKER, str(root / "no-dsm"))
                script = script.replace("rm -", "simulate_removal -")
                self.assertNotRegex(script, r"\brm\b")
                env = dict(os.environ, gl_site=str(station), META="0:1:0", BUSY="no", WORKER="", CONTAINERS="")
                env.update(values)
                return subprocess.run(["/bin/sh", "-c", mock + script], input=answer + "\n",
                                      check=False, text=True, capture_output=True, env=env)

            directory = "本站维护目录已清除"
            locks = "锁文件检查结束"
            self.assertNotIn("WOULD_REMOVE", simulate(directory, "different-instance").stdout)
            self.assertNotIn("WOULD_REMOVE", simulate(directory, INSTANCE, CONTAINERS="abc").stdout)
            self.assertNotIn("WOULD_REMOVE", simulate(directory, INSTANCE, WORKER=str(host / "maintenance_host.py")).stdout)
            blocked = simulate(directory, INSTANCE)
            self.assertEqual(blocked.returncode, 97, blocked.stderr)
            self.assertIn("WOULD_REMOVE -i -- " + str(link), blocked.stdout)
            self.assertTrue(link.is_symlink())
            installation.write_text(json.dumps({**record, "station_inode": [12, 346]}))
            self.assertNotIn("WOULD_REMOVE", simulate(directory, INSTANCE).stdout)
            host.rename(root / "saved")
            self.assertNotIn("WOULD_REMOVE", simulate(directory, INSTANCE).stdout)
            link.rename(root / "old-link")
            lock = host.parent / f".{PROJECT}.lock"
            lock.touch()
            self.assertNotIn("WOULD_REMOVE", simulate(locks, "", BUSY="yes").stdout)
            self.assertNotIn("WOULD_REMOVE", simulate(locks, "", META="0:1:79").stdout)
            self.assertIn("WOULD_REMOVE -i -- " + str(lock), simulate(locks, "").stdout)
            self.assertTrue(lock.exists())

    def test_dsm_registration_matches_only_this_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            cm = Path(tmp) / "etc"
            registry = cm / "projects"
            registry.mkdir(parents=True)
            (registry / "other.config.json").write_text('{"name":"family-check-old"}')
            (cm / "family-check-old-api-1.config").touch()
            cmd = self.command("群晖登记查询结束").replace(
                "/var/packages/ContainerManager/etc", shlex.quote(str(cm)))
            self.assertEqual(self.read_only(cmd).stdout.strip(), "群晖登记查询结束")
            (registry / "own.config.json").write_text('{"name": "family-check"}')
            (cm / "family-check-prepare-1.config").touch()
            found = self.read_only(cmd)
            self.assertEqual(found.returncode, 0, found.stderr)
            self.assertIn("本站项目登记", found.stdout)
            self.assertIn("family-check-prepare-1.config", found.stdout)
            self.assertNotIn("family-check-old", found.stdout)

    def test_post_checks_work_without_the_removed_project(self):
        cmd = self.command("Docker 查询结束")
        self.assertNotIn("prepare", cmd)
        empty = """docker() {
  case "$*" in
    'ps -a --filter label=com.docker.compose.project=family-check '*|\
'network ls --filter label=com.docker.compose.project=family-check '*|\
'volume ls --filter label=com.docker.compose.project=family-check '*) return 0 ;;
    *) return 90 ;;
  esac
}"""
        self.assertEqual(self.read_only(cmd, empty).stdout.strip(), "Docker 查询结束")
        self.assertNotIn("Docker 查询结束", self.read_only(cmd).stdout)
        final = self.command("复查结束")
        self.assertNotIn("prepare", final)
        self.assertNotIn("maintenance-install", final)
        with tempfile.TemporaryDirectory() as tmp:
            missing = str(Path(tmp) / "deleted")
            link = Path(tmp) / "link"
            link.symlink_to(missing, target_is_directory=True)
            mock = """ps() { echo 'root 4321 example /var/lib/giftledger-maintenance/family-check/maintenance_host.py'; }
ss() { echo 'LISTEN 0 128 0.0.0.0:18443'; echo 'LISTEN 0 128 0.0.0.0:18444'; }
docker() {
  case "$*" in
    'ps -aq') echo abc ;;
    'inspect --type container '*abc) echo 18443 ;;
    *) return 90 ;;
  esac
}"""
            final = final.replace("/root/.giftledger-maintenance", str(Path(tmp) / "old"))
            final = final.replace("/var/lib/giftledger-maintenance", str(Path(tmp) / "durable"))
            final = final.replace("/etc/giftledger-maintenance", str(Path(tmp) / "rescue"))
            result = self.read_only(final, mock, gl_site=missing, gl_dir=str(link))
            self.assertEqual(result.returncode, 0, result.stderr)
            for text in ("已清除  " + missing, "仍在    " + str(link), "维护进程 PID 4321",
                         "0.0.0.0:18443", "容器仍占用 18443  abc", "复查结束"):
                self.assertIn(text, result.stdout)
            self.assertNotIn("18444", result.stdout)
            failure = self.read_only(final, mock + "\nss() { return 2; }", gl_site=missing, gl_dir=missing)
            self.assertNotEqual(failure.returncode, 0)
            self.assertNotIn("复查结束", failure.stdout)


if __name__ == "__main__":
    unittest.main()
