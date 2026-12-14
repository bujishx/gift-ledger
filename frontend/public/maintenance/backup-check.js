// Local-only verification. No maintenance session, upload or restore API is needed.
import {KeyError, readIdentity} from "./age-transfer.js";

const MiB = 1024 * 1024;
// Web Crypto hashes whole buffers. Bound memory before reading or inflating untrusted input.
const limit = 128 * MiB;
const tooLarge = "本机核对支持 128 MiB 以内的备份。请保留原件。若需恢复，可在独立空站使用恢复预检。";
const incomplete = "文件不全或重复。请选择一个整站备份 ZIP，或一次选齐同一目录的 5 个原文件。";
const damaged = "备份内容与校验记录不符。请检查是否混用了不同备份，或重新复制原文件。";
const badZip = "无法读取备份 ZIP。请检查文件是否完整，或改选解压后的 5 个原文件。";
const fixed = ["BUNDLE.json", "backup.json", "verify.json", "SHA256SUMS"];
const cipherPattern = /^backup-[a-f0-9]{32}\.glgui\.age$/;
const text = new TextDecoder("utf-8", {fatal:true});
const check = (ok, message = damaged) => { if (!ok) throw new KeyError(message); };
const record = obj => obj !== null && typeof obj === "object" && !Array.isArray(obj);
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const digestPattern = /^[0-9a-f]{64}$/;
const timestamp = value => typeof value === "string" && /(?:Z|[+-]\d\d:\d\d)$/.test(value) ? Date.parse(value) : NaN;
const crcTable = Uint32Array.from({length:256}, (_, n) => {
  for (let bit = 0; bit < 8; bit++) n = (n >>> 1) ^ (n & 1 ? 0xedb88320 : 0);
  return n;
});
function crc32(bytes) {
  let crc = 0xffffffff;
  for (let i = 0; i < bytes.length; i++) crc = (crc >>> 8) ^ crcTable[(crc ^ bytes[i]) & 255];
  return (crc ^ 0xffffffff) >>> 0;
}
async function sha(bytes) {
  const sum = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
  return Array.from(sum, b => b.toString(16).padStart(2, "0")).join("");
}
function json(bytes) {
  check(bytes && bytes.length <= 2 * MiB);
  try {
    const result = JSON.parse(text.decode(bytes));
    check(record(result));
    return result;
  } catch { throw new KeyError(damaged); }
}

// Read central sizes, including the small downloads whose local headers use force_zip64.
// Never extract to the filesystem. Interior recovery sets use stored entries only.
function directory(bytes, inner = false) {
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.length);
  const u16 = i => view.getUint16(i, true), u32 = i => view.getUint32(i, true);
  let end = bytes.length - 22;
  const lower = Math.max(0, end - 65535);
  while (end >= lower && (u32(end) !== 0x06054b50 || end + 22 + u16(end + 20) !== bytes.length)) end--;
  check(end >= lower && !u32(end + 4), badZip);
  const count = u16(end + 10), start = u32(end + 16);
  check(u16(end + 8) === count && count <= (inner ? 4116 : 256) &&
    start + u32(end + 12) === end && end - start <= 2 * MiB, badZip);
  const entries = new Map();
  let pos = start;
  for (let i = 0; i < count; i++) {
    check(pos + 46 <= end && u32(pos) === 0x02014b50 && !u16(pos + 34), badZip);
    const nameLength = u16(pos + 28), local = u32(pos + 42), method = u16(pos + 10);
    const packed = u32(pos + 20), size = u32(pos + 24), flags = u16(pos + 8);
    const kind = u32(pos + 38) >>> 28;
    const next = pos + 46 + nameLength + u16(pos + 30) + u16(pos + 32);
    check(next <= end && nameLength && nameLength <= 4096 && !(flags & 1) &&
      local + 30 <= start && u32(local) === 0x04034b50 &&
      u16(local + 6) === flags && u16(local + 8) === method && u16(local + 26) === nameLength, badZip);
    const name = text.decode(bytes.subarray(pos + 46, pos + 46 + nameLength));
    const offset = local + 30 + nameLength + u16(local + 28);
    check(offset + packed <= start && text.decode(bytes.subarray(local + 30, local + 30 + nameLength)) === name &&
      !entries.has(name) && !/[\0\\]/.test(name) && !name.startsWith("/") &&
      !name.split("/").some(s => s === ".." || s === "."), badZip);
    if (!name.endsWith("/")) {
      check(kind === 0 || kind === 8, badZip);
      check(method === 0 ? packed === size : !inner && method === 8, badZip);
      entries.set(name, {size, method, crc:u32(pos + 16), data:bytes.subarray(offset, offset + packed)});
    } else check(!inner, badZip);
    pos = next;
  }
  check(pos === end, badZip);
  return entries;
}

