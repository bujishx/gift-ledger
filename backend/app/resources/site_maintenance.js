"use strict";

// Only the business site's display preference is shared; maintenance credentials stay in this tab.
const themeKey = "gift-ledger-display-theme";
const systemTheme = window.matchMedia("(prefers-color-scheme: dark)");
const appearance = document.querySelector("#appearance");
let displayMode;
function readSiteTheme() {
  try { return window.localStorage.getItem(themeKey); } catch { return "system"; }
}
function applySiteTheme() {
  const system = systemTheme.matches ? "dark" : "light";
  const theme = ["light","dark"].includes(displayMode) ? displayMode : system;
  document.documentElement.dataset.theme = theme;
  appearance.querySelector("use").setAttribute("href",theme === "light" ? "#icon-sun" : "#icon-moon");
  const label = theme === "light" ? "当前浅色，切换为深色" : "当前深色，切换为浅色";
  appearance.setAttribute("aria-label",label); appearance.title = label;
}
displayMode = readSiteTheme();
applySiteTheme();
appearance.addEventListener("click",()=>{
  const next = document.documentElement.dataset.theme === "light" ? "dark" : "light";
  displayMode = next === (systemTheme.matches ? "dark" : "light") ? "system" : next;
  try { window.localStorage.setItem(themeKey,displayMode); } catch { /* Available for this tab. */ }
  applySiteTheme();
});
systemTheme.addEventListener("change", applySiteTheme);
window.addEventListener("storage",event=>{
  if (event.key === themeKey || event.key === null) { displayMode=readSiteTheme(); applySiteTheme(); }
});

const form = document.querySelector("#maintenance");
const tokenField = document.querySelector("#token");
const result = document.querySelector("#result");
const startBackup = form.querySelector('[value="backup"]');
const checkBackup = form.querySelector('[value="status"]');
const backupHelp = document.querySelector("#backup-help");
const initialBackupHelp = backupHelp.textContent;
document.querySelector("#site").textContent = location.origin;

function serviceControlIssue(code) {
  const match = /^dsm_(web|api)_registration_(missing|sync_failed|disabled|invalid)$/.exec(code);
  if (match) {
    const role = match[1] === "web" ? "Web" : "API";
    const reason = {
      missing: "缺少容器登记", sync_failed: "容器登记同步失败",
      disabled: "登记的启用状态与运行状态不符", invalid: "容器登记无法核验",
    }[match[2]];
    return "群晖 " + role + " " + reason + "。请在 Container Manager 核对本站项目和该容器，保留原容器、备份和钥匙。";
  }
  if (code === "container_manager_identity_outdated")
    return "群晖登记的 Web 或 API 编号与现有容器不符。请保留原容器，按《站主升级》核对本站登记。";
  if (["container_manager_not_ready","dsm_engine_changed","CM_vendor_file_set_unreviewed"].includes(code))
    return "无法核实群晖 Container Manager。请核对套件版本和运行状态。";
  if (["ubuntu_host_required","ubuntu_docker_not_trusted"].includes(code))
    return "无法核实本站登记的 Ubuntu Docker 环境，请管理员核对宿主机和 Docker 安装。";
  if (["restore_original_service_state_changed","service_control_identity_changed","service_control_state_changed",
       "service_control_unavailable","service_identity_changed_reenroll_required","service_not_healthy",
       "service_not_stable","database_not_running","original_service_identity_changed",
       "compose_service_missing_or_ambiguous","compose_service_identity_mismatch"].includes(code))
    return "无法核实本站原容器或运行状态。请保留现有容器，核对项目和 Web、API、数据库的健康状态。";
  return "";
}

const backupProgress = {
  queued: {button: "等待执行", title: "备份已提交，无需重复点击。", instruction: "可以关闭此页，稍后回来点「查看备份结果」。"},
  running: {button: "备份中", title: "正在备份，请稍候。", instruction: "网站恢复后，点「查看备份结果」确认是否成功。"},
};
const messages = {
  idle: "本站还没有通过维护页提交的备份。",
  succeeded: "备份已实际解密核验，服务已回到备份前的状态。",
  failed: "备份未完成。请按本站维护说明在服务器查看原因。",
  needs_review: "上次备份需要站主核对。请按本站维护说明在服务器查看后再继续。",
};

