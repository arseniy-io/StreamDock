importScripts("media-candidates.js", "telegram-transfer.js", "download-queue.js");

const STORAGE_PREFIX = "media-tab-";
const MAX_CANDIDATES = 24;
const MAX_MANIFEST_CHECKS = 3;
const MAX_HEADER_LENGTH = 16_384;
const APP_URL = "http://127.0.0.1:8765";
const NATIVE_HOST_NAME = "com.streamdock.launcher";
const CONTROL_TOKEN_HEADER = "X-StreamDock-Token";
const CONTROL_TOKEN_RESPONSE_HEADER = "X-StreamDock-Control-Token";
const JOBS_KEY = "downloadJobs";
const CURRENT_JOB_KEY = "currentDownloadJobId";
const JOB_SECRET_PREFIX = "download-secret-";
const CANCELLED_JOB_PREFIX = "cancelled-job-";
const MAX_FINISHED_JOBS = 10;
const pendingHeaders = new Map();
const youtubeSessionRequests = new Map();
const tabGenerations = new Map();
let navigationGeneration = 0;
const INSTAGRAM_HEADERS_PREFIX = "instagram-headers-tab-";
const candidateWriteQueues = new Map();
const pendingManifestChecks = new Map();
const pendingNativeRequests = new Map();
const jobSubmissions = new Map();
const jobCancellations = new Map();
let jobsMutationQueue = Promise.resolve();
let downloadIntake = Promise.resolve();
let queuePageOpening = null;
let jobPageOpening = Promise.resolve();
let nativePort = null;
let nativeRequestCounter = 0;

