const assert = require("assert");
const cryptoModule = require("crypto");
const fs = require("fs");
const vm = require("vm");
const { mockAlarms, waitFor } = require("./extension_harness_helpers");

function listenerSlot(onAdd = () => {}) {
  return { addListener: onAdd };
}

function storageArea() {
  const data = {};
  return {
    data,
    async get(keys) {
      if (keys == null) return { ...data };
      const names = Array.isArray(keys) ? keys : [keys];
      return Object.fromEntries(names.filter((name) => name in data).map((name) => [name, data[name]]));
    },
    async set(values) {
      Object.assign(data, values);
    },
    async remove(keys) {
      for (const key of Array.isArray(keys) ? keys : [keys]) delete data[key];
    },
    async setAccessLevel() {}
  };
}

async function main() {
  const local = storageArea();
  const session = storageArea();
  const createdTabs = [];
  const requests = [];
  const cancelledRequests = new Set();
  let backendStatus = "running";
  let holdStatusResponse = false;
  let releaseStatusResponse;
  let releaseCancelResponse;
  let heldRequest;
  let messageHandler = null;
  let beforeHeaders;
  let receivedHeaders;
  let failTabCreation = false;

  function mockResponse(status, body = {}) {
    return {
      ok: status >= 200 && status < 300,
      status,
      async json() {
        return body;
      }
    };
  }

  const chrome = {
    alarms: mockAlarms(),
    runtime: {
      id: "test-extension",
      getURL: (path) => `chrome-extension://test-extension/${path}`,
      connectNative() {
        throw new Error("Native Messaging не нужен в этом сценарии");
      },
      onMessage: listenerSlot((handler) => {
        messageHandler = handler;
      }),
      onInstalled: listenerSlot(),
      onStartup: listenerSlot()
    },
    storage: { local, session },
    tabs: {
      async query({ windowId } = {}) {
        return createdTabs.filter(tab => windowId == null || windowId === tab.windowId);
      },
      async update(id, options) {
        const tab = createdTabs.find(item => item.id === id);
        Object.assign(tab, options);
        return tab;
      },
      async create(options) {
        if (failTabCreation) throw new Error("Тестовая ошибка открытия вкладки");
        const tab = { id: 77 + createdTabs.length, windowId: 1, ...options };
        createdTabs.push(tab);
        return tab;
      },
      async get() {
        return { url: "https://training.example/lesson", title: "Учебный эфир", windowId: 1 };
      },
      onUpdated: listenerSlot(),
      onRemoved: listenerSlot()
    },
    action: {
      async setBadgeBackgroundColor() {},
      async setBadgeText() {}
    },
    webRequest: {
      onBeforeSendHeaders: listenerSlot(handler => { beforeHeaders = handler; }),
      onHeadersReceived: listenerSlot(handler => { receivedHeaders = handler; }),
      onCompleted: listenerSlot(),
      onErrorOccurred: listenerSlot()
    }
  };

  const context = {
    importScripts(...files) {
      for (const file of files) {
        const script = require("path").resolve(__dirname, "..", "browser-extension", file);
        vm.runInContext(fs.readFileSync(script, "utf8"), context, { filename: script });
      }
    },
    chrome,
    URL,
    crypto: cryptoModule.webcrypto,
    AbortController,
    fetch: async (url, options = {}) => {
      requests.push({ url, options });
      if (url === "http://127.0.0.1:8765/api/extension/download") {
        const payload = JSON.parse(options.body || "{}");
        const taskId = payload.client_request_id === "recover-job"
          ? "backend-task-recover"
          : "backend-task-1";
        return mockResponse(202, { task_id: taskId });
      }
      if (url === "http://127.0.0.1:8765/api/extension/download/backend-task-1/resume") {
        assert.equal(options.method, "POST");
        assert.equal(options.headers["X-StreamDock-Extension"], "1");
        assert.equal(options.body, undefined, "для продолжения не нужны сохранённые cookies или URL");
        backendStatus = "running";
        return mockResponse(202, { task_id: "backend-task-1" });
      }
      const cancelMatch = url.match(/\/api\/extension\/requests\/([^/]+)\/cancel$/);
      if (cancelMatch) {
        const id = decodeURIComponent(cancelMatch[1]);
        if (id === heldRequest) await new Promise((resolve) => { releaseCancelResponse = resolve; });
        cancelledRequests.add(id);
        return mockResponse(200, { state: "cancelled" });
      }
      if (url.endsWith("/api/extension/requests/resume-job")) {
        return mockResponse(200, { state: "cancelling" });
      }
      const taskMatch = url.match(/\/api\/tasks\/([^/]+)$/);
      if (!taskMatch) throw new Error(`Неожиданный запрос: ${url}`);
      const taskId = decodeURIComponent(taskMatch[1]);
      if (holdStatusResponse) {
        holdStatusResponse = false;
        await new Promise((resolve) => { releaseStatusResponse = resolve; });
      }
      return mockResponse(200, { task_id: taskId, status: backendStatus,
        stage: backendStatus === "failed" ? "error" : "downloading",
        can_resume: backendStatus === "failed", downloaded_bytes: 4_100_000_000 });
    },
    setTimeout,
    clearTimeout,
    console: { log: console.log, warn: console.warn, error() {} }
  };

  const backgroundPath = require("path").resolve(__dirname, "..", "browser-extension", "background.js");
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(backgroundPath, "utf8"), context, { filename: backgroundPath });
  assert.equal(typeof messageHandler, "function", "background.js не зарегистрировал обработчик сообщений");

  const missingHostResponse = await new Promise((resolve) => {
    const keepChannelOpen = messageHandler(
      { type: "APP_COMMAND", command: "status" },
      { id: "test-extension" },
      resolve
    );
    assert.equal(keepChannelOpen, true);
  });
  assert.equal(missingHostResponse.state, "helper_missing");
  assert.match(missingHostResponse.message, /repair_extension\.bat/);

  const candidateUrls = [
    "https://kinescope.io/video-id/master.m3u8?access=keep",
    "https://kinescope.io/video-id/media.m3u8?quality=1080&type=video",
    "https://kinescope.io/video-id/media.m3u8?quality=1080&type=audio&lang=und",
    "https://edge-example.kinescopecdn.net/video-id/1080.mp4",
    "https://edge-example.kinescopecdn.net/video-id/720.mp4",
    "https://media.example/video-only/master.m3u8",
    "https://media.example/other-video.mp4",
  ];
  for (const [index, url] of candidateUrls.entries()) {
    const details = { tabId: 42, frameId: 5, initiator: new URL(url).origin, requestId: String(index), url };
    beforeHeaders({ ...details, requestHeaders: [] });
    receivedHeaders({ ...details, statusCode: 200, responseHeaders: [{ name: "Content-Type",
      value: url.includes(".m3u8") ? "application/vnd.apple.mpegurl" : "video/mp4" }] });
  }
  const savedCandidatesResponse = await new Promise((resolve) => {
    const keepChannelOpen = messageHandler(
      {
        type: "SAVE_CANDIDATES",
        tabId: 42,
        candidates: [{ url: candidateUrls.at(-1), hasAudioVideo: true }]
      },
      { id: "test-extension" },
      resolve
    );
    assert.equal(keepChannelOpen, true, "канал сохранения кандидатов был закрыт раньше времени");
  });
  assert.equal(savedCandidatesResponse.ok, true);
  const savedCandidates = session.data["media-tab-42"];
  assert.equal(savedCandidates.length, candidateUrls.length - 2);
  assert.equal(savedCandidates.filter(candidate => candidate.url.includes("kinescope.io")).length, 1);
  assert.ok(savedCandidates.some(candidate => candidate.url === candidateUrls[0]));

  const networkFetch = context.fetch;
  context.fetch = (url, options) => {
    if (url === candidateUrls[0]) return new Response(
      '#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="sound",NAME="Русский",URI="audio.m3u8"\n' +
      '#EXT-X-STREAM-INF:BANDWIDTH=500000,RESOLUTION=640x360,AUDIO="sound"\nvideo.m3u8\n');
    if (url === candidateUrls[5]) return new Response(
      '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=500000,CODECS="avc1.42e01e"\nvideo.m3u8\n');
    return networkFetch(url, options);
  };
  const inspected = [];
  chrome.scripting = { async executeScript(options) {
    const [url, , origin] = options.args;
    assert.equal(options.target.tabId, 42);
    assert.deepEqual(Array.from(options.target.frameIds), [5]);
    inspected.push(url);
    // Use a separate frame context for each simulated injection.
    return [{ result: await vm.runInNewContext(
      '(' + options.func.toString() + ')(...args)', {
        args: options.args, location: { origin }, fetch: context.fetch, TextDecoder, AbortController, setTimeout, clearTimeout
      }) }];
  } };
  const message = payload => new Promise(resolve => messageHandler(payload, { id: "test-extension" }, resolve));
  const listed = await message({ type: "LIST_CANDIDATES", tabId: 42 });
  assert.deepEqual(Array.from(listed.candidates, item => item.url).sort(), [candidateUrls[0], candidateUrls.at(-1)].sort());
  assert.deepEqual(inspected.sort(), [candidateUrls[0], candidateUrls[5]].sort());
  const invalid = await message({ type: "START_DOWNLOAD", candidate: { url: candidateUrls[3], kind: "video" } });
  assert.equal(invalid.ok, false);

  const response = await new Promise((resolve) => {
    const keepChannelOpen = messageHandler(
      {
        type: "START_DOWNLOAD",
        candidate: {
          url: "https://media.example/master.m3u8?token=secret-value",
          tabId: 42,
          kind: "hls",
          hasAudioVideo: true,
          pageTitle: "Учебный эфир",
          pageUrl: "https://training.example/lesson",
          requestHeaders: { Cookie: "session=private", Referer: "https://training.example/lesson" }
        },
        page: { title: "Учебный эфир", url: "https://training.example/lesson" }
      },
      { id: "test-extension" },
      resolve
    );
    assert.equal(keepChannelOpen, true, "канал ответа popup был закрыт раньше времени");
  });

  assert.equal(response.ok, true, response.message || "создание загрузки завершилось ошибкой");
  assert.equal(response.progressOpened, true);
  assert.equal(createdTabs.length, 1);
  assert.equal(createdTabs[0].url, "chrome-extension://test-extension/progress.html?job=" + response.jobId);
  assert.equal(createdTabs[0].windowId, 1);
  assert.equal(createdTabs[0].active, true);
  const open = () => new Promise((resolve) => messageHandler({ type: "OPEN_QUEUE" }, { id: "test-extension" }, resolve));
  failTabCreation = true;
  assert.equal((await open()).ok, false);
  failTabCreation = false;
  const queue = await open();
  assert.equal(queue.tabId, (await open()).tabId);
  assert.equal(createdTabs.length, 2, "Повторное открытие должно переиспользовать вкладку очереди");
  assert.match(createdTabs[1].url, /^chrome-extension:\/\/test-extension\/progress\.html$/);

  await waitFor(() => local.data.downloadJobs?.[response.jobId]?.taskId);
  const downloadRequests = requests.filter((request) => request.url === "http://127.0.0.1:8765/api/extension/download");
  assert.equal(downloadRequests.length, 1, "backend должен получить ровно один запрос загрузки");
  const requestBody = JSON.parse(downloadRequests[0].options.body);
  assert.equal(requestBody.request_headers.Cookie, "session=private");
  assert.equal(requestBody.client_request_id, response.jobId);

  const jobs = local.data.downloadJobs;
  assert.equal(jobs[response.jobId].sourceHost, "media.example");
  assert.equal(jobs[response.jobId].taskId, "backend-task-1");
  assert.doesNotMatch(JSON.stringify(local.data), /secret-value|session=private/);
  assert.equal(
    Object.keys(session.data).filter((key) => key.startsWith("download-secret-")).length,
    1,
    "Сессионные данные нужны до завершения на случай перезапуска приложения"
  );

  backendStatus = "failed";
  vm.runInContext("wakeDownloadQueue()", context);
  await waitFor(() => local.data.downloadJobs[response.jobId].status === "failed");
  assert.equal(local.data.downloadJobs[response.jobId].canResume, true);
  const resumes = await Promise.all([1, 2].map(() => new Promise((resolve) => messageHandler(
    { type: "RESUME_JOB", jobId: response.jobId }, { id: "test-extension" }, resolve))));
  assert.equal(resumes[0].ok, true);
  assert.equal(resumes[1].job.taskId, "backend-task-1");
  await waitFor(() => local.data.downloadJobs[response.jobId].status === "running");
  assert.equal(requests.filter((request) => request.url.endsWith("/backend-task-1/resume")).length, 1);
  assert.equal(local.data.downloadJobs[response.jobId].canResume, false);
  assert.equal(local.data.downloadJobs[response.jobId].downloadedBytes, 4_100_000_000);
  assert.doesNotMatch(JSON.stringify(local.data), /secret-value|session=private/);

  local.data.downloadJobs["other-job"] = {
    id: "other-job",
    title: "Другая загрузка",
    status: "completed",
    createdAt: Date.now() - 1000
  };
  session.data[`download-secret-${response.jobId}`] = { token: "temporary" };
  holdStatusResponse = true;
  heldRequest = response.jobId;
  vm.runInContext("wakeDownloadQueue()", context);
  await waitFor(() => releaseStatusResponse);
  const cancellationPromise = new Promise((resolve) => {
    const keepChannelOpen = messageHandler(
      { type: "CANCEL_JOB", jobId: response.jobId },
      { id: "test-extension" },
      resolve
    );
    assert.equal(keepChannelOpen, true, "канал отмены задачи был закрыт раньше времени");
  });

  await waitFor(() => local.data.downloadJobs[response.jobId]?.stage === "cancelling");
  releaseStatusResponse();
  releaseCancelResponse();
  const cancelledJobResponse = await cancellationPromise;
  assert.equal(cancelledJobResponse.ok, true);
  assert.equal(cancelledJobResponse.cancelled, true);
  assert.equal(local.data.downloadJobs[response.jobId].status, "cancelled");
  assert.equal(local.data.downloadJobs[response.jobId].downloadedBytes, null);
  assert.equal(session.data[`download-secret-${response.jobId}`], undefined, "секрет отменённой задачи не удалён");
  assert.ok(local.data.downloadJobs["other-job"], "удаление затронуло другую задачу");
  assert.ok(cancelledRequests.has(response.jobId));
  assert.equal(requests.some((request) => request.options.method === "DELETE"), false);

  const cancelledLookup = await new Promise((resolve) => {
    messageHandler(
      { type: "GET_JOB", jobId: response.jobId },
      { id: "test-extension" },
      resolve
    );
  });
  assert.equal(cancelledLookup.cancelled, true, "старая вкладка должна увидеть отмену");
  assert.equal(cancelledLookup.job.message, "Скачанные файлы удалены");

  const repeatedDeleteResponse = await new Promise((resolve) => {
    messageHandler(
      { type: "CANCEL_JOB", jobId: response.jobId },
      { id: "test-extension" },
      resolve
    );
  });
  assert.equal(repeatedDeleteResponse.ok, true, "повторная отмена должна быть безопасной");
  assert.equal(repeatedDeleteResponse.cancelled, true);

  local.data.downloadJobs["resume-job"] = {
    id: "resume-job",
    title: "Возобновляемая отмена",
    taskId: "backend-task-resume",
    status: "running",
    stage: "cancelling",
    cancellationSent: true,
    createdAt: Date.now()
  };
  local.data.currentDownloadJobId = "resume-job";
  vm.runInContext("wakeDownloadQueue()", context);
  await waitFor(() => local.data.downloadJobs["resume-job"]?.status === "cancelled");
  const resumedLookup = await new Promise((resolve) => {
    messageHandler(
      { type: "GET_JOB", jobId: "resume-job" },
      { id: "test-extension" },
      resolve
    );
  });
  assert.equal(resumedLookup.cancelled, true, "очередь не возобновила прерванную очистку");
  assert.ok(cancelledRequests.has("resume-job"), "возобновлённая отмена не дошла до приложения");

  local.data.downloadJobs["recover-job"] = {
    id: "recover-job",
    title: "Отмена после перезапуска",
    taskId: null,
    status: "running",
    stage: "cancelling",
    createdAt: Date.now()
  };
  local.data.currentDownloadJobId = "recover-job";
  session.data["download-secret-recover-job"] = {
    stream_url: "https://media.example/recover-master.m3u8",
    page_url: "https://training.example/recover",
    title: "Отмена после перезапуска",
    stream_kind: "hls",
    request_headers: {},
    client_request_id: "recover-job"
  };
  vm.runInContext("wakeDownloadQueue()", context);
  await waitFor(() => local.data.downloadJobs["recover-job"]?.status === "cancelled");
  const recoveredLookup = await new Promise((resolve) => {
    messageHandler(
      { type: "GET_JOB", jobId: "recover-job" },
      { id: "test-extension" },
      resolve
    );
  });
  assert.equal(recoveredLookup.cancelled, true, "отмена без сохранённого taskId не была восстановлена");
  assert.equal(session.data["download-secret-recover-job"], undefined);
  assert.equal(requests.filter((request) => request.url.endsWith("/api/extension/download")).length, 1,
    "Отмена не должна создавать запрос на скачивание");
  context.AbortSignal = AbortSignal;
  context.atob = atob;
  context.Uint8Array = Uint8Array;
  const telegramPage = "https://web.telegram.org/k/#-123";
  chrome.tabs.get = async (id) => ({ id, url: telegramPage, title: "Telegram", windowId: 2 });
  let receivedBytes = [];
  let lostAcknowledgement = true;
  let lostSourceConnection = true;
  chrome.scripting = { async executeScript(options) {
    assert.equal(options.target.tabId, 42);
    assert.equal(options.world, "MAIN");
    assert.equal(options.args[3], telegramPage);
    const offset = options.args[1];
    if (lostSourceConnection) {
      lostSourceConnection = false;
      return [{ result: { error: "Нет ответа от Telegram", retryable: true } }];
    }
    return [{ result: { data: Buffer.from([offset, offset + 1]).toString("base64"), length: 2 } }];
  } };
  const regularFetch = context.fetch;
  context.fetch = async (url, options = {}) => {
    if (url.endsWith("/api/tasks/telegram-task")) {
      return mockResponse(200, receivedBytes.length === 6 ? { status: "completed", stage: "completed" }
        : { status: "running", stage: "downloading" });
    }
    if (!url.includes("/browser-download")) return regularFetch(url, options);
    if (options.method === "POST") {
      const payload = JSON.parse(options.body);
      assert.equal(payload.total_bytes, 6);
      assert.equal(payload.filename, "telegram.mp4");
      assert.equal(payload.stream_url, undefined, "Telegram access data must stay in Chrome");
      return mockResponse(202, { task_id: "telegram-task" });
    }
    if (options.method === "PUT") {
      assert.equal(Number(new URL(url).searchParams.get("offset")), receivedBytes.length);
      receivedBytes.push(...options.body);
      if (lostAcknowledgement) {
        lostAcknowledgement = false;
        throw new Error("Simulated lost acknowledgement");
      }
      return mockResponse(200, { offset: receivedBytes.length });
    }
    return mockResponse(200, { offset: receivedBytes.length, status: "running", stage: "downloading" });
  };
  const telegramInfo = { dcId: 2, location: { _: "inputDocumentFileLocation", id: "123" },
    size: 6, mimeType: "video/mp4", fileName: "telegram.mp4" };
  const telegramUrl = `https://web.telegram.org/k/stream/${encodeURIComponent(JSON.stringify(telegramInfo))}`;
  failTabCreation = true;
  const telegramJob = await new Promise((resolve) => messageHandler({ type: "START_DOWNLOAD",
    candidate: { url: telegramUrl, tabId: 42, kind: "video", hasAudioVideo: true }, page: { url: telegramPage } },
  { id: "test-extension" }, resolve));
  assert.equal(telegramJob.ok, true);
  assert.equal(telegramJob.progressOpened, false, "ошибка вкладки не должна отменять добавленную загрузку");
  assert.equal(createdTabs.length, 2);
  await waitFor(() => local.data.downloadJobs[telegramJob.jobId].status === "completed");
  assert.deepEqual(receivedBytes, [0, 1, 2, 3, 4, 5]);
  assert.equal(local.data.downloadJobs[telegramJob.jobId].taskId, "telegram-task");
  assert.equal(session.data[`download-secret-${telegramJob.jobId}`], undefined);
  assert.doesNotMatch(JSON.stringify(local.data), /inputDocumentFileLocation/);

  process.stdout.write("background download flow ok\n");
}

main().catch((error) => {
  console.error(error.stack || error.message || error);
  process.exitCode = 1;
});
