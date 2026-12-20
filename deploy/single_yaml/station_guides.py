"""Offline material for owners. The pre-install text is also a release attachment."""
from pathlib import Path
from shlex import quote
from urllib.parse import urlsplit

import owner_guide

NETWORK_GUIDE = "安装前检查端口与网络.txt"
RETIRE_GUIDE = "如何彻底删除本站.txt"


def documents(project, url, instance, *, project_dir=None, site_dir=None, config_file=None):
    """Return only public guide bytes; server account names and secrets are never requested."""
    # The DSM host archive uses zipimport, where these resources are not real paths.
    network = __loader__.get_data(str(Path(__file__).with_name(NETWORK_GUIDE)))
    return {
        NETWORK_GUIDE: network,
        owner_guide.public_name(project, instance, RETIRE_GUIDE): retirement(project, url.rstrip("/"), instance, project_dir, site_dir, config_file).encode(),
    }


def identity_check(path, project, instance, field="instance_id"):
    # Site-controlled JSON has flat, unescaped ASCII identity fields. Match both
    # complete values. Don't print the files (other fields aren't public).
    return f"""identity="{path}"
[ -f "$identity" ] && [ ! -L "$identity" ] || {{ echo '身份文件缺失或为链接，停止'; exit 1; }}
grep -Eq '"project"[[:space:]]*:[[:space:]]*"{project}"' "$identity" &&
grep -Eq '"{field}"[[:space:]]*:[[:space:]]*"{instance}"' "$identity" || {{ echo '项目或实例已变，停止'; exit 1; }}"""


def ubuntu_units(project):
    return (
        f"giftledger-maintenance-{project}.service",
        f"giftledger-health-{project}.timer",
        f"giftledger-certificate-{project}.timer",
        f"giftledger-backup-alert-{project}.timer",
        f"giftledger-health-{project}.service",
        f"giftledger-certificate-{project}.service",
        f"giftledger-backup-alert-{project}.service",
        f"giftledger-alert-maintenance-{project}.service",
    )