const MEDIA_URL_PATTERN = /\.(m3u8|mpd|mp4|webm|m4v|mov)(?:$|[?#])/i;
const MEDIA_CONTENT_TYPES = [
  "application/vnd.apple.mpegurl",
  "application/x-mpegurl",
  "audio/mpegurl",
  "application/dash+xml",
  "video/"
];
const ALLOWED_REQUEST_HEADERS = new Map([
  ["authorization", "Authorization"],
  ["cookie", "Cookie"],
  ["origin", "Origin"],
  ["referer", "Referer"],
  ["user-agent", "User-Agent"]
]);
const YOUTUBE_ORIGIN = "https://www.youtube.com";
const YOUTUBE_API_COOKIES = new Set(["SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID"]);
const YOUTUBE_SESSION_COOKIES = new Set([
  ...YOUTUBE_API_COOKIES, "LOGIN_INFO", "SID", "HSID", "SSID", "APISID", "SIDCC",
  "__Secure-1PSID", "__Secure-3PSID", "__Secure-1PSIDCC", "__Secure-3PSIDCC",
  "__Secure-1PSIDTS", "__Secure-3PSIDTS"
]);

function storageKey(tabId) {
  return `${STORAGE_PREFIX}${tabId}`;
}

function jobSecretKey(jobId) {
  return `${JOB_SECRET_PREFIX}${jobId}`;
}

function cancelledJobKey(jobId) {
  return `${CANCELLED_JOB_PREFIX}${jobId}`;
}

function isHttpUrl(value) {
  try {
    const url = new URL(value);
    return url.protocol === "http:" || url.protocol === "https:";
  } catch {
    return false;
  }
}

function safeHost(value) {
  try {
    return new URL(value).hostname;
  } catch {
    return "Источник видео";
  }
}

function mediaKind(url, contentType = "") {
  const path = new URL(url).pathname.toLowerCase();
  const type = contentType.toLowerCase();
  if (path.endsWith(".m3u8") || type.includes("mpegurl")) return "hls";
  if (path.endsWith(".mpd") || type.includes("dash+xml")) return "dash";
  if (type.startsWith("audio/") || /\.(m4a|aac|mp3|oga|wav|flac|opus)$/.test(path)) return "audio";
  if (/\.(mp4|webm|m4v|mov)$/.test(path) || type.startsWith("video/")) return "video";
  return "unknown";
}

function candidatePriority(candidate) {
  if (candidate.source === "instagram" && instagramReel(candidate.url)) return 2000;
  const verified = hasAudioVideo(candidate) ? 1100 : 0;
  try {
    const path = new URL(candidate.url).pathname.toLowerCase();
    if (path.endsWith("/master.m3u8") || path.endsWith("/master.mpd")) return verified + 1000;
    if (path.endsWith("/manifest.mpd")) return verified + 900;
    if (candidate.kind === "hls") return verified + 500;
    if (candidate.kind === "dash") return verified + 450;
  } catch {
    return 0;
  }
  return verified;
}

function filterRequestHeaders(requestHeaders = []) {
  const result = {};
  let totalLength = 0;
  for (const header of requestHeaders) {
    const safeName = ALLOWED_REQUEST_HEADERS.get(String(header.name || "").toLowerCase());
    const value = typeof header.value === "string" ? header.value : "";
    if (!safeName || !value || /[\r\n]/.test(value) || value.length > MAX_HEADER_LENGTH) continue;
    if (totalLength + value.length > MAX_HEADER_LENGTH * 2) continue;
    result[safeName] = value;
    totalLength += value.length;
  }
  return result;
}

function sanitizeStoredHeaders(headers = {}) {
  const requestHeaders = Object.entries(headers).map(([name, value]) => ({ name, value }));
  return filterRequestHeaders(requestHeaders);
}

function youtubeSessionHeader(rawHeader) {
  if (!rawHeader || rawHeader.length > MAX_HEADER_LENGTH) return null;
  const cookies = new Map();
  for (const part of rawHeader.split(";")) {
    const cookie = part.trim();
    const equals = cookie.indexOf("=");
    const name = cookie.slice(0, equals);
    if (equals > 0 && equals < cookie.length - 1 && YOUTUBE_SESSION_COOKIES.has(name)) cookies.set(name, cookie);
  }
  if (!cookies.has("LOGIN_INFO") || ![...YOUTUBE_API_COOKIES].some(name => cookies.has(name))) return null;
  const sessionHeader = [...cookies.values()].join("; ");
  return sessionHeader.length <= 8192 ? sessionHeader : null;
}

// Chrome runs this only in the selected tab. No login data enters the injected script.
async function requestYouTubeWatchPage(videoUrl) {
  const current = new URL(location.href);
  const target = new URL(videoUrl);
  const id = /^\/watch\/?$/.test(current.pathname) ? current.searchParams.get("v")
    : current.pathname.match(/^\/shorts\/([A-Za-z0-9_-]{11})\/?$/)?.[1];
  if (current.origin !== "https://www.youtube.com" || current.origin !== target.origin ||
      !id || id !== target.searchParams.get("v")) return false;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 5000);
  try {
    const response = await fetch(target.href, {
      credentials: "same-origin", cache: "no-store", redirect: "error", signal: controller.signal
    });
    await response.body?.cancel().catch(() => {});
    return response.ok;
  } catch {
    return false;
  } finally {
    clearTimeout(timer);
  }
}

async function readYouTubeSession(tabId, videoUrl) {
  if (!Number.isInteger(tabId) || !chrome.scripting || youtubeVideoUrl(videoUrl) !== videoUrl) return null;
  const tab = await chrome.tabs.get(tabId).catch(() => null);
  if (!tab?.url?.startsWith(`${YOUTUBE_ORIGIN}/`) || youtubeVideoUrl(tab.url) !== videoUrl) return null;
  const request = { videoUrl, sessionHeader: null };
  youtubeSessionRequests.set(tabId, request);
  try {
    const [frame] = await chrome.scripting.executeScript({
      target: { tabId, frameIds: [0] }, world: "MAIN", func: requestYouTubeWatchPage, args: [videoUrl]
    });
    const currentTab = await chrome.tabs.get(tabId).catch(() => null);
    return frame?.result && currentTab?.url?.startsWith(`${YOUTUBE_ORIGIN}/`) && youtubeVideoUrl(currentTab.url) === videoUrl
      ? request.sessionHeader : null;
  } catch {
    return null;
  } finally {
    if (youtubeSessionRequests.get(tabId) === request) youtubeSessionRequests.delete(tabId);
  }
}

function safeText(value, fallback = "", maxLength = 300) {
  const text = typeof value === "string" ? value.trim() : "";
  return (text || fallback).slice(0, maxLength);
}

function safeNumber(value) {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : null;
}

async function configureStorageAccess() {
  try {
    await chrome.storage.local.setAccessLevel({ accessLevel: "TRUSTED_CONTEXTS" });
  } catch {
    // На старой сборке Chrome доступ всё равно ограничен контекстами расширения,
    // потому что content script в проекте не используется.
  }
}

void configureStorageAccess();
chrome.runtime.onInstalled.addListener(() => {
  void configureStorageAccess();
  wakeDownloadQueue();
});
chrome.runtime.onStartup.addListener(() => {
  void configureStorageAccess();
  wakeDownloadQueue();
});

async function readJobs() {
  const stored = await chrome.storage.local.get([JOBS_KEY, CURRENT_JOB_KEY]);
  const jobs = stored[JOBS_KEY];
  return {
    jobs: jobs && typeof jobs === "object" && !Array.isArray(jobs) ? jobs : {},
    currentJobId: typeof stored[CURRENT_JOB_KEY] === "string" ? stored[CURRENT_JOB_KEY] : null
  };
}

function queueJobMutation(mutation) {
  const queued = jobsMutationQueue.then(mutation, mutation);
  jobsMutationQueue = queued.then(
    () => undefined,
    () => undefined
  );
  return queued;
}

async function persistJobs(jobs, requestedCurrentJobId = null) {
  const entries = Object.values(jobs);
  const finished = entries.filter(isFinishedJob)
    .sort((left, right) => (right.updatedAt || right.createdAt || 0) - (left.updatedAt || left.createdAt || 0));
  const kept = [...entries.filter((job) => !isFinishedJob(job)), ...finished.slice(0, MAX_FINISHED_JOBS)];
  const keptIds = new Set(kept.map((item) => item.id));
  const removedIds = Object.keys(jobs).filter((jobId) => !keptIds.has(jobId));
  const trimmedJobs = Object.fromEntries(kept.map((item) => [item.id, item]));
  const nextCurrentJobId = requestedCurrentJobId && trimmedJobs[requestedCurrentJobId]
    ? requestedCurrentJobId
    : nextDownloadJob(kept)?.id || finished[0]?.id || null;

  if (nextCurrentJobId) {
    await chrome.storage.local.set({ [JOBS_KEY]: trimmedJobs, [CURRENT_JOB_KEY]: nextCurrentJobId });
  } else {
    await chrome.storage.local.set({ [JOBS_KEY]: trimmedJobs });
    await chrome.storage.local.remove(CURRENT_JOB_KEY);
  }
  if (removedIds.length > 0) {
    await chrome.storage.session.remove(removedIds.map(jobSecretKey));
  }
  return { jobs: trimmedJobs, currentJobId: nextCurrentJobId };
}

async function writeJob(job, { makeCurrent = true } = {}) {
  return queueJobMutation(async () => {
    const { jobs, currentJobId } = await readJobs();
    jobs[job.id] = { ...job, queuedAt: nextQueuedAt(jobs) };
    const saved = await persistJobs(jobs, makeCurrent ? job.id : currentJobId);
    await chrome.storage.session.remove(cancelledJobKey(job.id));
    return saved.jobs[job.id] || null;
  });
}

async function updateJob(jobId, patch, { finishCancellation = false } = {}) {
  return queueJobMutation(async () => {
    const { jobs, currentJobId } = await readJobs();
    const current = jobs[jobId];
    if (!current) return null;
    let safePatch = patch;
    const cancelling = current.stage === "cancelling";
    const cancellationFinished = current.stage === "cancel_failed" || current.status === "cancelled";
    if (!finishCancellation && (cancellationFinished || (cancelling && patch.stage !== "cancelling"))) {
      safePatch = cancelling && !current.taskId && typeof patch.taskId === "string" && patch.taskId
        ? { taskId: patch.taskId }
        : {};
    }
    if (Object.entries(safePatch).every(([key, value]) =>
      current[key] === value || (value && typeof value === "object" &&
        JSON.stringify(current[key]) === JSON.stringify(value))
    )) return current;
    const updated = { ...current, ...safePatch, id: jobId, updatedAt: Math.max(Date.now(), (current.updatedAt || 0) + 1) };
    jobs[jobId] = updated;
    const saved = await persistJobs(jobs, currentJobId);
    return saved.jobs[jobId] || null;
  });
}

async function getJob(jobId) {
  const { jobs } = await readJobs();
  return jobs[jobId] || null;
}

function forgetQueueJobs(removed, waiting = []) {
  return queueJobMutation(async () => {
    const { jobs, currentJobId } = await readJobs();
    for (const id of waiting) {
      const job = jobs[id];
      if (job?.stage === "queued" && !job.taskId && !job.submissionAttempted && !jobSubmissions.has(id)) {
        removed.add(id);
      }
    }
    const localIds = [...removed].filter((id) => jobs[id]);
    if (!localIds.length) return;
    for (const id of localIds) {
      stopTelegramTransfer(id);
      delete jobs[id];
    }
    await persistJobs(jobs, currentJobId);
    await chrome.storage.session.remove(localIds.flatMap((id) => [jobSecretKey(id), cancelledJobKey(id)]));
  });
}

function wait(delayMs) {
  return new Promise((resolve) => setTimeout(resolve, delayMs));
}

async function isCancelledJob(jobId) {
  const stored = await chrome.storage.session.get(cancelledJobKey(jobId));
  return Boolean(stored[cancelledJobKey(jobId)]);
}

async function finishJobCancellation(jobId, message) {
  const job = await updateJob(jobId, {
    status: "cancelled",
    stage: "cancelled",
    progress: null,
    message,
    error: null,
    cancellationSent: false, canResume: false, resumeRequested: false,
    retryAt: null, connectionLost: false, connectionAttempts: 0,
    mediaReady: false, files: [], fileCount: 0, fileName: null, folderName: null, bundleId: null,
    downloadedBytes: null, totalBytes: null, speedBytesPerSecond: null, etaSeconds: null
  }, { finishCancellation: true });
  await chrome.storage.session.remove(jobSecretKey(jobId));
  return { ok: true, cancelled: true, job };
}

async function storeCancellationFailure(jobId, error) {
  const job = await updateJob(jobId, {
    status: "failed", stage: "cancel_failed", message: "Отмена не завершена", canResume: false,
    error: safeText(error, "StreamDock не подтвердил удаление файлов. Повторите отмену.", 300),
    retryAt: null, connectionLost: false, cancellationSent: false
  }, { finishCancellation: true });
  await chrome.storage.session.remove(jobSecretKey(jobId));
  return job;
}

async function performJobCancellation(jobId) {
  let job = await getJob(jobId);
  if (!job) {
    const shared = (await getQueueResponse()).jobs[jobId];
    if (!shared?.shared) return { ok: true, cancelled: await isCancelledJob(jobId), job: null };
    const receipt = await requestReceipt(jobId, { cancel: true });
    return { ok: Boolean(receipt), cancelled: receipt?.state === "cancelled", job: (await getQueueResponse()).jobs[jobId] };
  }
  if (job.status === "cancelled") return { ok: true, cancelled: true, job };
  if (job.stage !== "cancelling") {
    job = await updateJob(jobId, {
      status: "running", stage: "cancelling", progress: null, canResume: false, resumeRequested: false,
      message: "Останавливаем загрузку и удаляем файлы", error: null, cancellationSent: false,
      retryAt: null, connectionLost: false, connectionAttempts: 0
    }, { finishCancellation: true });
    if (!job) return { ok: true, cancelled: false, job: null };
  }

  stopTelegramTransfer(jobId);
  if (!job.taskId && !job.submissionAttempted && job.queuedAt != null) {
    return finishJobCancellation(jobId, "Ролик убран из очереди");
  }

  let receipt = await requestReceipt(jobId, { cancel: !job.cancellationSent });
  if (job.cancellationSent && receipt?.state === "cancelling" && !receipt.task_id) {
    // The app restarted after saving the cancellation, but before finishing cleanup.
    receipt = await requestReceipt(jobId, { cancel: true });
  }
  if (receipt?.state === "cancelled") {
    return finishJobCancellation(jobId, "Скачанные файлы удалены");
  }
  if (receipt && ["cancel_failed", "completed", "failed"].includes(receipt.state)) {
    job = await storeCancellationFailure(jobId, receipt.error);
    return { ok: true, job };
  }
  const connected = receipt?.state === "cancelling" || receipt?.state === "active";
  job = await updateJob(jobId, {
    stage: "cancelling", cancellationSent: connected || (job.cancellationSent && !receipt),
    message: connected ? "Останавливаем загрузку и удаляем файлы" : "Ждём связи со StreamDock для отмены",
    ...(connected ? { retryAt: null, connectionLost: false, connectionAttempts: 0 } : {})
  });
  return { ok: false, connected, job };
}

function cancelJob(jobId) {
  if (jobCancellations.has(jobId)) return jobCancellations.get(jobId);
  const cancellation = performJobCancellation(jobId).finally(() => jobCancellations.delete(jobId));
  jobCancellations.set(jobId, cancellation);
  return cancellation;
}

async function getJobResponse(jobId) {
  const job = await getJob(jobId) || (await getQueueResponse()).jobs[jobId];
  if (job) return { ok: true, job, cancelled: job.status === "cancelled" };
  return { ok: false, job: null, cancelled: await isCancelledJob(jobId) };
}

async function currentJobResponse() {
  const { currentJobId } = await readJobs();
  const { jobs } = await getQueueResponse();
  return { ok: true, job: nextDownloadJob(Object.values(jobs)) || jobs[currentJobId] || null };
}

function enqueueDownload(candidate, page) {
  const next = downloadIntake.then(() => createDownloadJob(candidate, page));
  downloadIntake = next.catch(() => {});
  return next.then(async ({ sourceWindowId, ...result }) => {
    if (!result.ok) return result;
    const opening = jobPageOpening.then(() => openProgressPage(result.jobId, sourceWindowId));
    jobPageOpening = opening.catch(() => {});
    try {
      await opening;
      return { ...result, progressOpened: true };
    } catch {
      return { ...result, progressOpened: false };
    }
  });
}

async function openProgressPage(jobId = null, windowId = null) {
  const base = chrome.runtime.getURL("progress.html");
  const url = jobId ? `${base}?job=${encodeURIComponent(jobId)}` : base;
  const scope = Number.isInteger(windowId) ? { windowId } : {};
  const open = (await chrome.tabs.query(scope)).find((tab) => {
    const address = tab.pendingUrl || tab.url;
    return jobId ? address?.startsWith(`${base}?job=`) : address === base;
  });
  let tab;
  if (open) {
    const update = (open.pendingUrl || open.url) === url ? { active: true } : { url, active: true };
    tab = await chrome.tabs.update(open.id, update).catch(() => null);
  }
  if (!tab) tab = await chrome.tabs.create({ ...scope, url, active: true });
  if (Number.isInteger(tab.windowId) && chrome.windows) {
    await chrome.windows.update(tab.windowId, { focused: true }).catch(() => {});
  }
  return { ok: true, tabId: tab.id };
}

function openQueuePage() {
  if (queuePageOpening) return queuePageOpening;
  queuePageOpening = openProgressPage().finally(() => { queuePageOpening = null; });
  return queuePageOpening;
}

function connectNativePort() {
  if (nativePort) return nativePort;

  const port = chrome.runtime.connectNative(NATIVE_HOST_NAME);
  nativePort = port;
  port.onMessage.addListener((response) => {
    const pending = pendingNativeRequests.get(response?.requestId);
    if (!pending) return;
    clearTimeout(pending.timer);
    pendingNativeRequests.delete(response.requestId);
    pending.resolve(response);

    if (!(response?.state === "running" && response?.managed === true)) {
      setTimeout(() => {
        if (nativePort === port) {
          try {
            port.disconnect();
          } catch {
            // Host уже мог завершиться после ответа stopped.
          }
          nativePort = null;
        }
      }, 0);
    }
  });
  port.onDisconnect.addListener(() => {
    const detail = chrome.runtime.lastError?.message || "Локальный помощник отключился";
    if (nativePort === port) nativePort = null;
    for (const [requestId, pending] of pendingNativeRequests) {
      clearTimeout(pending.timer);
      pending.reject(new Error(detail));
      pendingNativeRequests.delete(requestId);
    }
  });
  return port;
}

function sendNativeCommand(command) {
  const port = connectNativePort();
  const requestId = `${Date.now()}-${++nativeRequestCounter}`;
  const timeoutMs = command === "start" ? 25_000 : command === "stop" ? 12_000 : 4_000;

  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      pendingNativeRequests.delete(requestId);
      reject(new Error("Локальный помощник не ответил вовремя"));
    }, timeoutMs);
    pendingNativeRequests.set(requestId, { resolve, reject, timer });
    try {
      port.postMessage({ command, requestId });
    } catch (error) {
      clearTimeout(timer);
      pendingNativeRequests.delete(requestId);
      reject(error);
    }
  });
}

