const assert = require("assert");
const crypto = require("crypto").webcrypto;
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const { mockAlarms, waitFor } = require("./extension_harness_helpers");

function area() {
  const data = {};
  return { data, async get(keys) {
    return Object.fromEntries((Array.isArray(keys) ? keys : [keys]).filter(k => k in data).map(k => [k, data[k]]));
  }, async set(values) { Object.assign(data, values); }, async remove(keys) {
    for (const key of Array.isArray(keys) ? keys : [keys]) delete data[key];
  }, async setAccessLevel() {} };
}

async function main() {
  const local = area(), session = area(), requests = [], tabs = [], badge = {};
  let handler, requestListener;
  const slot = (receive = () => {}) => ({ addListener: receive });
  const reel = id => `https://www.instagram.com/test.actor/reel/Video_${id}/`;
  const chrome = {
    alarms: mockAlarms(),
    runtime: { id: "test-instagram", getURL: p => `chrome-extension://test-instagram/${p}`,
      onMessage: slot(fn => handler = fn), onInstalled: slot(), onStartup: slot() },
    storage: { local, session },
    tabs: { async get(id) { return { id, url: reel(id), title: "Instagram" }; },
      async create(options) { tabs.push(options); return { id: tabs.length + 100, ...options }; },
      onUpdated: slot(), onRemoved: slot() },
    action: { async setBadgeBackgroundColor() {}, async setBadgeText({tabId, text}) { badge[tabId] = text; } },
    webRequest: { onBeforeSendHeaders: slot(fn => requestListener = fn), onHeadersReceived: slot(),
      onCompleted: slot(), onErrorOccurred: slot() }
  };
  const context = vm.createContext({ chrome, URL, crypto, AbortController, setTimeout, clearTimeout, console,
    importScripts(...files) {
      for (const file of files) vm.runInContext(fs.readFileSync(path.join(__dirname, "..", "browser-extension", file), "utf8"), context);
    }, async fetch(url, options) {
      if (url.includes("/api/tasks/")) return { ok: true, status: 200, async json() { return { status: "completed" }; } };
      assert.equal(url, "http://127.0.0.1:8765/api/extension/download");
      const body = JSON.parse(options.body);
      requests.push(body);
      return { ok: true, status: 202, async json() { return { task_id: `task-${body.client_request_id}` }; } };
    }
  });
  vm.runInContext(fs.readFileSync(path.join(__dirname, "..", "browser-extension", "background.js"), "utf8"), context);
  const message = input => new Promise(resolve => handler(input, { id: chrome.runtime.id }, resolve));
  for (let id = 1; id <= 4; id++) {
    requestListener({ tabId: id, url: `https://www.instagram.com/api/v1/media/${id}/info/`, requestId: `req-${id}`,
      requestHeaders: [{ name: "Cookie", value: `sessionid=private-${id}` }, { name: "User-Agent", value: "Chrome" }] });
    await message({ type: "SAVE_CANDIDATES", tabId: id, candidates: Array.from({length: 24}, (_, n) => ({
      url: `https://scontent.cdninstagram.com/media_${id}_${n}.mp4?bytestart=${n}`, kind: "video"
    })) });
    const result = await message({ type: "LIST_CANDIDATES", tabId: id });
    assert.equal(result.candidates.length, 2);
    assert.equal(badge[id], "2");
    assert.equal(result.candidates[0].includeTranscription, false);
    assert.equal(result.candidates[1].includeTranscription, true);
    assert.equal(result.candidates[0].url, `https://www.instagram.com/reel/Video_${id}/`);
    await message({ type: "SAVE_CANDIDATES", tabId: id, candidates: [{
      url: `https://www.instagram.com/reel/Video_${id}/`, kind: "video", source: "instagram",
      instagramMediaUrl: `https://scontent.cdninstagram.com/full_${id}.mp4`
      , instagramDetails: { canonical_url: `https://www.instagram.com/reel/Video_${id}/`, shortcode: `Video_${id}`,
        observed_at: new Date().toISOString(), author_id: "90071992547409931234", like_count: 0,
        description: "Selected publication", Cookie: "do-not-export", comments: [{ text: "do-not-export" }] }
    }] });
    const withPageMedia = await message({ type: "LIST_CANDIDATES", tabId: id });
    assert.equal(withPageMedia.candidates[0].instagramMediaUrl, `https://scontent.cdninstagram.com/full_${id}.mp4`,
      "Полный источник выбранного ролика не должен теряться среди 24 фрагментов");
  }
  const results = await Promise.all([1, 2, 3, 4].map(async id => {
    const listed = await message({ type: "LIST_CANDIDATES", tabId: id });
    return message({ type: "START_DOWNLOAD", candidate: { ...listed.candidates[1], tabId: id, includeDetails: id % 2 === 0 }, page: { url: reel(id), title: "Instagram" } });
  }));
  await waitFor(() => results.every(result => local.data.downloadJobs[result.jobId]?.status === "completed"));
  assert.equal(tabs.length, 0);
  assert.equal(requests.length, 4);
  assert.equal(new Set(requests.map(item => item.client_request_id)).size, 4);
  for (let id = 1; id <= 4; id++) {
    const body = requests.find(item => item.stream_url.endsWith(`/Video_${id}/`));
    assert.equal(body.include_transcription, true);
    assert.equal(body.include_details, id % 2 === 0);
    if (body.include_details) {
      assert.equal(body.instagram_details.author_id, "90071992547409931234");
      assert.equal(body.instagram_details.like_count, 0);
      assert.equal(body.instagram_details.Cookie, undefined);
      assert.equal(body.instagram_details.comments, undefined);
    } else assert.equal(body.instagram_details, undefined);
    assert.equal(body.request_headers.Cookie, `sessionid=private-${id}`);
    assert.equal(body.instagram_media_url, `https://scontent.cdninstagram.com/full_${id}.mp4`);
  }
  assert.equal(Object.keys(local.data.downloadJobs).length, 4);
  assert.doesNotMatch(JSON.stringify(local.data), /Selected publication|do-not-export|90071992547409931234/);
  assert.doesNotMatch(JSON.stringify(local.data), /sessionid|private-\d|bytestart/);
  assert.equal(Object.keys(session.data).filter(key => key.startsWith("download-secret-")).length, 0);
  const stale = [{ url: "https://scontent.cdninstagram.com/video.mp4", pageUrl: reel(1), kind: "video" }];
  context.stale = stale;
  assert.equal(vm.runInContext("visibleMediaCandidates(stale, 'https://www.instagram.com/reel/Video_2/').length", context), 0);
  assert.equal(vm.runInContext("visibleMediaCandidates(stale, 'https://www.instagram.com/test.actor/reels/').length", context), 0);
  context.location = { hostname: "www.instagram.com", pathname: "/test.actor/reel/Video_1/" };
  context.innerHeight = 900;
  context.document = { querySelectorAll(selector) {
    if (selector.startsWith("script")) return [];
    return [{ currentSrc: "blob:instagram-video", paused: false,
      getBoundingClientRect() { return { width: 400, height: 700, bottom: 700, top: 0 }; } }]; } };
  const scanned = vm.runInContext("scanPageForMedia()", context);
  assert.equal(scanned.length, 1);
  assert.equal(scanned[0].url, "https://www.instagram.com/reel/Video_1/");
  assert.equal(scanned[0].instagramMediaUrl, null);
  const scripts = [{ textContent: JSON.stringify({ media: { code: "Video_1", video_versions: [
    { url: "https://scontent.cdninstagram.com/exact-video.mp4", width: 720, height: 1280 }
  ] } }) }];
  const originalQuery = context.document.querySelectorAll;
  context.document.querySelectorAll = selector => selector.startsWith("script") ? scripts : originalQuery(selector);
  assert.equal(vm.runInContext("scanPageForMedia()[0].instagramMediaUrl", context), "https://scontent.cdninstagram.com/exact-video.mp4");
  const selected = vm.runInContext("scanPageForMedia()[0].instagramDetails", context);
  assert.equal(selected.shortcode, "Video_1");
  assert.equal(selected.canonical_url, "https://www.instagram.com/reel/Video_1/");
  assert.equal(selected.like_count, undefined, "Отсутствующий счётчик не должен превращаться в ноль");
  console.log("four Instagram tabs and isolated downloads ok");
}
main().catch(error => { console.error(error); process.exitCode = 1; });
