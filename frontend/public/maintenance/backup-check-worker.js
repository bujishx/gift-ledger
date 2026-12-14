// One isolated worker per attempt. Only progress and public receipt fields leave it.
importScripts("./vendor/age-0.3.1.min.js");
self.onmessage = async ({data}) => {
  try {
    const {checkBackup} = await import("./backup-check.js");
    const result = await checkBackup(data.files, data.key, self.age, progress => self.postMessage({progress}));
    self.postMessage({result});
  } catch (error) {
    const module = await import("./age-transfer.js").catch(() => null);
    self.postMessage({error:module && error instanceof module.KeyError ? error.message : "无法在本机完成核对，请重新打开维护页再试。"});
  } finally { self.close(); }
};