def retirement(project, origin, instance, project_dir, site_dir, config_file):
    owner_guide.public_name(project, instance, RETIRE_GUIDE)
    address = urlsplit(origin)
    port = address.port or 443
    p = quote(project)
    label = "com.docker.compose.project=" + p
    alias = "/root/.giftledger-maintenance/" + p
    rescue = "/etc/giftledger-maintenance/" + p
    units = ubuntu_units(p)
    domain = " \\\n  ".join(" ".join(units[i:i+2]) for i in range(0, len(units), 2))
    directories = (("项目目录", project_dir), ("站点目录", site_dir), ("YAML", config_file))
    header = "".join(f"\n{name}　{path}" for name, path in directories if owner_guide.host_path(str(path or "")))
    unit_commands = "\n".join(f"rm -i -- /etc/systemd/system/{name}" for name in units)
    local = ("unset DOCKER_CONTEXT DOCKER_TLS_VERIFY DOCKER_CERT_PATH\n"
             "export DOCKER_HOST=unix:///var/run/docker.sock\n"
             "export PATH=/var/packages/ContainerManager/target/usr/bin:/usr/bin:/bin:/usr/local/bin:/usr/sbin:/sbin")
    site_id = identity_check("$station/data/root_config/site/control/identity.json", project, instance)
    setup = f"""(
set -eu
{local}
{owner_guide.host_setup(project, None, None, None)}
test "$(id -u)" -eq 0"""
    # Keep the real mount paths in the current terminal, not a file on the host.
    paths = f"""gl_id=$(docker ps -aq --filter 'label={label}' --filter label=com.docker.compose.service=prepare --filter label=com.docker.compose.oneoff=False)
gl_site=$(docker inspect -f '{{{{range .Mounts}}}}{{{{if eq .Destination "/station"}}}}{{{{.Source}}}}{{{{end}}}}{{{{end}}}}' "$gl_id")
gl_dir=$(docker inspect -f '{{{{index .Config.Labels "com.docker.compose.project.working_dir"}}}}' "$gl_id")
gl_cfg=$(docker inspect -f '{{{{index .Config.Labels "com.docker.compose.project.config_files"}}}}' "$gl_id")"""
    snapshot = f"""(
set -eu
test "$(id -u)" -eq 0
station=${{gl_site:?未找到本站目录}}
[ -d "$gl_dir" ] && [ -f "$gl_cfg" ] || {{ echo '未找到项目目录或单份 YAML，停止'; exit 1; }}
{site_id}
printf '实例相符。请记下以下三行\\n项目目录 %s\\n站点目录 %s\\nYAML %s\\n' "$gl_dir" "$station" "$gl_cfg"
docker ps -a --filter label={label}
docker volume ls --filter label={label}
docker network ls --filter label={label}
ids=$(docker ps -aq)
for id in $ids; do
  docker inspect --type container -f '{{{{.Name}}}} {{{{.Image}}}} {{{{range .Mounts}}}}{{{{.Source}}}} -> {{{{.Destination}}}}  {{{{end}}}}' "$id"
done
echo '资源查询结束'
)"""
    tasks = f"""(
set -eu
station=${{gl_site:?请先核对站点目录}}
{site_id}
q="$station/.giftledger-maintenance/requests"
if [ -d "$q" ]; then
  echo '以下为排队项，应为空'
  ls -A "$q"
elif [ -e {alias} ] || [ -L {alias} ]; then
  echo '维护队列无法核实，停止'
  exit 1
fi
b="$station/.giftledger-backup-state"
for f in "$b"/restore.json "$b"/certificate.json "$b"/key-change.json "$b"/runs/*/run.json; do
  [ -e "$f" ] || continue
  printf '%s  ' "$(basename "$f")"
  grep -Eo '"(stage|private_cleanup_pending)"[[:space:]]*:[[:space:]]*("[a-z_-]+"|true|false)' "$f"
done
if [ -e {alias} ] || [ -L {alias} ]; then
  [ -f {alias}/state/result.json ] || {{ echo '维护资料不完整，停止'; exit 1; }}
fi
for f in {alias}/state/result.json {alias}/state/enrollment.json {alias}/state/web-restore.json; do
  [ -e "$f" ] || continue
  printf '%s  ' "$(basename "$f")"
  grep -Eo '"(state|cleanup)"[[:space:]]*:[[:space:]]*"[a-z_-]+"' "$f"
done
echo '任务查询结束'
)"""
    # Stop and remove the original project only after a fresh instance check.
    # Keep volumes until references can be queried again after "down".
    down = setup + f"""
[ ! -x {owner_guide.DSM_DOCKER} ] || {{ echo '群晖请使用项目页面，停止'; exit 1; }}
printf '只删除 %s 的容器和网络，输入完整项目名确认  ' "$p"
IFS= read -r answer
[ "$answer" = "$p" ] || exit 1
{site_id}
q="$station/.giftledger-maintenance/requests"
if [ -d "$q" ]; then
  pending=$(ls -A "$q")
  [ -z "$pending" ] || {{ echo '尚有排队任务，停止'; exit 1; }}
fi
GIFTLEDGER_PROJECT_DIR="$dir" GIFTLEDGER_SITE_DIR="$station" GIFTLEDGER_SITE_IP={quote(address.hostname)} GIFTLEDGER_HTTPS_PORT={port} "$d" compose --project-directory "$dir" -f "$cfg" -p "$p" --profile maintenance down
)"""
    process = f"""(
set -eu
root=$(readlink -f {alias})
{identity_check('$root/installation.json', project, instance, 'instance')}
image=$(sed -n 's/.*"image": *"\\([^"]*\\)".*/\\1/p' "$identity")
[ -n "$image" ] || exit 1
for f in /proc/[0-9]*/cmdline; do
  [ -r "$f" ] || continue
  args=$(tr '\\000' '\\n' < "$f") || continue
  case "$args" in *"$root/maintenance_host.py"*) ;; *) continue;; esac
  pid=$(basename "$(dirname "$f")")
  [ "$(stat -c %u "/proc/$pid")" = 0 ] || exit 1
  expected=$(printf '%s\\n' /usr/bin/python3 -I "$root/maintenance_host.py" serve --state "$root/state" --persistent --key-enrollment --web-restore --key-image "$image")
  [ "$args" = "$expected" ] || {{ echo '进程参数不符，停止'; exit 1; }}
  printf '本站维护 PID %s    %s\\n' "$pid" "$root"
done
echo '进程查询结束'
)"""
    resources = f"""(
set -eu
volumes=$(docker volume ls -q --filter label={label})
for v in $volumes; do
  docker volume inspect -f '{{{{.Name}}}} {{{{.Driver}}}} {{{{index .Labels "com.docker.compose.project"}}}} {{{{index .Labels "com.docker.compose.volume"}}}} {{{{if .Options}}}}有额外挂载选项{{{{end}}}}' "$v"
  docker ps -a --filter "volume=$v" --format 'table {{{{.Names}}}}\\t{{{{.Status}}}}'
done
networks=$(docker network ls --filter label={label} --format '{{{{.Name}}}}')
for n in $networks; do
  docker network inspect -f '{{{{.Name}}}} {{{{index .Labels "com.docker.compose.project"}}}} {{{{index .Labels "com.docker.compose.network"}}}} 成员数 {{{{len .Containers}}}}' "$n"
  docker ps -a --filter "network=$n" --format '{{{{.Names}}}}'
done
echo '卷与网络查询结束'
)"""

    # Resolve the real, platform-specific location independently of the legacy
    # link. A same-name replacement must not inherit these removal commands.
    base = f"""if [ -x {owner_guide.DSM_DOCKER} ]; then
  volume=$(printf '%s\\n' "$station" | cut -d/ -f2)
  printf '%s\\n' "$volume" | grep -Eq '^volume[1-9][0-9]*$' || exit 1
  base="/$volume/@giftledger-maintenance"
else
  base=/var/lib/giftledger-maintenance
fi"""
    no_containers = f"""ids=$(docker ps -aq --filter label={label})
[ -z "$ids" ] || {{ echo '本站仍有容器，停止'; exit 1; }}"""
    maintenance = f"""(
set -eu
station=${{gl_site:?请先核对站点目录}}
{site_id}
{no_containers}
{base}
root="$base/{p}"
[ -L {alias} ] && [ "$(readlink {alias})" = "$root" ] &&
[ "$(readlink -f "$root")" = "$root" ] || {{ echo '维护路径不符，停止'; exit 1; }}
{identity_check('$root/installation.json', project, instance, 'instance')}
inode=$(stat -c '%d, %i' "$station")
grep -Fq "\\"station_inode\\": [$inode]" "$identity" || {{ echo '站点目录已变，停止'; exit 1; }}
prior=/root/.giftledger-maintenance/.previous-{instance}
[ ! -e "$prior" ] && [ ! -L "$prior" ] || {{ echo '存在旧迁移副本，先核对'; exit 1; }}
processes=$(ps -efww)
if printf '%s\\n' "$processes" | grep -Fq -- "$root/"; then echo '维护进程仍在，停止'; exit 1; fi
ls -ld {alias} "$root"
ls -A "$root"
printf '仅移除上面两项。输入完整实例号确认  '
IFS= read -r answer
[ "$answer" = "{instance}" ] || exit 1
rm -i -- {alias}
[ ! -L {alias} ] || exit 1
rm -rI -- "$root"
[ ! -e "$root" ] || {{ echo '仍有维护资料，停止'; exit 1; }}
echo '本站维护目录已清除'
)"""
    locks = f"""(
set -eu
station=${{gl_site:?请先核对站点目录}}
{site_id}
{no_containers}
{base}
[ ! -e "$base/{p}" ] && [ ! -L "$base/{p}" ] && [ ! -e {alias} ] && [ ! -L {alias} ] ||
  {{ echo '维护目录或链接仍在，停止'; exit 1; }}
set -- "$base/.{p}.lock"
if [ -x {owner_guide.DSM_DOCKER} ]; then set -- "$@" /run/giftledger-deploy-{p}.lock; fi
for f do
  [ ! -L "$f" ] || {{ echo '锁路径是链接，停止'; exit 1; }}
  [ -e "$f" ] || continue
  ls -l "$f"
  [ -f "$f" ] && [ "$(stat -c '%u:%h:%s' "$f")" = 0:1:0 ] || {{ echo '锁文件属性不符，停止'; exit 1; }}
  (flock -n 9 && rm -i -- "$f") 9< "$f" || {{ echo '锁未核实，请保留'; exit 1; }}
  if [ -e "$f" ]; then echo "保留  $f"; fi
done
echo '锁文件检查结束'
)"""
    ubuntu_site = f"""(
set -eu
station=${{gl_site:?请先核对站点目录}}
[ ! -x {owner_guide.DSM_DOCKER} ] || {{ echo '仅适用 Ubuntu，停止'; exit 1; }}
case "$station" in /*/*) ;; *) exit 1;; esac
[ "$(readlink -f "$station")" = "$station" ] || exit 1
{site_id}
{no_containers}
ls -ld "$station"
ls -A "$station"
printf '永久删除该专用目录。输入完整路径确认  '
IFS= read -r answer
[ "$answer" = "$station" ] || exit 1
rm -rI --one-file-system -- "$station"
)"""

    dsm_check = f"""(
set -eu
cm=/var/packages/ContainerManager/etc
ls -A "$cm/projects" >/dev/null
for f in "$cm/projects/"*.config.json; do
  [ -e "$f" ] || continue
  if grep -Eq '"name"[[:space:]]*:[[:space:]]*"{p}"' "$f"; then
    echo '仍在    本站项目登记'
  else
    [ "$?" -eq 1 ] || exit 1
  fi
done
for role in prepare initialize db api web; do
  f="$cm/{p}-$role-1.config"
  if [ -e "$f" ] || [ -L "$f" ]; then echo "仍在    $f"; fi
done
echo '群晖登记查询结束'
)"""
    docker_check = f"""(
set -eu
docker ps -a --filter label={label} --format '{{{{.Names}}}}'
docker network ls --filter label={label} --format '{{{{.Name}}}}'
docker volume ls --filter label={label} --format '{{{{.Name}}}}'
echo 'Docker 查询结束'
)"""
    # No dependency on prepare or the removed maintenance software.
    final = f"""(
set -eu
station=${{gl_site:?请填入删除前记下的站点目录}}
dir=${{gl_dir:?请填入删除前记下的项目目录}}
case "$station" in /*/*) ;; *) echo '站点目录未核实'; exit 1;; esac
case "$dir" in /*) ;; *) echo '项目目录未核实'; exit 1;; esac
{base}
if [ -x {owner_guide.DSM_DOCKER} ]; then
  set -- "/$volume/$(printf '%s\\n' "$station" | cut -d/ -f3)/#recycle/$(printf '%s\\n' "$station" | cut -d/ -f4-)" /run/giftledger-deploy-{p}.lock
else
  set -- {rescue}
fi
for f in "$station" "$dir" {alias} "$base/{p}" "$base/.{p}.lock" /root/.giftledger-maintenance/.previous-{instance} "$@"; do
  if [ -e "$f" ] || [ -L "$f" ]; then echo "仍在    $f"
  elif [ -d "$(dirname "$f")" ] && ! ls -A "$(dirname "$f")" >/dev/null; then echo "未核实  $f"
  else echo "已清除  $f"; fi
done
echo '以下进程和端口应无匹配'
processes=$(ps -efww)
printf '%s\\n' "$processes" | awk 'index($0,"/{p}/maintenance_host.py") {{print "仍有维护进程 PID", $2}}'
if command -v ss >/dev/null 2>&1; then tcp=$(ss -lnt); else tcp=$(netstat -lnt); fi
printf '%s\\n' "$tcp" | awk '$4 ~ /:{port}$/ {{print}}'
ids=$(docker ps -aq)
for id in $ids; do
  ports=$(docker inspect --type container -f '{{{{range .HostConfig.PortBindings}}}}{{{{range .}}}}{{{{println .HostPort}}}}{{{{end}}}}{{{{end}}}}' "$id")
  if printf '%s\\n' "$ports" | grep -qx {port}; then echo "容器仍占用 {port}  $id"; fi
done
echo '复查结束'
)"""
    return f"""往来有礼 · 如何彻底删除本站

项目　{project}
网址　{origin}/
实例　{instance}{header}

只想暂时停站时，按平台停止项目即可。彻底删除会清除本站数据库、站内备份和维护资料。
先将本指南、本站维护说明和原 YAML 保存到站外。本指南只适用于上面的实例，同名新站请用新指南。
按顺序做，遇到报错或归属不清就停下。标有【删除】的命令逐条核对，不要整页粘贴。
群晖和 Ubuntu 都要等每次提示出现，核对路径后再输入一次 y 并回车。不要提前粘贴多行 y。

  1　核对实例、离机备份、目录和任务
  2　停网页，清排程和维护进程，删项目　只选自己的平台
  3　查卷和网络，移除专用维护资料，最后删站点文件夹
  4　复查残留和原端口，判断能否重建

1　删除前检查　两平台通用

① 暂停记账，在「关于本站」核对项目、网址和完整实例号。需要留账时，先完成整站备份、实际解密核验并下载 ZIP。用「核对备份与钥匙」核实离机副本，原钥匙分开保管。
② 在本站服务器终端执行 sudo -i。以下命令只在这个管理员窗口执行。括号内的命令连同括号一起复制。只用系统和 Docker 命令，不安装清除工具。

{local}
hostname
ip -4 addr show

确认主机的内网地址包含 {address.hostname}。完成第 1 步前，保留本站项目和 prepare 容器。

③【只读】读取本站路径。正常时无输出，路径只在当前终端有效。找不到唯一的 prepare 或任何一行报错时先停下，不要重建容器来补查。

{paths}

④【只读】核对实例，列出本站容器、卷、网络和全部容器的挂载。

{snapshot}

正常　显示“实例相符”，最后一行是“资源查询结束”。记下三行路径、卷名、网络名和其他项目状态。
删除项目前，按容器名后的 sha256 值，在下表记下本站镜像的完整 ID、仓库名、标签和摘要。一个 ID 可能有多个标签。

docker image ls -a --no-trunc --digests

停止　实例不符、命令报错、其他容器挂载了本站目录、父子路径或专用卷时，保留现场。另查只有 YAML、尚未创建容器的项目。

⑤【只读】检查未完成的任务。在维护页也确认没有进行中、排队或等待核对的任务。

{tasks}

正常　排队项为空，最后显示“任务查询结束”。没做过的操作可无记录。对照下面各行核实。
  网页任务    idle、succeeded、cancelled、expired 或 failed
  备份记录    finished 或 preflight-failed，private_cleanup_pending 不得为 true
  恢复记录    completed 或 rejected，cleanup 如有应为 completed 或 not_started
  证书记录    completed 或 rolled-back
  钥匙记录    completed 或 cancelled
failed 只表示任务已结束，仍要核对失败原因和备份是否可用。
停止　有 needs_review、preflight、stopping、applying、未知状态、查询中断或未完成的清理时，先按《本站维护说明》核对原任务。已确认的恢复可能继续导入。勿重复提交或手删临时钥匙卷。收尾后维护进程可能已重启，须复查。

2　停止和删除项目　只选一个平台

【群晖 DSM】

① Container Manager → 容器，只停止 {p}-web-1。控制面板 → 任务计划，按脚本里的项目和路径核对开机维护、巡检、续签、备份提醒和自建任务。先停用，确认不在运行再删除本站专用任务。共享脚本只处理本站部分。重新执行第 1 步⑤，确认没有新任务。
②【只读】已安装网页维护时，查本站维护进程。未安装且没有维护资料的站点可跳过。即使项目已删除，只要维护目录和链接还在，这一段仍可用。

{process}

正常　只显示“进程查询结束”即可继续。
示例　看到“本站维护 PID 12345”时，确认任务已空闲，立即执行下面一行，把实际PID换成刚查到的数字。等几秒再查，须不再显示 PID。多个匹配、路径不符或报错先停下。

kill -TERM 实际PID

③【删除】Container Manager → 项目，选 {p}，核对路径，停止后删除。先保留 File Station 的站点文件夹。不要清空共享卷或连带删除其他项目。
群晖可能同时移除镜像或标签。若其他项目需要的标签被移除，按第 3 步②核对。删除后打开「容器」，刷新列表，再继续第 3 步。

【Ubuntu】

① 只停止本站网页，输出应为 {p}-web-1。然后重新执行第 1 步⑤，确认没有新任务。

docker stop {p}-web-1

检查当前用户和 root 的 cron、/etc/cron.d/ 和自建脚本。只移除本站专用排程。再核对以下服务和定时器，长输出按 q 退出。
systemctl list-units --all {domain}
systemctl list-unit-files {domain}
systemctl cat {domain}

② 本版安装网页维护后有 5 个服务、3 个定时器。确认加载的文件属于本站，位于 /etc/systemd/system/，路径、命令及实例相符。未安装网页维护且无本站单元时跳过这一步。旧版单元可能不齐，只对实际存在且已核实的单元操作。先停用服务和定时器。

systemctl disable --now {" ".join(units[:4])}
systemctl stop {" ".join(units[4:])}

【删除】上一步成功并确认无活动任务后再删除单元。每次提示时核对路径。遇到自定义覆盖文件先停下。

{unit_commands}
systemctl daemon-reload

③【删除】再次比对实例，输入完整项目名确认。只删除本站容器和网络，保留卷到第 3 步单独检查。

{down}

3　检查剩余资源，逐项清理　两平台通用

①【只读】没有容器后再检查卷与网络。已停止的容器也算引用。

docker ps -a --filter label={label}

只有表头时继续。以下命令检查归属、卷引用和网络成员。

{resources}

示例　只剩一个无引用的通信卷时，输出如下。
{p}_mysql_socket local {p} mysql_socket
NAMES     STATUS
卷与网络查询结束

第二行只有表头，表示没有容器引用。这个例子只执行下面第一条删除命令。若只显示“卷与网络查询结束”，跳过下面的删除命令。
停止　有容器引用、非本地卷、有额外挂载选项、网络成员不为 0、标签不符，或有 restore_identity、key_transfer 临时钥匙卷，先查明。不要加 -f。
【删除】只执行上面实际存在、归属明确、无引用的项。mysql_socket 是通信卷，数据库在站点的 data/mysql_data。删除 backup_identity 前必须确认离机备份与原钥匙可用。

docker volume rm {p}_mysql_socket
docker volume rm {p}_backup_identity
docker network rm {p}_front
docker network rm {p}_private

成功时回显被删的名称。再查一次，应只显示“卷与网络查询结束”。报错时保留现场。

②【只读】群晖和 Ubuntu 都先对照第 1 步的记录。镜像 ID 仍在时，也要核对其他项目需要的标签是否还在。

docker image ls -a --no-trunc --digests

【仅在需要补回标签时执行】若其他项目需要的标签消失，先暂停清理。仅当原 ID 仍在、原仓库名和标签有记录、标签未被占用时，才可补回。把下面的占位文字换成原值。不要覆盖已有标签，也不要把摘要当作标签。

docker image tag 原镜像ID 原仓库名:原标签

补回后重新列表，确认标签对应原 ID。若原 ID 也消失或归属不清，保留现场核查。

【可选】保留镜像不影响重建。要删时，把“镜像ID”换成完整 ID，先查引用。

docker ps -a --filter ancestor=镜像ID

只有表头，且确认没有其他项目或共享标签需要它时，才逐个删除本站旧镜像。遇到冲突就保留。不要全机清理。

docker image rm --no-prune 镜像ID

③【删除】网页维护的兼容链接和专用目录

先确认没有部署、备份、恢复、续签或维护进程。已安装网页维护时执行下段。群晖的真实目录在站点所在卷的 @giftledger-maintenance/{p}，Ubuntu 在 /var/lib/giftledger-maintenance/{p}。
先看输出，核对项目、实例及路径。只在确认为本站专用且无额外挂载时输入页首的完整实例号。按提示分别确认删除兼容链接和整个维护目录，输入 y 同意。链接后面不要加斜杠。
从未安装且没有这些资料时跳过。链接缺失、指向不符、有其他站的文件或发现待查的迁移副本时，保留并核对。

{maintenance}

看到“本站维护目录已清除”再继续。若只删了链接，目录仍在，先停下核实剩余路径，不要重复执行整段。

仅 Ubuntu　已从 systemctl cat 确认以下目录内的校验副本专属本站时，先查看，再逐项确认删除。若目录不存在则跳过。

ls -la -- {rescue}

确认没有其他文件，目录自身也不是链接后再执行。

rm -ri -- {rescue}

④【删除】只清理本站未占用的空锁文件。核对每次提示的文件名再输入 y。遇到非空、链接、锁被占用或缺少 flock 命令时保留，不手动强删。

{locks}

⑤【删除】站点文件夹最后删除。先核对备份在站外且能解密。只处理专用文件夹，保留共享父目录。目录内有其他项目、挂载点或外接存储时先停下。

群晖　在 File Station 对照第 1 步的站点目录，只删本站文件夹。到该共享文件夹的 #recycle，只删刚移入的这一份，勿清空整个回收站。
Ubuntu　先执行 findmnt 查看挂载。确认无额外挂载后执行下段。核对列出的路径和文件，输入站点目录的完整路径，再按提示确认。

{ubuntu_site}

若项目目录和站点目录相同，处理一次即可。若不同，核实原 YAML 和其他文件的归属，只移除本站专用文件，再用 rmdir 加已确认的空目录绝对路径。自建的其他备份位置、快照和受信任证书单独核对。外网转发和反向代理按是否复用处理，保留共享规则。

4　删除后复查　无需原容器或维护程序

①【只读】确认仍在原主机的管理员窗口。若换过窗口，先重新执行第 1 步②。

{docker_check}

正常　只显示“Docker 查询结束”。若出现 {p}_mysql_socket 等名称，回到第 3 步①先查归属和引用。再按记下的名称核对无标签资源和映像。

docker ps -a
docker volume ls
docker network ls
docker image ls -a --no-trunc

②【只读】检查目录、断开的链接、进程、端口和停止容器的端口预留。在原窗口直接运行下方括号内的一段。只有换过窗口时，逐行执行以下两行，按提示输入第 1 步记下的完整路径。不加引号，不重新创建目录。

printf '站点目录  ' && IFS= read -r gl_site
printf '项目目录  ' && IFS= read -r gl_dir

{final}

正常　专用路径均显示“已清除”，进程和端口提示后直接显示“复查结束”。相同目录可显示两次。遇到“仍在”时只核对该路径。端口 {port} 有匹配时，先查明占用者，不停其他程序。

③ 按平台补查

群晖　核对 Container Manager → 项目、容器，控制面板 → 任务计划，以及 File Station 的原目录和回收站。均应无本站条目。
再用下段只读核对套件登记。正常时只显示“群晖登记查询结束”。若仍列出旧容器登记，先在 Container Manager → 容器 刷新列表，稍等后再查。仍有残留或路径变化时，保留现场，不手动删套件文件。

{dsm_check}

Ubuntu　再次核对 cron。以下三条命令分别执行，应无本站单元文件、服务或定时器。

systemctl list-unit-files {domain}
systemctl list-units --all {domain}
systemctl list-timers --all {" ".join(units[1:4])}

若第一条显示“0 unit files listed.”，即使退出码为 1，也可能只是没有匹配项。继续核对后两条，再用下面的完整清单查找本站单元名。三项都为 0、完整清单也无本站单元且无报错，才能确认已清除。遇到权限或连接错误，记为“未核实”。

systemctl list-unit-files

④ 对照结果判断

已清除　本站专有资源和专属任务消失，原端口空闲，其他项目状态不变。需要重建时使用空目录，先按《安装前检查端口与网络》复核。保留的共享映像、离机备份和原钥匙不影响重建。
仍有遗留　例如命令列出专属卷、旧目录、链接或任务。回到对应步骤查明，处理后再复查。仅保留空锁文件也应记录。
未核实　命令报错、权限不足、缺少结束提示、目录与记录不符，或无法判断归属。保留现场，先不要用原项目名、目录或端口重建。

只核对原先就在运行的其他站是否仍可用，不启动原本停止的站。本指南是普通文本，保留备查或自行删除即可。操作完成后在管理员窗口执行 exit。
"""