async function readHttpAppStatus() {
  try {
    const response = await fetch(`${APP_URL}/api/health`, { cache: "no-store" });
    const data = await response.json().catch(() => ({}));
    const online = response.ok && data.status === "ok" && response.headers.get("X-StreamDock-App") === "1";
    return {
      online,
      controlToken: online ? response.headers.get(CONTROL_TOKEN_RESPONSE_HEADER) || "" : ""
    };
  } catch {
    return { online: false, controlToken: "" };
  }
}

async function stopHttpApp(status = null) {
  const current = status?.online ? status : await readHttpAppStatus();
  if (!current.online) {
    return { ok: true, state: "stopped", managed: false, message: "StreamDock уже остановлен." };
  }
  if (!current.controlToken) {
    return {
      ok: false,
      state: "running",
      managed: false,
      message: "Безопасная остановка недоступна. Перезапустите StreamDock и повторите попытку."
    };
  }

  try {
    const response = await fetch(`${APP_URL}/api/control/shutdown`, {
      method: "POST",
      cache: "no-store",
      headers: { [CONTROL_TOKEN_HEADER]: current.controlToken }
    });
    if (response.status !== 202) {
      return {
        ok: false,
        state: "running",
        managed: false,
        message: "StreamDock отклонил команду остановки. Повторите попытку."
      };
    }
  } catch {
    // Сервер может закрыть соединение сразу после принятия команды.
  }

  for (let attempt = 0; attempt < 30; attempt += 1) {
    await wait(150);
    const refreshed = await readHttpAppStatus();
    if (!refreshed.online) {
      return { ok: true, state: "stopped", managed: false, message: "StreamDock остановлен." };
    }
  }
  return {
    ok: false,
    state: "running",
    managed: false,
    message: "StreamDock не успел остановиться. Повторите попытку через несколько секунд."
  };
}