async function member(entry) {
  let bytes = entry.data;
  if (entry.method === 8) {
    const reader = new Blob([bytes]).stream().pipeThrough(new DecompressionStream("deflate-raw")).getReader();
    bytes = new Uint8Array(entry.size);
    let used = 0;
    try {
      while (true) {
        const {value, done} = await reader.read();
        if (done) break;
        check(used + value.length <= entry.size, badZip);
        bytes.set(value, used);
        used += value.length;
      }
      check(used === entry.size, badZip);
    } finally { await reader.cancel().catch(() => {}); }
  }
  check(crc32(bytes) === entry.crc, badZip);
  return bytes;
}

async function bundle(files) {
  let entries;
  if (files.length === 1 && /\.zip$/i.test(files[0].name)) {
    check(files[0].size <= limit, tooLarge);
    const all = directory(new Uint8Array(await files[0].arrayBuffer()));
    const names = [...all.keys()].filter(n => !n.split("/").includes("__MACOSX"));
    const roots = names.filter(n => n.split("/").pop() === "BUNDLE.json");
    check(roots.length === 1, incomplete);
    const folder = roots[0].slice(0, -"BUNDLE.json".length);
    entries = names.filter(n => n.slice(0, n.lastIndexOf("/") + 1) === folder)
      .map(n => [n.slice(folder.length), all.get(n)]);
  } else entries = files.map(file => [file.name, file]);
  const selected = new Map(entries);
  check(entries.length === 5 && selected.size === 5 && fixed.every(n => selected.has(n)) &&
    entries.some(([n]) => cipherPattern.test(n)) && entries.every(([, f]) => f.size > 0), incomplete);
  check(entries.reduce((sum, [, f]) => sum + f.size, 0) <= limit, tooLarge);
  const result = new Map();
  for (const [name, file] of entries) {
    check(!fixed.includes(name) || file.size <= 2 * MiB);
    result.set(name, file instanceof Blob ? new Uint8Array(await file.arrayBuffer()) : await member(file));
  }
  return result;
}

async function receipts(files) {
  const m = json(files.get("BUNDLE.json")), b = json(files.get("backup.json")), v = json(files.get("verify.json"));
  const id = m.backup_operation_id, name = "backup-" + id + ".glgui.age";
  check(m.format === "gift-ledger-backup-bundle-v1" && typeof m.protected === "boolean" &&
    typeof m.project === "string" && /^[a-z0-9][a-z0-9_-]{0,127}$/.test(m.project) &&
    typeof id === "string" && cipherPattern.test(name) && files.has(name) &&
    record(m.files) && Object.keys(m.files).length === 3 &&
    m.completed_at === v.completed_at && Number.isFinite(timestamp(m.completed_at)));
  let sums = "";
  for (const key of [...files.keys()].filter(k => k !== "SHA256SUMS").sort()) {
    const hash = await sha(files.get(key));
    if (key !== "BUNDLE.json") check(hash === m.files[key]);
    sums += hash + "  " + key + "\n";
  }
  check(sums === text.decode(files.get("SHA256SUMS")));
  for (const [row, action] of [[b,"backup"], [v,"verify"]]) {
    check(row.format === "gift-ledger-gui-v2-operation" && row.version === 1 &&
      row.success === true && row.status === "completed" && row.action === action &&
      row.operation_id === m[action + "_operation_id"] && typeof row.operation_id === "string" &&
      /^[a-f0-9]{32}$/.test(row.operation_id) && timestamp(row.started_at) <= timestamp(row.completed_at) && record(row.details));
    for (const k of ["request_sha256","started_sha256","assets_sha256","layout_sha256"]) check(digestPattern.test(row[k]));
    const d = row.details;
    check(d.readonly_restored === true && d.ciphertext === name && d.ciphertext_sha256 === m.files[name] &&
      record(d.source) && record(d.fingerprint) && record(d.app_files));
    for (const k of ["project","instance_id","server_uuid"]) check(m[k] === row[k] && row[k] === d.source[k]);
    for (const k of ["instance_id","server_uuid"]) check(/^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(row[k]));
    check(row.layout_sha256 === d.source.layout_sha256 && row.assets_sha256 === b.assets_sha256 &&
      digestPattern.test(d.source.canonical_identity_sha256));
  }
  for (const k of ["archive_sha256","fingerprint","source","app_files"]) check(same(b.details[k],v.details[k]));
  check(b.operation_id !== v.operation_id && v.details.backup_operation_id === id &&
    timestamp(b.completed_at) <= timestamp(v.started_at) && b.details.plaintext_package_validated === true &&
    b.details.sql_freeze_verified === true && v.details.package_verified === true &&
    v.details.encryption_roundtrip_verified === true && v.details.reliable_backup_verified === true);
  return {m, b, cipher:files.get(name)};
}

