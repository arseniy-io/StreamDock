const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { webcrypto } = require("node:crypto");
const root = path.resolve(__dirname, "..");
const { mockAlarms } = require("./extension_harness_helpers");
const pause = () => new Promise(setImmediate);
const response = (status, data = {}) => ({ status, ok: status >= 200 && status < 300, async json() { return data; } });
function storage() {
  const data = {};
  return { data, async get(keys) { return structuredClone(Object.fromEntries([keys].flat()
    .filter(key => key in data).map(key => [key, data[key]]))); },
    async set(values) { Object.assign(data, structuredClone(values)); },
    async remove(keys) { for (const key of [keys].flat()) delete data[key]; },
    async setAccessLevel() {} };
}
function testWorker(mockFetch, executeScript) {
  let now = 1800000000000, id = 0, handler, context, timers = new Map();
  const start = now;
  const local = storage(), session = storage(), listeners = {};
  const event = (key) => ({ addListener(cb) { listeners[key] = cb; } });
  const tabs = new Map();
  const chrome = { alarms: mockAlarms(),
    runtime: { id: "review-test", getURL: file => "chrome-extension://review-test/" + file,
      onInstalled: event("installed"), onStartup: event("startup"),
      onMessage: { addListener(cb) { handler = cb; } } },
    storage: { local, session },
    tabs: { onUpdated: event("tabUpdated"), onRemoved: event("tabRemoved"),
      async create() { return { id: 42 }; }, async get(tabId) { return tabs.get(tabId); } },
    action: { async setBadgeText() {}, async setBadgeBackgroundColor() {} },
    scripting: { executeScript },
    webRequest: { onBeforeSendHeaders: event("before"), onHeadersReceived: event("received"),
      onCompleted: event("completed"), onErrorOccurred: event("error") }
  };
  function boot(clearSession = false) {
    timers = new Map();
    if (clearSession) for (const key of Object.keys(session.data)) delete session.data[key];
    context = vm.createContext({ chrome, URL, AbortController, Uint8Array, atob, crypto: webcrypto,
      Date: class extends Date { static now() { return now; } },
      setTimeout(fn, ms) { timers.set(++id, { fn, due: now + ms }); return id; },
      clearTimeout(key) { timers.delete(key); },
      fetch: (url, options) => mockFetch(new URL(url), options, now - start),
      console: { ...console, error(...args) { console.error(...args); } },
      importScripts(...files) { files.forEach(load); } });
    load("background.js");
  }
  function load(file) {
    const source = path.join(root, "browser-extension", file);
    vm.runInContext(fs.readFileSync(source, "utf8"), context, { filename: source });
  }
  async function advance(ms) {
    const target = now + ms;
    await pause();
    for (let attempt = 0; attempt < 1000; attempt++) {
      const next = [...timers.entries()].sort((a, b) => a[1].due - b[1].due)[0];
      if (!next || next[1].due > target) { now = target; return; }
      const [key, { due, fn }] = next;
      now = due;
      timers.delete(key);
      fn();
      await pause();
    }
    throw new Error("Simulation did not advance");
  }
  function send(msg) {
    return new Promise(resolve => assert.equal(handler(msg, { id: chrome.runtime.id }, resolve), true));
  }
  boot();
  return { tabs, boot, advance, send, listeners, job: id => local.data.downloadJobs[id],
    alarm: () => chrome.alarms.fire("streamdock-download-queue") };
}
const direct = (name) => ({ url: "https://media.example/" + name + ".m3u8", pageTitle: name, kind: "hls" });
const add = async (worker, candidate, page = {}) => {
  const reply = await worker.send({ type: "START_DOWNLOAD", candidate: { hasAudioVideo: true, ...candidate }, page });
  assert.equal(reply.ok, true);
  return reply.jobId;
};
async function restartKeepsKnownJobsWithoutSavingCredentials() {
  let lostFirst = false, firstId, copies = 0;
  const received = [];
  const worker = testWorker((url, options) => {
    if (url.pathname === "/api/extension/download") {
      const payload = JSON.parse(options.body);
      received.push(payload);
      if (!firstId) firstId = payload.client_request_id;
      if (payload.client_request_id === firstId) copies++;
      return response(202, { task_id: payload.client_request_id });
    }
    if (url.pathname.startsWith("/api/extension/requests/")) {
      assert.ok(url.pathname.endsWith(firstId));
      return response(200, { state: "interrupted", recoverable: true });
    }
    if (url.pathname.endsWith(firstId) && copies === 1) {
      if (lostFirst) return response(404);
      return response(200, { status: "running", stage: "downloading", downloaded_bytes: 300, total_bytes: 1000 });
    }
    return response(200, { status: "completed", stage: "completed", progress: 100 });
  });
  const firstUrl = "https://www.youtube.com/watch?v=1TestClip01";
  const secondUrl = "https://www.youtube.com/watch?v=abcdefghijk";
  worker.tabs.set(2, { id: 2, url: firstUrl, title: "First" });
  worker.tabs.set(3, { id: 3, url: secondUrl, title: "Second" });
  const active = await add(worker, { source: "youtube", url: firstUrl, tabId: 2 });
  const privateJob = await add(worker, direct("private"));
  const waiting = await add(worker, { source: "youtube", url: secondUrl, tabId: 3 });
  await worker.advance(0);
  assert.equal(worker.job(active).downloadedBytes, 300);
  lostFirst = true;
  worker.boot(true);
  await worker.advance(0);
  assert.equal(worker.job(active).status, "completed");
  assert.equal(worker.job(privateJob).status, "failed");
  assert.equal(worker.job(waiting).status, "completed");
  assert.deepEqual(received.map(item => item.client_request_id), [active, active, waiting]);
  assert.equal(received[2].stream_url, secondUrl);
  assert.deepEqual(received[2].request_headers, {});
}
async function cancelAfterUnsentRequest() {
  let online = false, accepted = 0, cancelled = 0;
  const worker = testWorker((url) => {
    if (!online) throw Error("App unavailable before the request arrived");
    if (url.pathname === "/api/extension/download") {
      accepted++;
      return response(202, { task_id: "must-not-create" });
    }
    if (url.pathname.endsWith("/cancel")) {
      cancelled++;
      return response(200, { state: "cancelled" });
    }
    throw Error("Unexpected local request");
  });
  const id = await add(worker, direct("cancel-me"));
  await worker.advance(0);
  assert.equal(worker.job(id).stage, "reconnecting");
  online = true;
  const result = await worker.send({ type: "CANCEL_JOB", jobId: id });
  assert.equal(result.cancelled, true);
  assert.equal(accepted, 0);
  assert.equal(cancelled, 1);
}