async function runNativeOrHttpCommand(command) {
  const nativeResult = await sendNativeCommand(command);
  if (command === "stop" && nativeResult?.state === "running" && nativeResult?.managed !== true) {
    return stopHttpApp();
  }
  return nativeResult;
}

async function appCommand(command) {
  if (!["status", "start", "stop"].includes(command)) {
    return { ok: false, state: "error", managed: false, message: "Неизвестная команда приложения." };
  }
  try {
    return await runNativeOrHttpCommand(command);
  } catch {
    const httpStatus = await readHttpAppStatus();
    if (httpStatus.online) {
      if (command === "stop") return stopHttpApp(httpStatus);
      return {
        ok: true,
        state: "running",
        managed: false,
        message: "StreamDock запущен. Его можно остановить из расширения."
      };
    }
    if (command === "stop") {
      return { ok: true, state: "stopped", managed: false, message: "StreamDock остановлен." };
    }
    return {
      ok: false,
      state: "helper_missing",
      managed: false,
      message: "Локальный помощник недоступен. Запустите repair_extension.bat в папке StreamDock и перезагрузите расширение. Если StreamDock ещё не установлен, сначала выполните install.bat."
    };
  }
}

async function createDownloadJob(candidate, fallbackPage = {}) {
  if (!candidate || !isHttpUrl(candidate.url)) {
    throw new Error("Не удалось определить адрес видеопотока");
  }

  const jobId = crypto.randomUUID();
  const createdAt = Date.now();
  const telegram = telegramMedia(candidate.url);
  const youtubeUrl = youtubeVideoUrl(candidate.url);
  const instagram = instagramReel(candidate.pageUrl) || instagramReel(candidate.url) || instagramReel(fallbackPage.url);
  if (candidate.kind === "audio" || (!youtubeUrl && !instagram && !hasAudioVideo(candidate))) {
    return { ok: false, message: "Видео со звуком пока не найдено. Запустите ролик и обновите список." };
  }
  let tab;
  if (Number.isInteger(candidate.tabId)) {
    tab = await chrome.tabs.get(candidate.tabId).catch(() => null);
    const samePage = youtubeUrl ? youtubeVideoUrl(tab?.url) === youtubeUrl
      : instagram ? instagramReel(tab?.url)?.url === instagram.url
      : (candidate.pageUrl || fallbackPage.url) === tab?.url;
    const generation = tabGenerations.get(candidate.tabId);
    if (!tab?.url || !samePage ||
        (generation != null && candidate.pageGeneration != null && generation !== candidate.pageGeneration)) {
      return { ok: false, message: "Страница с видео изменилась. Обновите список и выберите ролик снова." };
    }
    fallbackPage = { url: tab.url, title: tab.title };
  }
  const title = instagram ? `Ролик Instagram ${instagram.shortcode}` : safeText(telegram?.filename || candidate.pageTitle || fallbackPage.title, "Видео со страницы", 240);
  const pageUrl = youtubeUrl || instagram?.url || (isHttpUrl(candidate.pageUrl) ? candidate.pageUrl : isHttpUrl(fallbackPage.url) ? fallbackPage.url : null);
  const streamKind = ["hls", "dash", "video"].includes(candidate.kind)
    ? candidate.kind
    : "unknown";

  const safeJob = {
    id: jobId,
    title,
    sourceHost: youtubeUrl ? "YouTube" : instagram ? "Instagram" : safeHost(candidate.url),
    includeTranscription: Boolean(instagram && candidate.includeTranscription),
    includeDetails: Boolean(instagram && candidate.includeDetails),
    supportsResume: !instagram && !telegram,
    recoveryUrl: youtubeUrl || instagram?.url || null,
    transport: telegram ? "telegram" : "http",
    status: "pending",
    stage: "queued",
    progress: null,
    message: "Загрузка начнётся после предыдущих роликов",
    error: null,
    taskId: null,
    fileName: null,
    downloadedBytes: null,
    totalBytes: null,
    speedBytesPerSecond: null,
    etaSeconds: null,
    createdAt,
    updatedAt: createdAt
  };
  const secretPayload = {
    stream_url: youtubeUrl || instagram?.url || candidate.url,
    page_url: pageUrl,
    title,
    stream_kind: streamKind,
    request_headers: youtubeUrl ? {} : sanitizeStoredHeaders(candidate.requestHeaders || {}),
    client_request_id: jobId
  };
  if (youtubeUrl && tab?.url.startsWith(`${YOUTUBE_ORIGIN}/`)) secretPayload.youtube_tab_id = tab.id;
  if (instagram) {
    const stored = await chrome.storage.session.get(`${INSTAGRAM_HEADERS_PREFIX}${candidate.tabId}`);
    // Cookies самого Instagram не берутся из запросов соседних CDN.
    secretPayload.request_headers = sanitizeStoredHeaders(stored[`${INSTAGRAM_HEADERS_PREFIX}${candidate.tabId}`] || {});
    secretPayload.request_headers.Referer = instagram.url;
    secretPayload.include_transcription = candidate.includeTranscription === true;
    secretPayload.include_details = candidate.includeDetails === true;
    const details = normalizeBrowserInstagramDetails(candidate.instagramDetails, instagram.url);
    if (secretPayload.include_details && details) secretPayload.instagram_details = details;
    if (candidate.source === "instagram" && instagramMediaUrl(candidate.instagramMediaUrl)) {
      secretPayload.instagram_media_url = candidate.instagramMediaUrl;
    }
  }
  if (telegram) {
    if (!tab?.url?.startsWith("https://web.telegram.org/k/")) {
      return { ok: false, message: "Откройте исходную вкладку Telegram с видео." };
    }
    Object.assign(secretPayload, { transport: "telegram", tab_id: tab.id, page_url: tab.url,
      filename: telegram.filename, total_bytes: telegram.totalBytes, mime_type: telegram.mimeType });
    secretPayload.request_headers = {};
  }

  try {
    await chrome.storage.session.set({ [jobSecretKey(jobId)]: secretPayload });
    await writeJob(safeJob);
  } catch (error) {
    await chrome.storage.session.remove(jobSecretKey(jobId));
    throw error;
  }
  wakeDownloadQueueIfIdle();
  return { ok: true, jobId, sourceWindowId: tab?.windowId };
}