// Keep an uncertain submission's ID for a retry in this tab; never persist the owner credential.
let submission;
let backupState = "idle";
let maintenanceBlocked = false;
let backupRequest = null;
const downloadBackup = document.querySelector("#download-backup");
let verifiedBundle = null;
let activeDownload = null;
function clearDownload() {
  activeDownload?.abort();
  activeDownload = null;
  downloadBackup.disabled = false;
  verifiedBundle = null;
  downloadBackup.hidden = true;
}
function updateBackupControls() {
  const progress = backupProgress[backupState];
  const blocked = Boolean(progress) || backupState === "needs_review";
  startBackup.textContent = progress?.button || "开始备份";
  startBackup.disabled = blocked || maintenanceBlocked || Boolean(backupRequest);
  checkBackup.disabled = Boolean(backupRequest);
  checkBackup.className = blocked ? "primary" : "outline";
  backupHelp.textContent = progress ? "备份期间，记账网站会短暂离线。" : initialBackupHelp;
}

function resetBackupView() {
  backupRequest?.abort();
  backupRequest = null;
  backupState = "idle";
  submission = undefined;
  clearDownload();
  result.replaceChildren();
  updateBackupControls();
}

function backupWording(progress) {
  if (maintenanceBlocked && backupState === "queued") {
    return {title: "请求仍在排队，尚未开始备份。", instruction: "请勿重复提交。维护服务恢复后可能自动执行，请先核对原任务。"};
  }
  return progress;
}

function showBackupProgress(data, progress) {
  progress = backupWording(progress);
  const card = document.querySelector("#backup-progress").content.firstElementChild.cloneNode(true);
  card.querySelector("strong").textContent = progress.title;
  card.querySelector(".backup-instruction").textContent = progress.instruction;
  card.querySelector("[data-project]").textContent = data.project;
  card.querySelector("[data-operation]").textContent = data.operation_id;
  result.replaceChildren(card);
}

async function readOrStartBackup(backup, initial = false) {
  const credential = accessMode === "legacy" ? tokenField.value.trim() : accountSession;
  if (!credential || form.hidden || backupRequest || (backup && startBackup.disabled)) return;
  const controller = new AbortController();
  backupRequest = controller;
  updateBackupControls();
  clearDownload();
  if (!initial && !backupProgress[backupState]) {
    result.textContent = backup ? "正在向本站提交备份任务…" : "正在查看本站备份结果…";
  }
  try {
    const readStatus = () => ownerRequest(credential, "status", undefined, controller.signal);
    let response;
    if (backup && !submission) {
      const previous = await readStatus();
      if (previous.ok) {
        const current = await previous.clone().json();
        if (controller.signal.aborted) return;
        if (["idle", "succeeded", "failed"].includes(current.state)) {
          submission = {
            operation_id: crypto.randomUUID().replaceAll("-", ""),
            after_operation_id: current.operation_id,
          };
        }
      }
      if (!submission) response = previous;
    }
    if (backup && submission) {
      response = await ownerRequest(credential, "backup", submission, controller.signal);
    }
    if (!backup) response = await readStatus();
    const data = await response.json();
    if (controller.signal.aborted) return;
    if (accessMode === "owner" && [401, 403].includes(response.status)) return expiredOwnerSession();
    if (!response.ok && (response.status !== 409 || !data.state)) {
      if (response.status === 409) submission = undefined;
      if (accessMode === "owner" && response.status === 503) showAvailability({state:"unknown"});
      const reason = data.detail ?? data.error?.message;
      result.textContent = typeof reason === "string" ? reason : "无法读取维护结果，请稍后查看。";
      return;
    }
    backupState = data.state;
    if (response.status === 409 ||
        (data.operation_id === submission?.operation_id && ["succeeded", "failed"].includes(data.state))) {
      submission = undefined;
    }
    if (backupProgress[data.state]) {
      showBackupProgress(data, backupProgress[data.state]);
      return;
    }
    if (initial && data.state === "idle") return;
    const lines = [messages[data.state] || "状态暂时无法确认，请按本站维护说明在服务器查看。"];
    if (data.project) lines.push("项目 " + data.project);
    if (data.operation_id) lines.push("任务编号 " + data.operation_id);
    if (data.backup_id) lines.push("备份编号 " + data.backup_id);
    if (accessMode === "owner" && data.state === "succeeded" && data.decryption_verified) {
      if (data.download_bytes > 0 && /^[a-f0-9]{32}$/.test(data.backup_id)) {
        verifiedBundle = data.backup_id;
        downloadBackup.hidden = false;
      } else if (data.download_unavailable) {
        lines.push("服务器未能生成下载 ZIP。可以在站点目录的 backups/artifacts/ 下复制本次编号的整份备份。");
      }
    }
    const capacity = {
      backup_private_workspace_too_small: "本机可用于私密备份的内存不足。请在内存较空闲时重试，或增加内存。",
      maintenance_memory_headroom_low: "可用内存不足，服务器已为记账和数据库保留空间。请在内存较空闲时重试。",
      maintenance_memory_unavailable: "无法可靠估算可用内存。请检查服务器能否读取内存统计和内存区域水位。",
      backup_destination_space_low: "备份所在存储卷的可用空间不足。请先腾出空间，再提交备份。",
      insufficient_disk_space: "备份所在存储卷的可用空间不足。请先腾出空间，再提交备份。",
    };
    if (data.code) lines.push(serviceControlIssue(data.code) || capacity[data.code] || "原因 " + data.code);
    result.textContent = lines.join("\n");
  } catch {
    if (!controller.signal.aborted)
      result.textContent = "暂时无法联系本站。网页恢复后请先查看备份结果，或按本站维护说明在服务器查看。";
  } finally {
    if (backupRequest === controller) {
      backupRequest = null;
      updateBackupControls();
    }
  }
}
form.addEventListener("submit", (event) => {
  event.preventDefault();
  readOrStartBackup(event.submitter === startBackup);
});
tokenField.addEventListener("input", resetBackupView);