async function waitForCancellationBeforeAdvancingQueue() {
  let first, cleanupFinished = false, cancelPosts = 0;
  const accepted = [];
  const worker = testWorker((url, options) => {
    if (url.pathname === "/api/extension/download") {
      const id = JSON.parse(options.body).client_request_id;
      accepted.push(id);
      return response(202, { task_id: id });
    }
    if (url.pathname.endsWith("/cancel")) {
      cancelPosts++;
      return response(200, {
        state: cancelPosts === 1 ? "cancelling" : "cancelled", task_id: first
      });
    }
    if (url.pathname === `/api/extension/requests/${first}`) {
      return response(200, {
        state: cleanupFinished ? "cancel_failed" : "cancelling", task_id: first,
        error: cleanupFinished ? "Файл открыт в другой программе" : null
      });
    }
    const id = url.pathname.split("/").at(-1);
    return response(200, { task_id: id, status: "running", stage: "saving" });
  });
  first = await add(worker, direct("saving"));
  const next = await add(worker, direct("next"));
  await worker.advance(0);
  assert.deepEqual(accepted, [first]);
  await worker.send({ type: "CANCEL_JOB", jobId: first });
  await worker.advance(1500);
  assert.equal(worker.job(first).stage, "cancelling");
  assert.deepEqual(accepted, [first]);
  assert.equal(cancelPosts, 1);
  cleanupFinished = true;
  await worker.advance(1500);
  assert.equal(worker.job(first).stage, "cancel_failed");
  assert.equal(worker.job(first).error, "Файл открыт в другой программе");
  assert.deepEqual(accepted, [first, next]);
  await worker.send({ type: "CANCEL_JOB", jobId: first });
  assert.equal(worker.job(first).status, "cancelled");
  assert.equal(cancelPosts, 2);
}
const telegramPage = "https://web.telegram.org/k/#-123";
function telegramFixture(worker) {
  worker.tabs.set(5, { id: 5, url: telegramPage });
  const info = { dcId: 2, location: { _: "inputDocumentFileLocation", id: "1" },
    size: 9, mimeType: "video/mp4", fileName: "test.mp4" };
  return { tabId: 5, kind: "video", pageUrl: telegramPage,
    url: "https://web.telegram.org/k/stream/" + encodeURIComponent(JSON.stringify(info)) };
}
async function telegramResumesAfterLongerDisconnect() {
  let offset = 0, failCalls = 0, next = 0;
  const acceptedOffsets = [];
  const worker = testWorker((url, options, time) => {
    const end = url.pathname;
    if (end === "/api/extension/browser-download") return response(202, { task_id: "telegram" });
    if (end === "/api/extension/download") { next++; return response(422); }
    if (offset === 3 && time < 17_000) throw Error("loopback unavailable");
    if (end.endsWith("/fail")) { failCalls++; return response(200, { ok: true }); }
    if (options.method === "PUT") {
      assert.equal(Number(url.searchParams.get("offset")), offset);
      acceptedOffsets.push(offset);
      offset += options.body.length;
      return response(200, { offset });
    }
    return response(200, { offset, status: offset === 9 ? "completed" : "running",
      stage: offset === 9 ? "completed" : "downloading" });
  }, async () => [{ result: { data: "AAEC", length: 3 } }]);
  const id = await add(worker, telegramFixture(worker));
  await add(worker, direct("next"));
  await worker.advance(16_000);
  assert.equal(offset, 3);
  assert.equal(next, 0);
  await worker.advance(25_000);
  assert.equal(offset, 9);
  assert.deepEqual(acceptedOffsets, [0, 3, 6]);
  assert.equal(failCalls, 0);
  assert.equal(worker.job(id).status, "completed");
  assert.equal(next, 1);
}
async function frozenTelegramTabDoesNotBlockQueue() {
  let next = 0, reads = 0;
  const worker = testWorker((url, _options, time) => {
    if (url.pathname === "/api/extension/browser-download") return response(202, { task_id: "telegram" });
    if (url.pathname === "/api/extension/download") { next++; return response(422); }
    if (url.pathname === "/api/tasks/telegram" && time >= 120_000) return response(200, { status: "failed", stage: "error" });
    return response(200, { offset: 0, status: "running", stage: "downloading" });
  }, () => { reads++; return new Promise(() => {}); });
  const id = await add(worker, telegramFixture(worker));
  await add(worker, direct("next"));
  await worker.advance(100_000);
  assert.ok(reads > 1);
  assert.equal(next, 0);
  await worker.advance(40_000);
  assert.equal(worker.job(id).status, "failed");
  assert.equal(next, 1);
}
async function lateMediaDoesNotBelongToTheNewPage() {
  const worker = testWorker(() => response(422));
  const oldStream = "https://media.example/opaque-resource";
  worker.tabs.set(9, { id: 9, url: "https://course.example/one", title: "Lesson one" });
  const oldRequest = { tabId: 9, requestId: "old-request", documentId: "doc-old", url: oldStream };
  worker.listeners.before({ ...oldRequest, requestHeaders: [] });
  worker.tabs.set(9, { id: 9, url: "https://course.example/two", title: "Lesson two" });
  worker.listeners.tabUpdated(9, { status: "loading", url: "https://course.example/two" });
  await pause();
  worker.listeners.received({ ...oldRequest, statusCode: 200, responseHeaders: [{ name: "Content-Type", value: "video/mp4" }] });
  await worker.send({ type: "SAVE_CANDIDATES", tabId: 9, pageUrl: "https://course.example/one",
    candidates: [{ url: oldStream }] });
  const listed = await worker.send({ type: "LIST_CANDIDATES", tabId: 9 });
  assert.equal(listed.candidates.length, 0);
  const queued = await worker.send({ type: "START_DOWNLOAD",
    candidate: { url: oldStream, tabId: 9, pageUrl: "https://course.example/one", hasAudioVideo: true } });
  assert.equal(queued.ok, false);

  const fresh = { tabId: 9, requestId: "new-request", url: "https://media.example/new-video" };
  worker.listeners.before({ ...fresh, requestHeaders: [] });
  worker.listeners.received({ ...fresh, statusCode: 200, responseHeaders: [{ name: "Content-Type", value: "video/mp4" }] });
  await pause();
  assert.equal((await worker.send({ type: "LIST_CANDIDATES", tabId: 9 })).candidates.length, 0);
  await worker.send({ type: "SAVE_CANDIDATES", tabId: 9, pageUrl: "https://course.example/two",
    candidates: [{ url: fresh.url, hasAudioVideo: true }] });
  const current = await worker.send({ type: "LIST_CANDIDATES", tabId: 9 });
  assert.equal(current.candidates[0].url, fresh.url);
}
(async () => {
  await restartKeepsKnownJobsWithoutSavingCredentials();
  await cancelAfterUnsentRequest();
  await waitForCancellationBeforeAdvancingQueue();
  await telegramResumesAfterLongerDisconnect();
  await frozenTelegramTabDoesNotBlockQueue();
  await lateMediaDoesNotBelongToTheNewPage();
  console.log("restart, cancellation, Telegram recovery and source selection ok");
})().catch(error => { console.error(error); process.exitCode = 1; });