function responseContentType(responseHeaders = []) {
  const header = responseHeaders.find((item) => String(item.name || "").toLowerCase() === "content-type");
  return String(header?.value || "").split(";", 1)[0].trim().toLowerCase();
}

function isMediaResponse(contentType) {
  return MEDIA_CONTENT_TYPES.some((type) => contentType.startsWith(type));
}

async function persistCandidate(tabId, rawCandidate, generation, expectedPage) {
  if (!Number.isInteger(tabId) || tabId < 0 || !isHttpUrl(rawCandidate.url)) return;
  if ((tabGenerations.get(tabId) || 0) !== generation) return;
  const telegram = telegramMedia(rawCandidate.url);
  if (safeHost(rawCandidate.url) === "web.telegram.org" && !telegram) return;
  const url = kinescopeMasterUrl(rawCandidate.url) || rawCandidate.url;
  const kind = telegram ? "video" : rawCandidate.kind || mediaKind(url, rawCandidate.contentType);
  if (kind === "audio") return;

  let tab;
  try {
    tab = await chrome.tabs.get(tabId);
  } catch {
    return;
  }
  if (!isHttpUrl(tab?.url) || (expectedPage && tab.url !== expectedPage)) return;

  const key = storageKey(tabId);
  const stored = await chrome.storage.session.get(key);
  if ((tabGenerations.get(tabId) || 0) !== generation) return;
  const current = Array.isArray(stored[key]) ? stored[key].filter((item) => item.pageUrl === tab.url) : [];
  const candidate = {
    url,
    kind,
    fromChildPlaylist: rawCandidate.fromChildPlaylist || url !== rawCandidate.url,
    hasAudioVideo: rawCandidate.hasAudioVideo === true && url === rawCandidate.url,
    manifestObserved: rawCandidate.manifestObserved === true,
    manifestCheckedAt: 0,
    frameId: Number.isInteger(rawCandidate.frameId) ? rawCandidate.frameId : 0,
    documentId: rawCandidate.documentId || null,
    frameOrigin: rawCandidate.frameOrigin || (rawCandidate.frameId ? null : new URL(tab.url).origin),
    contentType: rawCandidate.contentType || "",
    requestHeaders: telegram ? {} : rawCandidate.requestHeaders || {},
    pageUrl: isHttpUrl(tab.url) ? tab.url : "",
    pageTitle: String(tab.title || "Видео со страницы").slice(0, 240),
    pageGeneration: generation,
    detectedAt: Date.now(),
    tabId,
    ...(rawCandidate.source === "instagram" ? { source: "instagram",
      instagramMediaUrl: instagramMediaUrl(rawCandidate.instagramMediaUrl) ? rawCandidate.instagramMediaUrl : null,
      instagramDetails: normalizeBrowserInstagramDetails(rawCandidate.instagramDetails, tab.url) } : {}),
    ...(telegram ? { filename: telegram.filename, totalBytes: telegram.totalBytes } : {})
  };

  const previous = current.find((item) => mediaCandidateKey(item) === mediaCandidateKey(candidate));
  if (rawCandidate.manifestChecked) {
    if (previous?.url !== candidate.url || previous.documentId !== candidate.documentId) return;
    Object.assign(candidate, previous, {
      hasAudioVideo: candidate.hasAudioVideo || previous.hasAudioVideo,
      manifestCheckedAt: Date.now()
    });
  }
  if (previous && candidate.fromChildPlaylist && !rawCandidate.manifestChecked &&
      (!previous.fromChildPlaylist || previous.hasAudioVideo)) return;
  if (previous && (previous.url === candidate.url || telegram)) {
    candidate.hasAudioVideo ||= previous.hasAudioVideo === true;
    candidate.manifestObserved ||= previous.manifestObserved === true;
    candidate.manifestCheckedAt ||= previous.manifestCheckedAt || 0;
    if (candidate.kind === "unknown") candidate.kind = previous.kind;
    candidate.contentType ||= previous.contentType;
  }
  if (!telegram && previous && Object.keys(candidate.requestHeaders).length === 0) {
    candidate.requestHeaders = previous.requestHeaders || {};
  }

  const updated = [candidate, ...current.filter((item) => mediaCandidateKey(item) !== mediaCandidateKey(candidate))]
    .sort((left, right) => candidatePriority(right) - candidatePriority(left) || right.detectedAt - left.detectedAt)
    .slice(0, MAX_CANDIDATES);
  await chrome.storage.session.set({ [key]: updated });
  await chrome.action.setBadgeBackgroundColor({ tabId, color: "#315EF4" });
  const count = visibleMediaCandidates(updated, tab.url).length;
  await chrome.action.setBadgeText({ tabId, text: count ? String(count) : "" });
}