const accountHelp = document.querySelector("#account-help");
const accountList = document.querySelector("#account-list");
const accountFeedback = document.querySelector("#account-feedback");
const resetForm = document.querySelector("#reset-account");
const userSelect = document.querySelector("#account-select");
const confirmAccount = document.querySelector("#confirm-account");
const confirmText = document.querySelector("#confirm-account-text");
const password = document.querySelector("#new-password");
const repeatPassword = document.querySelector("#repeat-password");
let accountSession = null;
let accountView = 0;
let keyEnrollment;
let restoreView;

async function showRestore(token, project) {
  try {
    restoreView = await import("/maintenance/site-restore.js");
    if (accountSession === token) restoreView.setOwner({
      project, serviceControlIssue,
      request: (path, body, signal) => ownerRequest(token, path, body, signal),
      sendChunk: (path, data, signal) => fetch("/api/v1/maintenance/" + path, {
        method: "POST", headers: {Authorization: "Bearer " + token, "Content-Type": "application/octet-stream"},
        body: data, signal, credentials: "omit", cache: "no-store", redirect: "error",
      }),
      expired: expiredOwnerSession,
    });
  } catch {
    if (accountSession === token) {
      document.querySelector("#restore-inputs").hidden = true;
      document.querySelector("#restore-start").hidden = true;
      document.querySelector("#restore-feedback").textContent = "网页恢复工具暂时无法载入，请刷新重试。";
      document.querySelector("#site-restore").hidden = false;
    }
  }
}

async function showKeyEnrollment(token, project, instance) {
  try {
    keyEnrollment = await import("/maintenance/key-enrollment.js");
    if (accountSession === token) keyEnrollment.setOwner({
      project, instance,
      request: (path, body) => ownerRequest(token, path, body),
      expired: expiredOwnerSession,
    });
  } catch {
    if (accountSession === token) {
      document.querySelector("#key-feedback").textContent =
        "暂时无法载入钥匙登记工具，请刷新页面后重新登录，或按本站维护说明操作。";
      document.querySelector("#key-choices").hidden = true;
      document.querySelector("#key-enrollment").hidden = false;
    }
  }
}