async function checkPlain(bytes, backup) {
  const d = backup.details;
  check(await sha(bytes) === d.archive_sha256);
  const all = directory(bytes, true), header = all.get("manifest.json");
  check(header && header.size <= MiB);
  const manifest = json(await member(header));
  check(manifest.format === "gift-ledger-gui-v2-recovery-set" && manifest.version === 1 &&
    manifest.operation_id === backup.operation_id && manifest.assets_sha256 === backup.assets_sha256 &&
    manifest.backup_type === d.backup_type && record(manifest.files) &&
    Object.keys(manifest.files).length + 1 === all.size);
  for (const field of ["source","fingerprint","app_files"]) check(same(manifest[field],d[field]));
  // Required by verify_archive in deploy/release/gui_v2/maintenance.py.
  const required = ["database.gladminbackup", "configuration/layout.json", "assets/SHA256SUMS",
    "configuration/secrets/mysql-root-password.txt", "configuration/secrets/mysql-app-password.txt",
    "configuration/secrets/jwt-secret.txt", "configuration/certs/fullchain.pem", "configuration/certs/ca-chain.pem",
    "configuration/certs/privkey.pem", "configuration/control/identity.json", "configuration/control/prepare-started.json",
    "configuration/control/prepare-completed.json", "configuration/control/initialize-started.json",
    "configuration/control/initialize-completed.json", "assets/schema_v2_s004.sql", "assets/schema_v2_s010.sql",
    "assets/schema_v2_s011.sql", "assets/verify_schema.py"];
  for (const path of required) check(all.has(path) && all.get(path).size > 0);
  check(manifest.files["assets/SHA256SUMS"]?.sha256 === backup.assets_sha256);
  for (const [name, expected] of Object.entries(manifest.files)) {
    const entry = all.get(name);
    check(name !== "manifest.json" && entry && record(expected) && entry.size === expected.size &&
      await sha(await member(entry)) === expected.sha256);
    if (name.startsWith("app-data/")) check(same(expected, manifest.app_files[name]));
  }
  check(Object.keys(manifest.app_files).every(n => n.startsWith("app-data/") && all.has(n)));
}

export async function checkBackup(files, identity, age, progress = () => {}) {
  let plain;
  try {
    progress("正在核对备份文件和校验记录…");
    const {m, b, cipher} = await receipts(await bundle(files));
    progress("正在用所选钥匙解密备份…");
    const key = await readIdentity(identity, age);
    const reader = new age.Decrypter();
    reader.addIdentity(key.secret.trim());
    try { plain = await reader.decrypt(cipher); }
    catch { throw new KeyError("未能解密。请确认选择了制作这份备份时使用的原钥匙，并检查备份是否损坏。"); }
    progress("正在检查解密后的文件完整性…");
    await checkPlain(plain, b);
    return {project:m.project, completedAt:m.completed_at, id:m.backup_operation_id};
  } catch (error) {
    if (error instanceof KeyError) throw error;
    throw new KeyError(badZip);
  } finally { plain?.fill(0); }
}