function queueCandidateMutation(tabId, persist) {
  const previousWrite = candidateWriteQueues.get(tabId) || Promise.resolve();
  const queuedWrite = previousWrite.then(persist, persist);
  candidateWriteQueues.set(tabId, queuedWrite);

  const releaseQueue = () => {
    if (candidateWriteQueues.get(tabId) === queuedWrite) {
      candidateWriteQueues.delete(tabId);
    }
  };
  void queuedWrite.then(releaseQueue, releaseQueue);
  return queuedWrite;
}

function saveCandidate(tabId, rawCandidate, generation = tabGenerations.get(tabId) || 0, expectedPage = null) {
  return queueCandidateMutation(tabId, () => persistCandidate(tabId, rawCandidate, generation, expectedPage));
}

async function listMediaCandidates(tabId) {
  const tab = await chrome.tabs.get(tabId).catch(() => null);
  if (!tab?.url) return [];
  const generation = tabGenerations.get(tabId) || 0;
  const key = storageKey(tabId);
  const readCandidates = async () => ((await chrome.storage.session.get(key))[key] || [])
    .filter(candidate => candidate.pageUrl === tab.url);
  let candidates = await readCandidates();
  if (!youtubeVideoUrl(tab.url) && !instagramPage(tab.url)) {
    const manifests = candidates.filter(item => !hasAudioVideo(item) && item.manifestObserved && item.frameOrigin &&
      (item.kind === "hls" || item.kind === "dash"))
      .sort((left, right) => left.manifestCheckedAt - right.manifestCheckedAt).slice(0, MAX_MANIFEST_CHECKS);
    await Promise.all(manifests.map(candidate => {
      const checkKey = JSON.stringify([tabId, generation, candidate.url]);
      let check = pendingManifestChecks.get(checkKey);
      if (!check) {
        const target = candidate.documentId ? { tabId, documentIds: [candidate.documentId] }
          : { tabId, frameIds: [candidate.frameId] };
        check = chrome.scripting.executeScript({ target, func: inspectMediaManifest,
          args: [candidate.url, candidate.kind, candidate.frameOrigin, Boolean(candidate.requestHeaders?.Cookie)]
        }).catch(() => []).then(results => saveCandidate(tabId, {
          ...candidate, hasAudioVideo: results.some(result => result.result === true), manifestChecked: true
        }, generation, tab.url)).catch(() => {}).finally(() => pendingManifestChecks.delete(checkKey));
        pendingManifestChecks.set(checkKey, check);
      }
      return check;
    }));
    if (manifests.length) candidates = await readCandidates();
  }
  if ((tabGenerations.get(tabId) || 0) !== generation) return [];
  const visible = visibleMediaCandidates(candidates, tab.url);
  await chrome.action.setBadgeText({ tabId, text: visible.length ? String(visible.length) : "" }).catch(() => {});
  return visible;
}