function clearAccountView() {
  accountView++;
  accountHelp.querySelectorAll("button, input, select").forEach((control) => { control.disabled = false; });
  resetForm.reset();
  resetForm.hidden = true;
  userSelect.replaceChildren();
  confirmAccount.checked = false;
  confirmText.textContent = "请先选择要重置密码的业务账号。";
  accountList.replaceChildren();
  accountList.hidden = true;
  accountFeedback.textContent = "";
}

function ownerRequest(token, path, body, signal) {
  const headers = token ? {Authorization: "Bearer " + token} : {};
  const options = {headers, signal, cache: "no-store", credentials: "omit", redirect: "error"};
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    options.method = "POST";
    options.body = JSON.stringify(body);
  }
  return fetch("/api/v1/maintenance/" + path, options);
}

// The site-owner sign-in flow calls this after login and with null on logout.
// No business cookie, backup authorization code, or value read from storage can open this panel.
async function setMaintenanceOwnerSession(token) {
  resetBackupView();
  resetLocalCheck();
  document.querySelector("#backup-check").hidden = true;
  accountSession = null;
  ownerConsole.setOwner(null);
  keyEnrollment?.setOwner(null);
  restoreView?.setOwner(null);
  document.querySelector("#site-restore").hidden = true;
  document.querySelector("#key-enrollment").hidden = true;
  accountHelp.hidden = true;
  clearAccountView();
  updateOwnerView();
  if (!token) return false;
  const view = accountView;
  try {
    const response = await ownerRequest(token, "session");
    if (!response.ok) return false;
    const data = await response.json();
    if (view !== accountView || data.authenticated !== true || data.role !== "site_owner" ||
        typeof data.project !== "string" || !data.project) return false;
    accountSession = token;
    document.querySelector("#backup-check").hidden = false;
    ownerConsole.setOwner({token,project:data.project,instance:data.instance});
    showKeyEnrollment(token, data.project, data.instance);
    showRestore(token, data.project);
    accountHelp.hidden = false;
    ownerProject.textContent = "本站 " + data.project;
    updateOwnerView();
    readOrStartBackup(false, true);
    return true;
  } catch {
    return false;
  }
}

function expiredOwnerSession() {
  setMaintenanceOwnerSession(null);
  ownerFeedback.textContent = "站主登录已失效，请重新登录本站维护页。";
}

async function showAccounts(forReset) {
  clearAccountView();
  if (!accountSession) return;
  const view = accountView;
  accountFeedback.textContent = "正在读取本站业务账号…";
  try {
    const response = await ownerRequest(accountSession, "accounts");
    if (view !== accountView) return;
    if ([401, 403].includes(response.status)) return expiredOwnerSession();
    if (!response.ok) throw Error();
    const {accounts} = await response.json();
    if (view !== accountView) return;
    if (!Array.isArray(accounts) || !accounts.every((a) => a && typeof a.username === "string" &&
        a.username && typeof a.is_active === "boolean" && typeof a.is_admin === "boolean")) throw Error();
    if (!accounts.length) {
      accountFeedback.textContent = "本站还没有业务账号。";
      return;
    }
    const items = document.createDocumentFragment();
    if (forReset) items.append(new Option("请选择登录名", ""));
    for (const account of accounts) {
      const flags = (account.is_active ? "启用" : "停用") + " · " +
        (account.is_admin ? "业务管理员" : "记账用户");
      if (forReset) {
        items.append(new Option(account.username + "（" + flags + "）", account.username));
      } else {
        const row = document.createElement("li");
        const name = document.createElement("strong");
        const detail = document.createElement("small");
        name.textContent = account.username;
        detail.textContent = flags;
        row.append(name, detail);
        items.append(row);
      }
    }
    if (forReset) {
      userSelect.replaceChildren(items);
      resetForm.hidden = false;
      userSelect.focus();
      accountFeedback.textContent = "";
    } else {
      accountList.replaceChildren(items);
      accountList.hidden = false;
      accountFeedback.textContent = "本站共有 " + accounts.length + " 个业务账号。";
    }
  } catch {
    if (view === accountView) accountFeedback.textContent = "暂时无法读取账号。可按本站维护说明使用服务器命令查找登录名。";
  }
}

