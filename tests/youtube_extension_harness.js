const assert = require("assert");
const crypto = require("crypto").webcrypto;
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const { mockAlarms, waitFor } = require("./extension_harness_helpers");

function storageArea() {
  const data = {};
  return {
    data,
    async get(keys) {
      return Object.fromEntries((Array.isArray(keys) ? keys : [keys]).filter(key => key in data).map(key => [key, data[key]]));
    },
    async set(values) { Object.assign(data, values); },
    async remove(keys) {
      for (const key of Array.isArray(keys) ? keys : [keys]) delete data[key];
    },
    async setAccessLevel() {}
  };
}

async function main() {
  const local = storageArea(), session = storageArea(), requests = [], requestHeaders = [], createdTabs = [], badges = {};
  let handler, tabUpdated, beforeSendHeaders;
  const slot = (receive = () => {}) => ({ addListener: receive });
  const canonical = "https://www.youtube.com/watch?v=1TestClip01";
  const pageUrls = [canonical, "https://www.youtube.com/shorts/1TestClip01?feature=share",
    "https://youtu.be/1TestClip01?si=tracking", "https://m.youtube.com/shorts/1TestClip01/"];
  const tabs = new Map(pageUrls.map((url, index) => [index + 1, { id: index + 1, url, title: `Ролик ${index + 1}` }]));
  const chrome = {
    alarms: mockAlarms(),
    runtime: { id: "test-youtube", getURL: name => `chrome-extension://test-youtube/${name}`,
      onMessage: slot(fn => handler = fn), onInstalled: slot(), onStartup: slot() },
    storage: { local, session },
    tabs: { async get(id) { return tabs.get(id); },
      async create(options) { createdTabs.push(options); return { id: 100 + createdTabs.length, ...options }; },
      onUpdated: slot(fn => tabUpdated = fn), onRemoved: slot() },
    action: { async setBadgeBackgroundColor() {}, async setBadgeText({ tabId, text }) { badges[tabId] = text; } },
    scripting: { async executeScript({ target, args }) {
      assert.deepEqual([...target.frameIds], [0]);
      assert.equal(args[0], canonical);
      const request = { tabId: target.tabId, frameId: 0, url: canonical, method: "GET", type: "xmlhttprequest",
        initiator: "https://www.youtube.com", requestId: "youtube-watch" };
      beforeSendHeaders({ ...request, url: "https://rr1.googlevideo.com/videoplayback", requestHeaders: [
        { name: "Cookie", value: "LOGIN_INFO=foreign; SAPISID=foreign" }
      ] });
      if (target.tabId === 1) beforeSendHeaders({ ...request, requestHeaders: [
        { name: "Cookie", value: "LOGIN_INFO=yt-test-login; SAPISID=yt-test-session; ACCOUNT=unrelated" }
      ] });
      return [{ result: true }];
    } },
    webRequest: { onBeforeSendHeaders: slot(fn => beforeSendHeaders = fn), onHeadersReceived: slot(), onCompleted: slot(), onErrorOccurred: slot() }
  };
  const context = vm.createContext({ chrome, URL, crypto, AbortController, setTimeout, clearTimeout,
    console: { log: console.log, error() {} },
    importScripts(...files) {
      for (const file of files) vm.runInContext(fs.readFileSync(path.join(__dirname, "..", "browser-extension", file), "utf8"), context);
    },
    async fetch(url, options) {
      if (url.includes("/api/tasks/")) return { ok: true, status: 200, async json() { return { status: "completed" }; } };
      assert.equal(url, "http://127.0.0.1:8765/api/extension/download");
      const body = JSON.parse(options.body);
      requests.push(body);
      requestHeaders.push(options.headers);
      assert.doesNotMatch(JSON.stringify(session.data), /yt-test-login|yt-test-session/);
      return { ok: true, status: 202, async json() { return { task_id: `task-${body.client_request_id}` }; } };
    }
  });
  vm.runInContext(fs.readFileSync(path.join(__dirname, "..", "browser-extension", "background.js"), "utf8"), context);
  const message = input => new Promise(resolve => handler(input, { id: chrome.runtime.id }, resolve));

  for (const [tabId, tab] of tabs) {
    const listed = await message({ type: "LIST_CANDIDATES", tabId });
    assert.equal(listed.candidates.length, 1, "Видео должно находиться до воспроизведения и без перехваченных потоков");
    assert.equal(listed.candidates[0].url, canonical);
    assert.equal(badges[tabId], "1");
    await message({ type: "SAVE_CANDIDATES", tabId, candidates: [
      { url: "https://rr1.googlevideo.com/videoplayback?id=fragment&range=0-100", kind: "video", requestHeaders: { Cookie: "fragment-secret" } },
      { url: "https://media.example/advert.mp4", kind: "video" }
    ] });
    const refreshed = await message({ type: "LIST_CANDIDATES", tabId });
    assert.equal(refreshed.candidates.length, 1, "Фрагменты и реклама не должны становиться отдельными загрузками YouTube");
    assert.equal(refreshed.candidates[0].url, canonical);
    const job = await message({ type: "START_DOWNLOAD", candidate: {
      ...refreshed.candidates[0], tabId, requestHeaders: { Cookie: "do-not-forward", Authorization: "do-not-forward" }
    }, page: tab });
    assert.equal(job.ok, true);
    await waitFor(() => local.data.downloadJobs[job.jobId].status === "completed");
  }
  assert.equal(createdTabs.length, 0);
  assert.equal(requests.length, 4);
  assert.equal(new Set(requests.map(item => item.client_request_id)).size, 4);
  assert.equal(requestHeaders[0]["X-StreamDock-YouTube-Session"], "LOGIN_INFO=yt-test-login; SAPISID=yt-test-session");
  for (const headers of requestHeaders.slice(1)) assert.equal(headers["X-StreamDock-YouTube-Session"], undefined);
  for (const body of requests) {
    assert.equal(body.stream_url, canonical);
    assert.equal(body.page_url, canonical);
    assert.deepEqual(body.request_headers, {});
    assert.equal(body.stream_kind, "video");
    assert.equal(body.youtube_tab_id, undefined);
    assert.match(body.title, /^Ролик [1-4]$/);
  }
  assert.doesNotMatch(JSON.stringify(local.data), /fragment-secret|do-not-forward|videoplayback|yt-test-session/);

  const oldCandidate = (await message({ type: "LIST_CANDIDATES", tabId: 1 })).candidates[0];
  tabs.set(1, { id: 1, url: "https://www.youtube.com/shorts/abcdefghijk", title: "Следующий ролик" });
  tabUpdated(1, { url: tabs.get(1).url });
  await vm.runInContext("candidateWriteQueues.get(1)", context);
  assert.equal(badges[1], "1", "Переход в ленте Shorts должен обновлять счётчик без новых сетевых потоков");
  const next = await message({ type: "LIST_CANDIDATES", tabId: 1 });
  assert.equal(next.candidates[0].url, "https://www.youtube.com/watch?v=abcdefghijk");
  const stale = await message({ type: "START_DOWNLOAD", candidate: { ...oldCandidate, tabId: 1 }, page: { url: canonical } });
  assert.equal(stale.ok, false, "После перехода нельзя скачать предыдущий ролик по старой кнопке");
  assert.equal(requests.length, 4);
  assert.equal(createdTabs.length, 0);

  for (const url of ["https://www.youtube.com/", "https://www.youtube.com/playlist?list=123", "https://www.youtube.com/@channel/shorts",
    "https://www.youtube.com/shorts/too_short", "https://www.youtube.com.evil.example/shorts/1TestClip01",
    "https://www.youtube.com/watch?v=1TestClip01%0A",
    "https://youtube.com@evil.example/watch?v=1TestClip01", "ftp://www.youtube.com/watch?v=1TestClip01",
    "https://www.youtube.com:8443/watch?v=1TestClip01"]) {
    context.testPage = url;
    assert.equal(vm.runInContext("visibleMediaCandidates([], testPage).length", context), 0, url);
  }
  tabs.set(1, { id: 1, url: "https://www.youtube.com/", title: "YouTube" });
  tabUpdated(1, { url: tabs.get(1).url });
  await vm.runInContext("candidateWriteQueues.get(1)", context);
  assert.equal(badges[1], "");
  console.log("YouTube watch and Shorts discovery and download routing ok");
}

main().catch(error => { console.error(error); process.exitCode = 1; });
