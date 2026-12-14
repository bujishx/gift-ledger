import assert from "node:assert/strict";
import {createHash, randomUUID} from "node:crypto";
import {readFileSync} from "node:fs";
import test from "node:test";
import {runInThisContext} from "node:vm";
import {crc32, deflateRawSync} from "node:zlib";
import {checkBackup} from "../public/maintenance/backup-check.js";

const vendor = readFileSync(new URL("../public/maintenance/vendor/age-0.3.1.min.js", import.meta.url));
const age = runInThisContext("(function(){" + vendor.toString() + "\nreturn age;})()");
const sha = bytes => createHash("sha256").update(bytes).digest("hex");
const json = data => Buffer.from(JSON.stringify(data, (_, value) =>
  value && typeof value === "object" && !Array.isArray(value)
    ? Object.fromEntries(Object.keys(value).sort().map(k => [k, value[k]])) : value) + "\n");
const id = () => randomUUID().replaceAll("-", "");
const file = (data, name) => new File([data], name);

// Real age encryption and both ZIP encodings. No external commands, servers or private fixtures.
function zip(files, compress = false) {
  let offset = 0;
  const local = [], central = [];
  for (const [name, data] of Object.entries(files)) {
    const filename = Buffer.from(name), body = compress ? deflateRawSync(data) : data;
    const head = Buffer.alloc(30);
    head.writeUInt32LE(0x04034b50);
    head.writeUInt16LE(20, 4);
    head.writeUInt16LE(compress ? 8 : 0, 8);
    head.writeUInt32LE(crc32(data), 14);
    head.writeUInt32LE(body.length, 18);
    head.writeUInt32LE(data.length, 22);
    head.writeUInt16LE(filename.length, 26);
    const entry = Buffer.alloc(46);
    entry.writeUInt32LE(0x02014b50);
    head.copy(entry, 6, 4, 30);
    entry.writeUInt32LE(offset, 42);
    central.push(entry, filename);
    local.push(head, filename, body);
    offset += head.length + filename.length + body.length;
  }
  const end = Buffer.alloc(22);
  end.writeUInt32LE(0x06054b50);
  end.writeUInt16LE(central.length / 2, 8);
  end.writeUInt16LE(central.length / 2, 10);
  end.writeUInt32LE(Buffer.concat(central).length, 12);
  end.writeUInt32LE(offset, 16);
  return Buffer.concat([...local, ...central, end]);
}