document.querySelector("#lookup-users").addEventListener("click", () => showAccounts(false));
document.querySelector("#choose-reset").addEventListener("click", () => showAccounts(true));
document.querySelector("#cancel-reset").addEventListener("click", clearAccountView);
userSelect.addEventListener("change", () => {
  password.value = "";
  repeatPassword.value = "";
  confirmAccount.checked = false;
  confirmText.textContent = userSelect.value
    ? "我已核实本人，确认重置「" + userSelect.value + "」的密码。"
    : "请先选择要重置密码的业务账号。";
});
resetForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!accountSession || resetForm.hidden || !resetForm.reportValidity()) return;
  if (password.value !== repeatPassword.value) {
    accountFeedback.textContent = "两次输入的新密码不同，请重新核对。";
    repeatPassword.focus();
    return;
  }
  const target = userSelect.value;
  const view = accountView;
  const controls = [...accountHelp.querySelectorAll("button, input, select")];
  controls.forEach((control) => { control.disabled = true; });
  accountFeedback.textContent = "正在为「" + target + "」重置密码…";
  try {
    const request = ownerRequest(accountSession, "accounts/reset-password", {
      username: target, new_password: password.value,
    });
    password.value = "";
    repeatPassword.value = "";
    confirmAccount.checked = false;
    const response = await request;
    if (view !== accountView) return;
    if ([401, 403].includes(response.status)) return expiredOwnerSession();
    if (response.ok) {
      clearAccountView();
      accountFeedback.textContent = "「" + target + "」的密码已重置。请让本人用原登录名和新密码登录。";
    } else if ([400, 422].includes(response.status)) {
      accountFeedback.textContent = "新密码未通过校验，请重新输入符合本站要求的密码。";
    } else if (response.status === 404) {
      accountFeedback.textContent = "这个业务账号或密码重置入口当前不可用，请重新查看登录名。";
    } else {
      throw Error();
    }
  } catch {
    if (view === accountView) accountFeedback.textContent = "未能确认重置结果，请先与本人核对新密码能否登录。";
  } finally {
    if (view === accountView) controls.forEach((control) => { control.disabled = false; });
  }
});
const ownerAccess = document.querySelector("#owner-access");
const ownerLogin = document.querySelector("#owner-login");
const ownerMethod = document.querySelector("#owner-method");
const ownerCredential = document.querySelector("#owner-credential");
const ownerFeedback = document.querySelector("#owner-feedback");
const ownerProject = document.querySelector("#owner-project");
const ownerSecurity = document.querySelector("#owner-security");
const ownerPasswordForm = document.querySelector("#owner-password");
const passwordAction = document.querySelector("#owner-password-action");
const settingCode = document.querySelector("#owner-setting-code");
const ownerNew = document.querySelector("#owner-new-password");
const ownerRepeat = document.querySelector("#owner-repeat-password");
const retryAccess = document.querySelector("#retry-access");
let accessMode = "loading";
let loginBusy = false;
let loginVersion = 0;

function updateOwnerView() {
  const legacy = accessMode === "legacy";
  ownerAccess.hidden = accessMode !== "owner";
  form.hidden = !(legacy || (accessMode === "owner" && accountSession));
  tokenField.disabled = !legacy;
  document.querySelector("#legacy-owner-field").hidden = !legacy;
  ownerLogin.hidden = Boolean(accountSession);
  document.querySelector("#owner-current").hidden = !accountSession;
  if (!accountSession) {
    ownerProject.textContent = "";
    result.textContent = "";
    submission = undefined;
  }
}

async function loadAccessMethods() {
  accessMode = "loading";
  updateOwnerView();
  retryAccess.hidden = true;
  ownerFeedback.textContent = "正在读取本站登录方式…";
  try {
    const response = await ownerRequest(null, "access-methods");
    if (response.status === 404) {
      accessMode = "legacy";
    } else {
      if (!response.ok) throw Error();
      const data = await response.json();
      if (data.default !== "code" || data.username_required !== false ||
          !Array.isArray(data.methods) || !data.methods.includes("code") ||
          !data.methods.includes("password")) throw Error();
      accessMode = "owner";
    }
    ownerFeedback.textContent = "";
  } catch {
    accessMode = "unavailable";
    ownerFeedback.textContent = "暂时无法读取本站登录方式。请稍后重试，或按本站维护说明从服务器查看。";
    retryAccess.hidden = false;
  }
  updateOwnerView();
}

