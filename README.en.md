<p align="center"><img src="frontend/public/brand-mark.png" width="72" alt=""></p>
<h1 align="center">GiftLedger</h1>
<p align="center"><strong>A family ledger for gifts given and received, hosted at home.</strong></p>

[Download](https://github.com/bujishx/gift-ledger/releases/latest) · [30-second demo](docs/preview/statistics-demo.gif) · [Installation](#install) · [Backup and restore](#back-up-and-restore-in-a-browser) · [简体中文](README.md)

How much did you give at a wedding? Who brought gifts for a first birthday? Look up a person or an occasion to find both cash gifts and physical presents.

<p align="center"><picture><source media="(prefers-color-scheme: dark)" srcset="docs/preview/stats-1536-dark.png"><img src="docs/preview/stats-1536-light.png" width="70%" alt="Monthly gift totals on desktop"></picture> <picture><source media="(prefers-color-scheme: dark)" srcset="docs/preview/ledger-390-dark.png"><img src="docs/preview/ledger-390-light.png" width="26%" alt="Gift entries on mobile"></picture></p>

_Monthly totals on desktop and individual entries on mobile. These screenshots show the actual interface with fictional names and sample data._

| Record | Look up | Explore |
| --- | --- | --- |
| Pick an occasion and record cash, items and notes. | Filter by name, relationship or return-gift status. | Review income, spending and net totals, then open the entries behind a figure. |

Runs on **Synology Container Manager** and **Ubuntu with Docker Compose** (Linux/amd64). Access it on your home network or VPN.

## Install

Before installation, check the TCP port and Docker subnets on the intended server. The guide includes read-only commands for Ubuntu and DSM and shows how to distinguish a port conflict from an exhausted Docker address pool. [Pre-install port and network checks (Chinese)](https://github.com/bujishx/gift-ledger/releases/latest/download/Install-network.zh.txt)

Download the [docker-compose.yml](https://github.com/bujishx/gift-ledger/releases/latest/download/docker-compose.yml) into a dedicated empty folder. Under `x-settings`, edit only the text inside the double quotes. Keep the indentation and the names after `&`. Set the project name (`site_name`), LAN IP (`site_ip`) and an available HTTPS port (`site_port`). Leave `site_url` as `""` for LAN-only use. For online installations the server must be able to pull the pinned images. For an offline candidate, verify and import the supplied images according to the package instructions and use the YAML supplied in that same package.

- **Ubuntu** Check that `site_name` matches the project name. With Docker Engine and the Compose plugin installed, run `docker compose up -d` in that folder.
- **Synology** Put the edited `docker-compose.yml` in a dedicated folder such as `/volume1/docker/gift-ledger-family`. Choose one installation method.

### Install or upgrade on Synology

Use the Synology command in **Install.en.md from the same release**. It registers the project in Container Manager, checks container identities before startup, verifies the website and installs web maintenance. Use a dedicated directory that only trusted administrators can modify.

For a new site, use an empty folder. Skip project creation in the GUI. For upgrades, pause writes, verify and save a full backup off the NAS, retain the original key separately and save the old YAML. Finish any maintenance tasks first. Replace the YAML in the original directory, preserving all four settings. Check the site and backup IDs before typing the project name to confirm brief downtime. Resolve unhealthy services or missing maintenance bindings before upgrading.

Run `sudo -i` in a DSM terminal. Copy the entire block from the matching release guide. Change only the example directory on the last line. The command verifies the embedded installer and the YAML template before use.

[Release files](https://github.com/bujishx/gift-ledger/releases/latest)

After success, skip the separate maintenance installation below. Configure or update the DSM startup and monitoring tasks. If interrupted, preserve the directory and backup and check this project's build log before taking further action.

**GUI alternative.** For a new site, use Container Manager → Project → Create. Select the folder and its existing YAML and use the same project name as `site_name`. Then install web maintenance separately.

**After a GUI build on Synology or a Compose build on Ubuntu**, wait for five healthy containers, then run the installation command (`install`) in the site maintenance notes. This also applies to rebuilds and upgrades. After preparing files and initializing or migrating the database, `prepare` and `initialize` wait for the installer to verify the site and stop them normally. Keep both containers. Finish installation before building again.

**Unexpected stop notification.** Check the latest build and container logs. Verify both jobs exited with code 0 without an out-of-memory termination, all three long-running services are healthy and the LAN maintenance page opens. Preserve the site and investigate missing evidence, nonzero exits, repeated restarts or unhealthy services before proceeding. Keep DSM alerts enabled.

For a second independent site on the same host, choose a different project name, another available HTTPS port and a separate empty folder. Both sites can use the same LAN IP. By default each site's data and backups are stored under its own folder.

### Find the maintenance notes and certificate

On **Ubuntu**, the default `data/` directory sits next to `docker-compose.yml`. In this example the project name is `gift-ledger-family` and the first eight characters of its instance ID are `1234abcd`.

```text
/srv/gift-ledger-family/
├── docker-compose.yml
├── data/
│   ├── gift-ledger-family-1234abcd-本站维护说明.txt
│   ├── gift-ledger-family-1234abcd-网站地址.txt
│   ├── gift-ledger-family-1234abcd-本站根证书.cer
│   └── 站主指南/
└── backups/
```

In the folder containing the YAML, use the first command to see the default data path and the second to check the `prepare` log for filenames or errors.

```sh
realpath -e ./data
docker compose logs prepare
```

If you set `GIFTLEDGER_SITE_DIR` or forgot where you installed the site, run this read-only command on Ubuntu with Docker access. It lists each project's actual data path, including stopped `prepare` containers. Match the project name before choosing a folder.

```sh
docker ps -aq --filter label=com.docker.compose.service=prepare --filter label=com.docker.compose.oneoff=False |
  xargs -r docker inspect --format '{{range .Mounts}}{{if eq .Destination "/station"}}{{index $.Config.Labels "com.docker.compose.project"}}  {{.Source}}/data{{end}}{{end}}'
```

Connect to Ubuntu over SFTP and open that directory. On **Synology**, open the project’s `data/` folder in File Station. Check the project name and instance prefix before downloading the files you need.

| File or folder | Purpose |
| --- | --- |
| 本站维护说明.txt | Read this first for the maintenance URL and commands specific to this site. Get a fresh copy after each upgrade |
| 网站地址.txt | LAN bookkeeping URL |
| 本站根证书.cer | Root certificate for client devices. Check its fingerprint before trusting it |
| 站主指南/ | Optional offline guides |

You can also read the notes on the server. **Avoid downloading or sharing the entire `data/` directory.** It also holds the database and private settings. If files are missing, check the project, mount and `prepare` log first. Keep the existing data intact. Older sites may use filenames without the prefix.

### Enable maintenance and open the site

**For Ubuntu and Synology GUI installations**, after installation or upgrade, open the newly generated maintenance notes. Run the full installation command under “安装或升级本站网页维护服务（首次安装及版本升级后执行）” in an administrator terminal on the server. Wait for “本站维护服务已就绪” and check the version on the LAN maintenance page. Ubuntu enables startup at boot automatically.

Ubuntu stores private maintenance state under `/var/lib/giftledger-maintenance`. An independent systemd timer checks it every five minutes and reports failures to the local journal and console. Startup restores missing program files only after verification. Follow the site notes to review a lost binding or a pending request.

**Synology DSM requires a boot task to start web maintenance automatically after a reboot.** Set up tasks for this site in Control Panel → Task Scheduler. Run each task as root.

- **Required for automatic startup.** Select the boot event and paste the complete `boot` script from the site maintenance notes. Keep the `install` command for installation and upgrades. Without a boot task, start maintenance manually after each reboot before using the website to back up, register a key, or restore.
- **Strongly recommended.** Run the independent health check every five minutes. It reports problems and cannot start the service. Schedule a separate daily certificate check to renew the website certificate when 30 days or less remain.
- **Optional.** Configure a recipient and test delivery before scheduling weekly backup reminders. Reminders do not create backups.

After every upgrade, replace the boot and health scripts with the complete scripts from the new site notes. Enable DSM failure notifications for both tasks and keep the exited `prepare` container.

DSM stores private maintenance state on the site's data volume. When observations expire, review pending jobs and boot task output before attempting recovery. New backup, key enrollment and restore requests are paused while the worker cannot be verified. Keep the previous files and receipts intact.

Transfer the certificate ending in `-本站根证书.cer` from that folder to your phone or Mac and compare its SHA-256 fingerprint before trusting it. The “核对公开根证书” block reads the Docker log over SSH and checks the certificate file on the server, including when the DSM log viewer is empty. A second download may have `(1)` in the filename. Match the fingerprint. Connect to your LAN or VPN, open the site, register, finish your profile and record a gift.

On a Mac, import the root certificate whose fingerprint you verified into your login keychain. In Keychain Access, double-click this site's `GiftLedger Site CA` certificate in the Certificates list. Expand Trust and set Secure Sockets Layer (SSL) to Always Trust. Close the window, confirm the change if prompted, then open the site URL. [Apple’s Keychain Access guide](https://support.apple.com/guide/keychain-access/kyca11871/mac)

Restart the server and confirm the same account still shows that gift. Contact the site owner if you forget your login name or password. The installed YAML pins the image digests, so the site owner chooses when to upgrade.

## Optional HTTPS domain for remote bookkeeping

Leave setting 4 empty for LAN-only access. For remote bookkeeping, enter the browser-facing HTTPS origin, for example `https://ledger.example.com:51888`. Enter the address inside the double quotes for `site_url`.

Keep a verified backup off the server before upgrading. Retain the existing project, site folder, LAN IP, HTTPS port and public origin. If the old site used `.env` or a startup script to supply addresses or ports, copy the effective values into the new settings before upgrading. The new template uses the quoted values directly by default. The site certificate is checked against the LAN IP and the maintenance service is bound to the LAN URL, including its port. Keep these settings unchanged during upgrades. See the [upgrade guide (Chinese)](docs/站主升级.md).

To enable or change a public origin separately, update setting 4, DNS, the proxy rule and the domain certificate together. Forward to the original LAN HTTPS address. Pin the upstream `Host` to the public domain and port, for example `ledger.example.com:51888` (443 may be omitted). Preserve the browser’s `Origin`. Expose only the proxy through your router.

Reapply the existing project and verify the same ledger entry after separate domain and LAN logins. Confirm that the public domain denies `/maintenance` and the LAN maintenance page opens. Use the LAN for maintenance, backups and restores. To disable public access, set `site_url` back to `""`, reapply the project and disable the corresponding public forwarding rule.

### Advanced reverse proxy settings

**Leave both variables empty by default.** A standard installation needs only one YAML file. Public sign-ins and registrations have separate site-wide limits. To apply additional per-IP limits, configure one of the following proxy verification methods.

| Deployment | Variable |
| --- | --- |
| DSM on the same NAS or a shared Docker gateway | `GIFTLEDGER_REVERSE_PROXY_KEY`, a secret shared by this site and its proxy |
| A separate proxy with a dedicated fixed IPv4 address | `GIFTLEDGER_REVERSE_PROXY_IP`, the TCP source IPv4 address seen by the web container and used exclusively by this proxy |

1. Set the variable in the deployment environment or in a private `.env` file alongside the YAML. For a key, run `openssl rand -hex 32` in your own terminal and use the resulting 64 lowercase hexadecimal characters as `GIFTLEDGER_REVERSE_PROXY_KEY`. For a dedicated IP, replace the example address in `GIFTLEDGER_REVERSE_PROXY_IP=192.0.2.10` with the proxy's actual source address. Keep real keys out of shared YAML files.
2. On the public proxy rule, overwrite the upstream `X-Real-IP` header with `$remote_addr`. For key verification, also overwrite `X-GiftLedger-Proxy-Key` with the same secret. On DSM, edit the custom request headers under Control Panel → Login Portal → Advanced → Reverse Proxy.
3. Save the rule, reapply the existing project and test a public login. If both variables are set, both must match. If registration or login reports an unverified source, check the peer IP, key and `X-Real-IP`. The site rejects unverified requests before checking passwords.

Public login accepts one request per second per verified IP and two per second across the site. Each limit allows two extra requests in a burst. Registrations have separate budgets at the same rates. Visitors sharing one public egress IP share a source budget. Registration, login and password confirmation share a single password verification slot. Busy responses do not count as failed passwords. Per-account and site-wide failure limits remain active. Reading and writing ledger entries use no login quota.

## Find a maintenance action

Choose **站点维护** (Site maintenance) below the registration link on the LAN ledger sign-in page or in the ledger’s About dialog. To return, choose **在新标签打开记账网站** (Open the ledger in a new tab) on the maintenance sign-in page, at the bottom left of the sidebar on desktop and tablet, at the bottom of the page on a phone, or in the maintenance About dialog. Each link opens a new tab and keeps the original tab open. The ledger and site owner sign-ins are independent.

After signing in as the site owner, open the overview for service status, backup verification, certificate expiration and available space on the backup volume. Open Registered users for login names, profile names, usage counts and recent successful sign-ins. After verifying the account holder, use the same page to look up the login name or reset the business password.

Under **Registered users** in LAN maintenance, control LAN registration independently and choose Closed, Invitation only, or Open for the public domain. A new site allows LAN registration and requires an invitation on the public domain. Each invitation expires after 48 hours, can be revoked, and is consumed only by a successful registration. Existing accounts can still sign in. Deactivating an account also ends access from signed-in devices, preserves its records and allows later reactivation. Only accounts with no profile or business data can be deleted. The public About dialog shows the product name, website version and a link to the public GitHub repository. On the public entry, the personal Backup and restore tab stays visible and disabled, with a LAN-only label.

The public Compose file pins all five images by SHA-256 digest. Once enabled or updated, the site's host maintenance service verifies the local images and adds the release version tag automatically. DSM displays the tag under Images.

Maintenance actions includes key enrollment, key recovery and rotation, backup, download and restoration to an independent empty site. About this site shows the build and site instance and the last verified full-site restore when available. Compare its instance ID with the destination site's guide when reusing an address.

## Back up and restore in a browser

1. **Sign in as the site owner.** Open the address ending in `/maintenance` in a Windows, Mac or Ubuntu desktop browser. It uses the same IP and port as the ledger. Run the command under “站主维护登录码” in the server's administrator terminal, check the project and URL and enter the short-lived code. You can also set an owner password or reset it using a fresh code.
2. **Enroll a key for this site's backups.** Both a site started from scratch and a site restored from an old backup offer “上传旧钥匙登记” (upload an existing key for enrollment) and “生成新钥匙登记” (generate and enroll a new key). Select the original key file on your computer or USB drive, such as `identity.txt` or an `.agekey` file. A key newly generated in the browser is named `key-<first 32 hex digits of the file’s SHA-256>.agekey`. Download it and select the saved file. Confirm and wait for “本站备份钥匙登记通过”. Reopen “本站备份钥匙” to see the enrolled filename and public key, compare a local key file in your browser, and check whether the site has completed a backup with verified decryption.
3. **Start a backup.** Choose “开始备份”. The button shows “等待执行” while the request is queued and “备份中” while it runs. The site briefly goes offline. Return to the same page, choose “查看备份结果”, and download the verified ZIP. Store the ZIP and its original key separately. Sign in to the ledger and check the last transaction and totals.
4. **Restore an old backup to a separate, empty site.** Use a different project name, empty directory and available port. Before registering any account, open the **target** site's maintenance page, select the source backup and its matching original key, and choose “上传并预检”. Check the source, entry count, target URL and project before entering “恢复” and confirming. Use the original account to check the restored ledger. For the first daily backup of the site restored from the old backup, choose “上传旧钥匙登记” to reuse the original key or “生成新钥匙登记” to create a new one. [Recovery guide](docs/从备份恢复.md)

**Check a backup and its original key locally.** In Site maintenance, choose **核对备份与钥匙 → 核对**, select one site backup ZIP or all five files, then select the original key and choose **开始核对**. The browser decrypts and checks the files locally without uploading them, changing the ledger or requiring key enrollment. A successful check shows the source project, completion time and backup ID. The local check supports up to 128 MiB. [Check and restore a backup (Chinese)](docs/从备份恢复.md#只核对备份与钥匙)

**Recover or change the daily backup key.** On the site maintenance page, choose the recovery or replacement action in the “管理已登记的备份钥匙” card. On DSM or Ubuntu the server administrator checks the site address, project and instance, enters the browser receiver code and returns the encrypted receipt to the same page. Confirm a recovered key by decrypting its matching backup. Under “更换今后备份的钥匙”, choose “使用已有钥匙” to use an existing file or “生成新钥匙” to generate a new one. Selecting the current key leaves its registration in place. For a different existing file, open the administrator receipt and paste the encrypted key package into the waiting administrator terminal. For a newly generated key, download and reopen the saved file. Use the confirmation code to authorize a first backup. The new key takes effect after actual decryption verification. Keep the key used for each historical backup.

If the site stays offline, use the command under “网页暂时打不开时查看本站维护任务” in its server-side maintenance notes. Use the original operation ID to check the job and follow the recovery instructions. The notes also include terminal backup commands and optional same-version desktop tools for enrollment and restoration. [Mac tools](https://github.com/bujishx/gift-ledger/releases/latest/download/mac-site-tools.zip) · [Windows tools](https://github.com/bujishx/gift-ledger/releases/latest/download/windows-site-tools.zip)

The Synology manual backup supports Container Manager 24.0.2-1543 and 24.0.2-1606. It checks the package files at startup. If this check returns `CM_vendor_file_set_unreviewed`, the task exits before stopping the site. Report the Container Manager version shown in Package Center and the run result from Task Scheduler.

**Synology backup email.** Follow the site's maintenance guide to select a recipient and set up one weekly task. Each failed full-site backup triggers an email, even if a retry succeeds. The weekly check also sends a reminder once the oldest ledger change awaiting a verified backup is at least 365 days old. Later entries keep the original deadline.

## Certificate expiry and renewal

New and renewed website HTTPS certificates are valid for **365 days**. Existing certificates keep their original expiry until renewal. Run “查看证书有效期” in the prefixed site maintenance notes to see the expiry dates of the website certificate and the site's root certificate.

**On Ubuntu**, enabling web maintenance installs a timer for this site. It checks the certificate daily at 03:15 in the server’s time zone. See “Ubuntu 自动续签网站证书” in the maintenance notes for the next scheduled check and last result.

**On Synology DSM, set up a daily task once per site.** Follow “群晖自动续签网站证书” in the maintenance notes to create and enable the task, for example at 03:15 each day. It renews the website certificate when 30 days or less remain. The website goes offline briefly during renewal. If DSM email notifications are configured, you can opt to receive task details only on failure. For immediate renewal on DSM, run “续签本站 HTTPS 证书”, then open the original URL and verify the new expiry date. [Synology Task Scheduler](https://kb.synology.com/en-ca/DSM/help/DSM/AdminCenter/system_taskscheduler?version=7)

Sites created with this release receive a root certificate valid through **31 December 9999 at 23:59:59 UTC**. Existing sites keep their original root and expiry date. Renewal uses the same site root, so devices that already trust it can continue to use the original URL. If the root has too little time left to issue a full 365-day certificate, back up and restore to a separate new site before the current website certificate expires. Verify the ledger and trust the new site's root on your devices before switching. Older installations need the release that provides these commands. [Upgrade guide](docs/站主升级.md)

Site owner references in Chinese cover [account recovery](docs/站主找回账号.md) and [upgrades and rollback](docs/站主升级.md).

The offline port and network guide and the site-specific retirement guide are in `data/站主指南/`. Save the guide ending in `-如何彻底删除本站.txt`, maintenance notes, original YAML and verified backup off the server. Store the original key separately. **Before removing the project**, keep the site's `prepare` container, verify the instance and note paths, volumes and images. Follow the manual steps for DSM or Ubuntu and run the final read-only checks. Stop on unfinished jobs, shared references or unverified items. No cleanup utility is needed.