function clearCandidates(tabId, clearBadge = true) {
  return queueCandidateMutation(tabId, async () => {
    await chrome.storage.session.remove(storageKey(tabId));
    if (clearBadge) {
      const tab = await chrome.tabs.get(tabId).catch(() => null);
      const count = visibleMediaCandidates([], tab?.url).length;
      if (count) await chrome.action.setBadgeBackgroundColor({ tabId, color: "#315EF4" }).catch(() => {});
      await chrome.action.setBadgeText({ tabId, text: count ? String(count) : "" }).catch(() => {});
    }
  });
}

chrome.webRequest.onBeforeSendHeaders.addListener(
  (details) => {
    if (details.tabId < 0 || !isHttpUrl(details.url)) return;
    const youtubeRequest = youtubeSessionRequests.get(details.tabId);
    if (youtubeRequest?.videoUrl === details.url && details.initiator === YOUTUBE_ORIGIN &&
        details.frameId === 0 && details.type === "xmlhttprequest" && details.method === "GET") {
      const cookie = details.requestHeaders?.find(header => header.name.toLowerCase() === "cookie");
      youtubeRequest.sessionHeader = youtubeSessionHeader(cookie?.value);
      return;
    }
    const headers = filterRequestHeaders(details.requestHeaders);
    const previous = pendingHeaders.get(details.requestId);
    const generation = previous?.generation ?? (tabGenerations.get(details.tabId) || 0);
    pendingHeaders.set(details.requestId, { headers, generation, tabId: details.tabId });
    if (instagramPage(details.url)) {
      void chrome.storage.session.set({ [`${INSTAGRAM_HEADERS_PREFIX}${details.tabId}`]: headers });
    }
  },
  { urls: ["http://*/*", "https://*/*"], types: ["main_frame", "media", "xmlhttprequest", "other"] },
  ["requestHeaders", "extraHeaders"]
);