function updateLoginMethod() {
  ownerCredential.value = "";
  const code = ownerMethod.value === "code";
  document.querySelector("#credential-label").textContent = code ? "本站短时码" : "站主密码";
  document.querySelector("#login-help").textContent = code
    ? "请打开服务器项目 data 中的“本站维护说明.txt”，按说明取得短时码。新版文件名以本站项目名和实例短号开头。"
    : "输入为本站设置的站主密码。忘记密码时，可用服务器新签发的短时码重新设置。";
}

function updatePasswordAction() {
  const disable = passwordAction.value === "disable";
  ownerNew.value = "";
  ownerRepeat.value = "";
  settingCode.value = "";
  ownerNew.disabled = disable;
  ownerRepeat.disabled = disable;
  document.querySelector("#owner-password-fields").hidden = disable;
  document.querySelector("#owner-set-password").textContent = disable
    ? "确认关闭站主密码登录" : "保存新站主密码";
}

async function signIn(path, body, successMessage) {
  if (accessMode !== "owner" || loginBusy) return;
  const version = ++loginVersion;
  loginBusy = true;
  const buttons = ownerAccess.querySelectorAll("button");
  buttons.forEach((button) => { button.disabled = true; });
  ownerFeedback.textContent = "正在向本站验证…";
  try {
    const response = await ownerRequest(null, path, body);
    if (version !== loginVersion) return;
    if (!response.ok) {
      const errors = {
        401: "验证失败，请核对本站短时码或站主密码。",
        403: "验证失败，请核对本站地址和凭据。已用过或到期的短时码需要重新签发。",
        422: "输入未通过校验，请核对短时码和密码要求。",
        429: "尝试次数较多，请稍后再试。",
      };
      ownerFeedback.textContent = errors[response.status] || "本站暂时无法验证，请稍后重试。";
      return;
    }
    const data = await response.json();
    if (version !== loginVersion) return;
    if (data.role !== "site_owner" || typeof data.token !== "string" || !data.token ||
        !await setMaintenanceOwnerSession(data.token)) throw Error();
    if (version !== loginVersion) return;
    ownerPasswordForm.reset();
    updatePasswordAction();
    ownerSecurity.open = false;
    ownerFeedback.textContent = successMessage;
  } catch {
    if (version === loginVersion) {
      ownerFeedback.textContent = "未能确认站主会话。请重新登录，已使用的短时码需在服务器重新签发。";
    }
  } finally {
    if (version === loginVersion) {
      loginBusy = false;
      buttons.forEach((button) => { button.disabled = false; });
    }
  }
}