export async function sample({corruptInner = false, mismatchedSource = false, missingFile = false} = {}) {
  const secret = await age.generateIdentity();
  const key = file("# local fixture\r\n" + secret + "\r\n", "identity.txt");
  const site = {project:"family-test", instance_id:randomUUID(), server_uuid:randomUUID()};
  const completed_at = "2026-12-14T01:02:03.456789+00:00";
  const backup_operation_id = id(), verify_operation_id = id();
  const source = {...site, layout_sha256:sha("layout"), canonical_identity_sha256:sha("identity"),
    engine_identity_verified:false, applications_stopped_verified:false};
  const assets_sha256 = sha("assets/SHA256SUMS"), backup_type = "manual";
  const members = Object.fromEntries(["database.gladminbackup","configuration/layout.json",
    ...["mysql-root-password.txt","mysql-app-password.txt","jwt-secret.txt"].map(n=>"configuration/secrets/"+n),
    ...["fullchain.pem","ca-chain.pem","privkey.pem"].map(n=>"configuration/certs/"+n),
    ...["identity","prepare-started","prepare-completed","initialize-started","initialize-completed"].map(n=>"configuration/control/"+n+".json"),
    ...["SHA256SUMS","schema_v2_s004.sql","schema_v2_s010.sql","schema_v2_s011.sql","verify_schema.py"].map(n=>"assets/"+n),
    "app-data/photo.jpg"].map(n => [n, Buffer.from(n)]));
  if (missingFile) delete members["configuration/control/identity.json"];
  const hashes = Object.fromEntries(Object.entries(members).map(([n, bytes]) => [n, {size:bytes.length, sha256:sha(bytes)}]));
  const shared = {source, fingerprint:{tables:{gift_records:{rows:7}}}, app_files:{"app-data/photo.jpg":hashes["app-data/photo.jpg"]}};
  const header = {format:"gift-ledger-gui-v2-recovery-set", version:1, created_at:completed_at, application_version:"1.5.0",
    operation_id:backup_operation_id, backup_type, assets_sha256, ...shared, files:hashes};
  if (mismatchedSource) header.source = {...source, project:"other"};
  if (corruptInner) members["database.gladminbackup"].fill(42);
  const plain = zip({...members, "manifest.json":json(header)});
  const encrypt = new age.Encrypter();
  encrypt.addRecipient(await age.identityToRecipient(secret));
  const cipher = await encrypt.encrypt(plain);
  const ciphertext = "backup-" + backup_operation_id + ".glgui.age";
  const receipt = {format:"gift-ledger-gui-v2-operation", version:1, status:"completed", success:true,
    ...site, assets_sha256, layout_sha256:source.layout_sha256, completed_at, started_at:completed_at,
    started_sha256:sha("start"), request_sha256:sha("request")};
  const details = {...shared, ciphertext, ciphertext_sha256:sha(cipher), archive_sha256:sha(plain),
    readonly_restored:true, readonly_before:false, applications_stopped_verified:false, restore_verified:false,
    automatic_backup_configured:false, offsite_configured:false};
  const backup = {...receipt, action:"backup", operation_id:backup_operation_id, details:{...details, backup_type,
    plaintext_package_validated:true, sql_freeze_verified:true, schema_revision:"test",
    reliable_backup_verified:false, encryption_roundtrip_verified:false}};
  const verify = {...receipt, action:"verify", operation_id:verify_operation_id, details:{...details,
    backup_operation_id, package_verified:true, reliable_backup_verified:true, encryption_roundtrip_verified:true}};
  const raw = {[ciphertext]:cipher, "backup.json":json(backup), "verify.json":json(verify)};
  const meta = {format:"gift-ledger-backup-bundle-v1", ...site, backup_operation_id, verify_operation_id,
    protected:false, completed_at, files:Object.fromEntries(Object.entries(raw).map(([k,v]) => [k,sha(v)]))};
  raw["BUNDLE.json"] = json(meta);
  raw.SHA256SUMS = Buffer.from(Object.keys(raw).sort().map(k => sha(raw[k]) + "  " + k + "\n").join(""));
  const parts = Object.entries(raw).map(([name, bytes]) => file(bytes, name));
  return {key, parts, raw, stored:file(zip(raw), "backup.zip"),
    expected:{project:site.project, completedAt:completed_at, id:backup_operation_id}};
}

test("local check decrypts all five files, an original ZIP, and a compressed backup folder", async () => {
  const {parts, raw, key, stored, expected} = await sample();
  const folder = Object.fromEntries(Object.entries(raw).map(([n,b]) => ["old/" + n, b]));
  for (const files of [parts.reverse(), [stored], [file(zip(folder,true),"backup.ZIP")]]) {
    const stages = [];
    assert.deepEqual(await checkBackup(files, key, age, stage => stages.push(stage)), expected);
    assert.equal(stages.length, 3);
  }
});

test("local check distinguishes incomplete, damaged, mixed and undecryptable selections", async () => {
  const {parts, raw, key, stored} = await sample();
  const wrong = file(await age.generateIdentity(),"old.agekey");
  const check = (files, pattern, chosen = key) => assert.rejects(checkBackup(files, chosen, age), pattern);
  await check(parts, /未能解密/, wrong);
  await check([stored], /只含一把/, file("invalid","identity.txt"));
  await check(parts.slice(1), /文件不全/);
  await check([...parts.slice(1),parts[1]], /文件不全/);
  await check([file(zip({...raw,"extra/BUNDLE.json":raw["BUNDLE.json"]}),"two.zip")], /文件不全/);
  await check([file(zip({...raw,"../other":Buffer.from("x")}),"bad.zip")], /无法读取/);
  await check([file(stored.slice(0,-4),"short.zip")], /无法读取/);
  await check([file("different",parts[0].name), ...parts.slice(1)], /校验记录/);
  await check([...parts.slice(0,4),file("x","SHA256SUMS")], /校验记录/);
  await check([{name:"huge.zip",size:129*1024*1024}], /128 MiB/);
});

test("outer receipts alone cannot pass a changed database or foreign encrypted source", async () => {
  for (const opts of [{corruptInner:true},{mismatchedSource:true},{missingFile:true}]) {
    const {parts, key} = await sample(opts);
    await assert.rejects(checkBackup(parts, key, age), /校验记录/);
  }
});
