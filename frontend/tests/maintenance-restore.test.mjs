import assert from "node:assert/strict";
import test from "node:test";
import {setImmediate} from "node:timers/promises";

const nodes = new Map();
function element(id) {
  if (!nodes.has(id)) nodes.set(id, {addEventListener() {}, closest() {return {};}});
  return nodes.get(id);
}
globalThis.document = {getElementById: element};
const {setOwner} = await import("../public/maintenance/site-restore.js");

async function render(record) {
  const project = "qa";
  const data = {project, instance_id:crypto.randomUUID(), operation_id:"a".repeat(32), ...record};
  setOwner({project, request:async () => ({ok:true, status:200, json:async () => data})});
  await setImmediate();
  return element("restore-feedback").textContent;
}

test("preflight tells the owner if no key was requested or cleanup already finished", async () => {
  const failure = {state:"failed", code:"maintenance_memory_headroom_low"};
  const before = await render({...failure, cleanup:"not_started"});
  assert.match(before, /可用内存不足.*\n服务器尚未接收本次恢复钥匙/);
  assert.match(before, /重新预检/);
  assert.equal(element("restore-start").hidden, false);
  const after = await render({...failure, cleanup:"completed"});
  assert.match(after, /临时钥匙和临时资料已清理/);
  assert.doesNotMatch(after, /暂勿重复提交/);
});

test("a blocked review shows both reasons, preserves the operation and hides retry", async () => {
  const text = await render({state:"needs_review", code:"maintenance_memory_headroom_low",
    cleanup:"needs_review", cleanup_code:"restore_temporary_key_not_owned"});
  assert.match(text, /可用内存不足/);
  assert.match(text, /临时钥匙不属于本次恢复/);
  assert.match(text, /勿手动删除临时卷/);
  assert.match(text, /恢复任务 a{32}/);
  assert.doesNotMatch(text, /重试|重新预检/);
  assert.equal(element("restore-start").hidden, true);
  const old = await render({state:"needs_review", code:"restore_operation_retains_temporary_key"});
  assert.match(old, /保留了临时钥匙/);
  assert.doesNotMatch(old, /可用内存不足|已清理/);
});