ownerMethod.addEventListener("change", updateLoginMethod);
passwordAction.addEventListener("change", updatePasswordAction);
retryAccess.addEventListener("click", loadAccessMethods);
ownerLogin.addEventListener("submit", (event) => {
  event.preventDefault();
  if (loginBusy || !ownerLogin.reportValidity()) return;
  const method = ownerMethod.value;
  const credential = method === "code" ? ownerCredential.value.trim() : ownerCredential.value;
  ownerCredential.value = "";
  signIn("login", {method, credential}, "");
});
ownerPasswordForm.addEventListener("submit", (event) => {
  event.preventDefault();
  if (loginBusy || !ownerPasswordForm.reportValidity()) return;
  const disable = passwordAction.value === "disable";
  if (!disable && ownerNew.value !== ownerRepeat.value) {
    ownerFeedback.textContent = "两次输入的新站主密码不同，请重新核对。";
    ownerRepeat.focus();
    return;
  }
  const body = {code: settingCode.value.trim(), new_password: disable ? null : ownerNew.value};
  settingCode.value = "";
  ownerNew.value = "";
  ownerRepeat.value = "";
  signIn("owner-password", body, disable ? "已关闭密码登录，可用短时码登录本站。" : "本站的站主密码已保存。");
});
document.querySelector("#owner-logout").addEventListener("click", async () => {
  const token = accountSession;
  if (!token) return;
  const version = ++loginVersion;
  await setMaintenanceOwnerSession(null);
  ownerFeedback.textContent = "正在退出站主登录…";
  try {
    const response = await ownerRequest(token, "logout", {});
    if (version === loginVersion)
      ownerFeedback.textContent = response.ok ? "已退出站主登录。" : "本页会话已清除，服务器未确认退出。";
  } catch {
    if (version === loginVersion) ownerFeedback.textContent = "本页会话已清除，服务器未确认退出。";
  }
});
window.addEventListener("pagehide", () => {
  ++loginVersion;
  loginBusy = false;
  ownerAccess.querySelectorAll("button").forEach((button) => { button.disabled = false; });
  ownerLogin.reset();
  updateLoginMethod();
  tokenField.value = "";
  ownerPasswordForm.reset();
  updatePasswordAction();
  ownerSecurity.open = false;
  ownerFeedback.textContent = "";
  setMaintenanceOwnerSession(null);
});
function showAvailability(health) {
  const warning = document.querySelector("#maintenance-warning");
  maintenanceBlocked = Boolean(health && health.state !== "ready");
  warning.hidden = !maintenanceBlocked;
  const names = ["restore-start", "restore-confirm", "key-old", "key-new", "key-confirm",
    "lifecycle-prepare", "lifecycle-recover"];
  for (const id of names) document.querySelector("#" + id).inert = maintenanceBlocked;
  updateBackupControls();
  if (backupState === "queued" && result.querySelector(".backup-progress")) {
    const copy = backupWording(backupProgress.queued);
    result.querySelector(".backup-progress strong").textContent = copy.title;
    result.querySelector(".backup-instruction").textContent = copy.instruction;
  }
  const reason = document.querySelector("#maintenance-reason");
  const advice = document.querySelector("#maintenance-advice");
  reason.textContent = advice.textContent = "";
  if (!maintenanceBlocked) return;
  const reasons = {
    stale: "维护服务采样已过期", offline: "维护服务已停止", review: "维护任务需要管理员核对",
    clock: "服务器采样时间异常", checking: "正在检查维护服务…",
  };
  reason.textContent = reasons[health.state] || "暂时无法核实维护服务状态";
  const last = health.sampled_at ? "上次采样成功时间 " + new Date(health.sampled_at).toLocaleString("zh-CN", {hour12:false}) + "。" : "";
  const queue = health.backup_state === "queued" ? "原备份仍在排队，尚未执行，请勿重复提交。" : "";
  if (health.state === "review") {
    advice.textContent = last + queue + "有任务尚未核对，已暂停新备份、钥匙登记和恢复。请查看原任务的提示，按《本站维护说明》在服务器核对原编号。请勿重复提交。";
    return;
  }
  advice.textContent = health.state === "checking" ? "" : last + queue +
    "已暂停新备份、钥匙登记和恢复。可以查询原任务。若刚开机或有任务正在运行，请稍后复查。持续异常时，请按《本站维护说明》检查开机任务与维护服务。";
}
const ownerConsole = createOwnerConsole({request:ownerRequest, expired:expiredOwnerSession, showAvailability});
const resetLocalCheck = setupLocalCheck();
loadAccessMethods();