chrome.webRequest.onHeadersReceived.addListener(
  (details) => {
    if (details.tabId < 0 || !isHttpUrl(details.url)) return;
    const origin = pendingHeaders.get(details.requestId);
    if (!origin || origin.tabId !== details.tabId || origin.generation !== (tabGenerations.get(details.tabId) || 0)) return;
    if (details.statusCode && (details.statusCode < 200 || details.statusCode >= 400)) return;
    const contentType = responseContentType(details.responseHeaders);
    if (!isMediaResponse(contentType) && !MEDIA_URL_PATTERN.test(details.url) && !telegramMedia(details.url)) return;
    void saveCandidate(details.tabId, {
      url: details.url,
      kind: mediaKind(details.url, contentType),
      frameId: details.frameId,
      documentId: details.documentId,
      frameOrigin: details.initiator,
      manifestObserved: details.statusCode >= 200 && details.statusCode < 300,
      contentType,
      requestHeaders: origin.headers
    }, origin.generation).catch(() => {});
  },
  { urls: ["http://*/*", "https://*/*"], types: ["media", "xmlhttprequest", "other"] },
  ["responseHeaders", "extraHeaders"]
);

function forgetRequest(details) {
  pendingHeaders.delete(details.requestId);
}

chrome.webRequest.onCompleted.addListener(forgetRequest, { urls: ["http://*/*", "https://*/*"] });
chrome.webRequest.onErrorOccurred.addListener(forgetRequest, { urls: ["http://*/*", "https://*/*"] });

chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
  if (changeInfo.status !== "loading" && !changeInfo.url) return;
  tabGenerations.set(tabId, ++navigationGeneration);
  void clearCandidates(tabId).catch(() => {});
});

chrome.tabs.onRemoved.addListener((tabId) => {
  tabGenerations.delete(tabId);
  for (const [requestId, entry] of pendingHeaders) {
    if (entry.tabId === tabId) pendingHeaders.delete(requestId);
  }
  void clearCandidates(tabId, false).catch(() => {});
  void chrome.storage.session.remove(`${INSTAGRAM_HEADERS_PREFIX}${tabId}`);
});

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  const trustedMessage = sender.id === chrome.runtime.id &&
    (!sender.tab || sender.url?.startsWith(chrome.runtime.getURL("")));
  if (!trustedMessage) return false;
  if (message?.type === "LIST_CANDIDATES" && Number.isInteger(message.tabId)) {
    listMediaCandidates(message.tabId).then(candidates => sendResponse({ candidates }), () => sendResponse({ candidates: [] }));
    return true;
  }

  if (message?.type === "SAVE_CANDIDATES" && Number.isInteger(message.tabId)) {
    const candidates = Array.isArray(message.candidates) ? message.candidates.slice(0, MAX_CANDIDATES) : [];
    const generation = tabGenerations.get(message.tabId) || 0;
    Promise.all(candidates.map((candidate) => saveCandidate(message.tabId,
      { ...candidate, manifestObserved: false, manifestChecked: false }, generation, message.pageUrl)))
      .then(() => sendResponse({ ok: true }), () => sendResponse({ ok: false }));
    return true;
  }

  let operation = null;
  if (message?.type === "APP_COMMAND") {
    operation = appCommand(message.command).then(async (result) => {
      if (message.command === "start" && result.state === "running") {
        const { job } = await currentJobResponse();
        if (job?.connectionLost) await updateJob(job.id, { retryAt: null });
        wakeDownloadQueue();
      }
      return result;
    });
  } else if (message?.type === "START_DOWNLOAD") {
    operation = enqueueDownload(message.candidate, message.page);
  } else if (message?.type === "RESUME_JOB" && typeof message.jobId === "string") {
    operation = resumeDownloadJob(message.jobId);
  } else if (message?.type === "GET_JOB" && typeof message.jobId === "string") {
    operation = getJobResponse(message.jobId);
  } else if (message?.type === "GET_CURRENT_JOB") {
    operation = currentJobResponse();
  } else if (message?.type === "GET_QUEUE") {
    operation = getQueueResponse();
  } else if (message?.type === "CLEAR_QUEUE" &&
      (message.jobId == null || /^[a-zA-Z0-9_-]{8,64}$/.test(message.jobId))) {
    operation = clearSharedQueue(message.jobId);
  } else if (message?.type === "CANCEL_JOB" && typeof message.jobId === "string") {
    operation = cancelJob(message.jobId).finally(() => wakeDownloadQueue());
  } else if (message?.type === "OPEN_QUEUE") {
    operation = openQueuePage();
  }

  if (operation) {
    operation
      .then((response) => sendResponse(response))
      .catch((error) => {
        console.error("StreamDock action failed", error);
        sendResponse({
          ok: false,
          state: "error",
          message: "Не удалось выполнить действие. Перезагрузите расширение и попробуйте снова."
        });
      });
    return true;
  }

  return false;
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === DOWNLOAD_QUEUE_ALARM) wakeDownloadQueue();
});
wakeDownloadQueue();
