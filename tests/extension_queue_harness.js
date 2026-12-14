const assert = require("node:assert/strict");
const { webcrypto: crypto } = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { mockAlarms } = require("./extension_harness_helpers");

function storageArea() {
  const data = {};
  return {
    data,
    async get(keys) {
      return structuredClone(Object.fromEntries((Array.isArray(keys) ? keys : [keys])
        .filter((key) => key in data).map((key) => [key, data[key]])));
    },
    async set(values) { Object.assign(data, structuredClone(values)); },
    async remove(keys) { for (const key of [keys].flat()) delete data[key]; },
    async setAccessLevel() {}
  };
}

async function main() {
  let now = 1_800_000_000_000, timerId = 0;
  const timers = new Map();
  const flush = () => new Promise(setImmediate);
  async function advance(ms) {
    const target = now + ms;
    await flush();
    for (let count = 0; count < 500; count += 1) {
      const next = [...timers].sort((a, b) => a[1].at - b[1].at)[0];
      if (!next || next[1].at > target) {
        now = target;
        return;
      }
      const [id, { at, fn }] = next;
      now = at;
      timers.delete(id);
      fn();
      await flush();
    }
    throw new Error("Очередь зациклилась без паузы");
  }

  const local = storageArea(), session = storageArea();
  const backend = new Map(), accepted = [], attempts = [], polls = [];
  const tabData = new Map();
  const progressTabs = [];
  const telegramPage = "https://web.telegram.org/k/#-123";
  const slot = (addListener = () => {}) => ({ addListener });
  let handler, loseFirstReply = true, statusFailures = 2, overlap = false;
  const response = (status, body) => ({ status, ok: status < 400, async json() { return body; } });

  const chrome = {
    alarms: mockAlarms(),
    runtime: { id: "test-extension", getURL: (file) => `chrome-extension://test-extension/${file}`,
      onInstalled: slot(), onStartup: slot(), onMessage: slot((listener) => { handler = listener; }) },
    storage: { local, session },
    tabs: { onUpdated: slot(), onRemoved: slot(), async get(id) { return tabData.get(id); },
      async query() { return progressTabs; },
      async create(options) {
        const tab = { id: 55 + progressTabs.length, ...options };
        progressTabs.push(tab);
        return tab;
      },
      async update(id, options) {
        const tab = progressTabs.find(item => item.id === id);
        Object.assign(tab, options);
        return tab;
      } },
    webRequest: { onBeforeSendHeaders: slot(), onHeadersReceived: slot(), onCompleted: slot(), onErrorOccurred: slot() },
    scripting: { async executeScript({ args }) {
      assert.equal(args[3], telegramPage);
      return [{ result: { data: "AAEC", length: 3 } }];
    } }
  };
  async function mockFetch(url, options) {
    const endpoint = new URL(url);
    const receipt = endpoint.pathname.match(/^\/api\/extension\/requests\/([^/]+)(\/cancel)?$/);
    if (receipt) {
      const task = backend.get(receipt[1]);
      if (task) return response(200, { state: task.status === "running" ? "active" : task.status, task_id: receipt[1] });
      return response(200, { state: receipt[2] ? "cancelled" : "missing" });
    }
    if (["/api/extension/download", "/api/extension/browser-download"].includes(endpoint.pathname)) {
      const payload = JSON.parse(options.body);
      const id = payload.client_request_id;
      attempts.push({ id, at: now });
      if (payload.title === "access denied") return response(422, { detail: "Нет доступа" });
      if (payload.title === "broken job") return response(500, { detail: "Task-specific failure" });
      if (!backend.has(id)) {
        overlap ||= [...backend.values()].some((task) => task.status === "running");
        backend.set(id, { status: "running", stage: "downloading", progress: 25, offset: 0 });
        accepted.push(id);
      }
      if (loseFirstReply) {
        loseFirstReply = false;
        throw new Error("POST accepted, response lost");
      }
      return response(202, { task_id: id });
    }
    const id = endpoint.pathname.split("/").at(-1);
    const task = backend.get(id);
    if (endpoint.pathname.startsWith("/api/tasks/")) {
      polls.push({ id, at: now });
      if (statusFailures > 0) {
        statusFailures -= 1;
        throw new Error("Temporary loopback disconnect");
      }
      return response(200, task);
    }
    assert.ok(endpoint.pathname.startsWith("/api/extension/browser-download/") && task);
    if (options.method === "PUT") {
      assert.equal(Number(endpoint.searchParams.get("offset")), task.offset);
      task.offset += options.body.length;
    }
    return response(200, task);
  }
  function bootWorker() {
    timers.clear();
    const context = vm.createContext({
      chrome, URL, crypto, AbortController, atob, Uint8Array, console,
      Date: class extends Date { static now() { return now; } },
      setTimeout(fn, delay) { timers.set(++timerId, { at: now + delay, fn }); return timerId; },
      clearTimeout(id) { timers.delete(id); },
      fetch: mockFetch,
      importScripts(...files) { files.forEach(load); }
    });
    function load(file) {
      vm.runInContext(fs.readFileSync(path.join(__dirname, "..", "browser-extension", file), "utf8"), context);
    }
    load("background.js");
  }
  bootWorker();
  const message = (input) => new Promise((resolve) => {
    assert.equal(handler(input, { id: chrome.runtime.id }, resolve), true);
  });
  const add = (candidate, page = {}) => message({ type: "START_DOWNLOAD", candidate: { hasAudioVideo: true, ...candidate }, page });
  const direct = (name, kind = "hls") => ({
    url: `https://video.example/${name}/${kind === "dash" ? "manifest.mpd" : "master.m3u8"}`,
    pageTitle: name, kind, requestHeaders: { Cookie: "session=mock-secret" }
  });
  const youtube = "https://www.youtube.com/watch?v=1TestClip01";
  tabData.set(2, { id: 2, url: youtube, title: "YouTube" });
  tabData.set(3, { id: 3, url: "https://www.instagram.com/reel/Example_123/" });
  tabData.set(4, { id: 4, url: telegramPage });
  const telegramInfo = { dcId: 2, location: { _: "inputDocumentFileLocation", id: "1" },
    size: 3, mimeType: "video/mp4", fileName: "telegram.mp4" };
  const telegramUrl = `https://web.telegram.org/k/stream/${encodeURIComponent(JSON.stringify(telegramInfo))}`;
  const requests = await Promise.all([
    add(direct("first")), add({ url: youtube, kind: "video", source: "youtube", tabId: 2 }),
    add({ url: "https://www.instagram.com/reel/Example_123/", kind: "video", source: "instagram", tabId: 3 }),
    add({ url: telegramUrl, tabId: 4, kind: "video" }, { url: telegramPage }),
    ...Array.from({ length: 6 }, (_, i) => add(direct(`video-${i}`, i % 2 ? "dash" : "hls")))
  ]);
  assert.ok(requests.every(({ ok }) => ok));
  const ids = requests.map(({ jobId }) => jobId);
  assert.ok(requests.every(({ progressOpened }) => progressOpened));
  assert.equal(progressTabs.length, 1, "быстрые добавления используют одну вкладку прогресса");
  assert.equal(new URL(progressTabs[0].url).searchParams.get("job"), ids.at(-1));
  const job = (id) => local.data.downloadJobs[id];
  const queuedCancellation = await add(direct("remove-from-queue"));
  const denied = await add(direct("access denied"));
  const broken = await add(direct("broken job"));
  const tail = await add(direct("last"));
  assert.equal(Object.keys(local.data.downloadJobs).length, 14);
  assert.equal((await message({ type: "CANCEL_JOB", jobId: queuedCancellation.jobId })).cancelled, true);
  assert.equal(job(queuedCancellation.jobId).message, "Ролик убран из очереди");
  assert.equal(session.data[`download-secret-${queuedCancellation.jobId}`], undefined);
  assert.equal(attempts.length, 0, "Отмена ожидающего ролика не должна запускать загрузку");

  await advance(0);
  assert.deepEqual(accepted, [ids[0]]);
  assert.equal(polls.length, 1);
  assert.equal(job(ids[0]).taskId, ids[0]);
  assert.equal(job(ids[0]).stage, "reconnecting");
  assert.equal(job(ids[0]).error, null);
  assert.ok(ids.slice(1).every((id) => job(id).stage === "queued"));
  assert.ok(await chrome.alarms.get("streamdock-download-queue"));
  bootWorker();
  chrome.alarms.fire("streamdock-download-queue");
  await advance(1499);
  assert.equal(attempts.length, 1, "Перезапуск фоновой части не сбрасывает паузу");
  await advance(1);
  assert.deepEqual(attempts.map(({ id }) => id), [ids[0]]);
  assert.equal(polls.length, 2);
  assert.equal(job(ids[0]).taskId, ids[0]);
  assert.equal(job(ids[0]).stage, "reconnecting");
  await advance(2999);
  assert.equal(polls.length, 2);
  assert.deepEqual(accepted, [ids[0]], "Очередь должна ждать даже при потере связи");
  await advance(1);
  assert.equal(job(ids[0]).stage, "downloading");
  assert.equal(job(ids[0]).progress, 25);

  for (let i = 0; i < ids.length; i += 1) {
    assert.deepEqual(accepted, ids.slice(0, i + 1));
    if (i === 3) assert.equal(backend.get(ids[i]).offset, 3);
    backend.set(ids[i], { status: "completed", stage: "completed", progress: 100, video_quality: 2160, files: [] });
    await advance(1500);
    assert.equal(job(ids[i]).status, "completed");
    assert.equal(job(ids[i]).videoQuality, 2160);
  }
  assert.deepEqual(accepted, ids);
  assert.equal(job(broken.jobId).stage, "reconnecting");
  await advance(10_500);
  assert.equal(attempts.filter(({ id }) => id === broken.jobId).length, 4);
  assert.equal(job(broken.jobId).status, "failed");
  assert.deepEqual(accepted, [...ids, tail.jobId]);
  assert.equal(job(denied.jobId).status, "failed", "Окончательный отказ не блокирует очередь");
  assert.equal(job(denied.jobId).error, "Нет доступа");
  backend.set(tail.jobId, { status: "completed", stage: "completed" });
  await advance(1500);
  assert.equal(job(tail.jobId).status, "completed");
  assert.equal(overlap, false);
  assert.equal(await chrome.alarms.get("streamdock-download-queue"), undefined);
  assert.equal(Object.keys(local.data.downloadJobs).length, 10);
  assert.doesNotMatch(JSON.stringify(local.data), /mock-secret|inputDocumentFileLocation/);
  console.log("mixed queue: ten jobs, retries, worker restart and cancellation ok");
}

main().catch((error) => { console.error(error); process.exitCode = 1; });
