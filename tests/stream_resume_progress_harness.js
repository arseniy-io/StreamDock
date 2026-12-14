const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

async function main() {
  const nodes = new Map();
  function element(id) {
    if (!nodes.has(id)) nodes.set(id, {
      hidden: false, disabled: false, textContent: "", style: {}, listeners: {},
      classList: { add() {}, remove() {}, toggle() {} },
      setAttribute() {}, removeAttribute() {}, replaceChildren() {}, append() {},
      addEventListener(name, handler) { this.listeners[name] = handler; }
    });
    return nodes.get(id);
  }
  let job = { id: "saved-job", taskId: "saved-task", title: "Большой ролик", updatedAt: 1,
    status: "failed", stage: "error", canResume: true, progress: 91,
    downloadedBytes: 4_100_000_000, totalBytes: 4_500_000_000 };
  let resumes = 0;
  let finishResume;
  let finishCancellation;
  let storageListener;
  const change = (patch) => {
    const previous = job;
    job = { ...job, ...patch, updatedAt: job.updatedAt + 1 };
    storageListener({ downloadJobs: { oldValue: { [job.id]: previous }, newValue: { [job.id]: job } } }, "local");
  };
  const context = vm.createContext({
    URLSearchParams, console,
    location: { search: "?job=saved-job" },
    window: { confirm() { throw new Error("Отмена выполняется одним нажатием"); }, close() {} },
    document: { querySelector: element, createElement: () => element(Symbol()) },
    chrome: { storage: { onChanged: { addListener(fn) { storageListener = fn; } } }, runtime: { sendMessage: async (message) => {
      if (message.type === "GET_JOB") return { ok: true, job: { ...job } };
      if (message.type === "APP_COMMAND") return { state: "running" };
      if (message.type === "RESUME_JOB") {
        resumes++;
        await new Promise((resolve) => { finishResume = resolve; });
        change({ status: "pending", stage: "queued", canResume: false, resumeRequested: true });
        return { ok: true, job: { ...job } };
      }
      if (message.type === "CANCEL_JOB") {
        assert.equal(message.jobId, job.id);
        await new Promise((resolve) => { finishCancellation = resolve; });
        return { ok: true, cancelled: true, job: { ...job } };
      }
      throw new Error(`Unexpected message: ${message.type}`);
    } } },
    fetch: async () => { throw new Error("Страница прогресса не должна опрашивать сервер"); }
  });
  const script = path.join(__dirname, "..", "browser-extension", "progress.js");
  vm.runInContext(fs.readFileSync(script, "utf8"), context, { filename: script });
  await new Promise(setImmediate);
  assert.equal(element("#retryButton").hidden, false);
  assert.equal(element("#retryButton").textContent, "Продолжить загрузку");
  assert.equal(element("#cancelButton").textContent, "Удалить скачанные части");
  assert.equal(element("#progressValue").textContent, "91%");
  assert.equal(element("#sourceQuality").hidden, true);
  const resuming = element("#retryButton").listeners.click();
  await new Promise(setImmediate);
  assert.equal(element("#retryButton").disabled, true);
  assert.equal(resumes, 1);
  finishResume();
  await resuming;
  assert.equal(element("#retryButton").disabled, false);
  assert.equal(job.taskId, "saved-task");
  assert.equal(job.canResume, false);
  assert.equal(element("#stageTitle").textContent, "В очереди");
  assert.equal(element("#notice").hidden, true);
  change({ status: "running", stage: "reconnecting", resumeRequested: false,
    message: "Восстанавливаем соединение с сервером видео", error: null });
  assert.equal(element("#stageTitle").textContent, "Переподключение");
  assert.equal(element("#notice").hidden, true);
  assert.equal(element("#progressValue").textContent, "91%");
  change({ status: "running", stage: "downloading", progress: 95, videoQuality: 1440 });
  assert.equal(element("#sourceQuality").hidden, false);
  assert.equal(element("#qualityValue").textContent, "1440p");
  change({ status: "completed", stage: "completed", progress: 100 });
  assert.equal(element("#progressValue").textContent, "100%");
  assert.equal(element("#qualityValue").textContent, "1440p");
  assert.equal(element("#openFolderButton").hidden, false);
  change({ status: "running", stage: "media_ready", mediaReady: true, progress: null,
    files: [{ name: "Видео.mp4", role: "video" }] });
  assert.equal(element("#resultFiles").hidden, false);
  const cancelling = element("#cancelButton").listeners.click();
  assert.equal(element("#stageTitle").textContent, "Отменяем загрузку");
  assert.equal(element("#statsGrid").hidden, true);
  assert.equal(element("#resultFiles").hidden, true);
  assert.equal(element("#openFolderButton").hidden, true);
  change({ status: "cancelled", stage: "cancelled", message: "Скачанные файлы удалены" });
  finishCancellation();
  await cancelling;
  assert.equal(element("#stageTitle").textContent, "Отменено");
  assert.equal(element("#stageMessage").textContent, "Скачанные файлы удалены");
  assert.equal(element("#cancelButton").hidden, true);
  process.stdout.write("stream resume progress flow ok\none-click cancellation flow ok\n");
}

main().catch((error) => { console.error(error); process.exitCode = 1; });