downloadBackup.addEventListener("click", async () => {
  const id = verifiedBundle;
  const token = accountSession;
  if (!id || !token || activeDownload) return;
  const controller = new AbortController();
  const signal = controller.signal;
  const current = () => !signal.aborted && activeDownload === controller && token === accountSession && id === verifiedBundle;
  activeDownload = controller;
  downloadBackup.disabled = true;
  let sink;
  try {
    const filename = id + ".zip";
    const picker = typeof window.showSaveFilePicker === "function" ?
      await window.showSaveFilePicker({suggestedName: filename}) : null;
    if (!current()) return;
    const response = await ownerRequest(token, "backups/" + id + "/download", undefined, signal);
    if (!current()) return;
    if (response.status === 401 || response.status === 403) return expiredOwnerSession();
    if (!response.ok) throw new Error();
    if (picker) {
      sink = await picker.createWritable();
      await response.body.pipeTo(sink, {signal});
    } else {
      const blob = await response.blob();
      if (!current()) return;
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = filename;
      link.hidden = true;
      document.body.append(link);
      try { link.click(); } finally {
        link.remove();
        setTimeout(() => URL.revokeObjectURL(url), 60000);
      }
    }
    if (current()) result.textContent = "备份文件 " + filename + " 已交给浏览器保存。请将原钥匙与备份分开保管。";
  } catch (error) {
    if (sink) await sink.abort().catch(() => {});
    if (current() && error.name !== "AbortError") {
      result.textContent = "下载未完成。可以重新下载，或在本站 backups/artifacts/ 下复制编号为 " + id + " 的目录。";
    }
  } finally {
    if (activeDownload === controller) {
      activeDownload = null;
      downloadBackup.disabled = false;
    }
  }
});

// This card never receives a session token or a request callback.
function setupLocalCheck() {
  const el = name => document.querySelector("#check-" + name);
  const files = el("files"), key = el("key"), run = el("run"), status = el("status");
  const defaults = {files:el("files-label").textContent, key:el("key-label").textContent};
  let worker;
  function controls() {
    for (const field of ["files", "key"]) {
      const input = el(field), label = el(field + "-label");
      const count = input.files?.length || 0;
      input.disabled = el("pick-" + field).disabled = !!worker;
      label.textContent = count > 1 ? "已选择 " + count + " 个文件" : count ? input.files[0].name : defaults[field];
      label.title = count === 1 ? input.files[0].name : "";
      label.toggleAttribute("data-selected", count > 0);
    }
    run.disabled = !!worker || !files.files.length || !key.files.length;
    run.textContent = worker ? "正在核对…" : "开始核对";
    el("close").textContent = worker ? "取消并收起" : "收起";
  }
  function show(message = "", result = null, failed = false) {
    el("message").textContent = message;
    el("details").hidden = !result;
    el("project").textContent = result?.project || "";
    el("date").textContent = result ? new Date(result.completedAt).toLocaleString("zh-CN", {hour12:false}) : "";
    // Keep all digits selectable without stranding a few on the last line.
    el("id").textContent = "";
    if (result) el("id").append(result.id.slice(0, 16), document.createElement("wbr"), result.id.slice(16));
    status.className = failed ? "check-error" : result ? "key-state verified" : "key-state";
    status.hidden = !message;
  }
  function clear() {
    worker?.terminate();
    worker = null;
    files.value = key.value = "";
    controls();
  }
  function collapse() {
    clear();
    show();
    el("body").hidden = true;
    el("open").hidden = false;
    el("open").setAttribute("aria-expanded", "false");
  }
  for (const field of ["files", "key"]) {
    el("pick-" + field).addEventListener("click", () => el(field).click());
    el(field).addEventListener("change", () => { show(); controls(); });
  }
  el("open").addEventListener("click", () => {
    controls();
    el("body").hidden = false;
    el("open").hidden = true;
    el("open").setAttribute("aria-expanded", "true");
    el("pick-files").focus({preventScroll:true});
  });
  el("close").addEventListener("click", () => { collapse(); el("open").focus(); });
  run.addEventListener("click", () => {
    if (worker || run.disabled) return;
    const fail = () => {
      clear();
      show("本机核对工具未能运行。请重新打开维护页，或换用新版浏览器。", null, true);
    };
    try {
      show("正在准备本机核对…");
      const job = worker = new Worker("/maintenance/backup-check-worker.js");
      job.onerror = job.onmessageerror = () => { if (worker === job) fail(); };
      job.onmessage = ({data}) => {
        if (worker !== job) return;
        if (data.progress) return show(data.progress);
        clear();
        if (data.result) show("核对通过，钥匙匹配，备份完整。", data.result);
        else show(data.error, null, true);
      };
      job.postMessage({files:[...files.files], key:key.files[0]});
      controls();
    } catch { fail(); }
  });
  return collapse;
}
