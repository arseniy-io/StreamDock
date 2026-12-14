const DOWNLOAD_QUEUE_ALARM = "streamdock-download-queue";
const TASK_POLL_MS = 1500;
const CONNECTION_RETRY_MS = [1500, 3000, 6000, 12_000, 20_000];
const SUBMISSION_FAILURE_LIMIT = 4;
const FINISHED_JOB_STATES = new Set(["completed", "failed", "cancelled"]);
const REQUEST_STATES = new Set(["missing", "active", "interrupted", "cancelling", "cancel_failed", ...FINISHED_JOB_STATES]);
let queueTimer = null;
let queueRunning = false;
let queueWakePending = false;
let queueAlarmEnabled = null;

function isFinishedJob(job) {
  return FINISHED_JOB_STATES.has(job.status);
}

function nextQueuedAt(jobs) {
  return Object.values(jobs).reduce(
    (next, job) => Math.max(next, (job.queuedAt || job.createdAt || 0) + 1), Date.now()
  );
}

function nextDownloadJob(jobs) {
  // Finish work already accepted by the app, including after upgrading the extension.
  const admitted = (job) => Boolean((job.taskId && !job.resumeRequested) ||
    (job.stage !== "queued" && job.submissionAttempted));
  return jobs.filter((job) => !isFinishedJob(job)).sort((left, right) =>
    Number(admitted(right)) - Number(admitted(left)) ||
    (left.queuedAt || left.createdAt || 0) - (right.queuedAt || right.createdAt || 0)
  )[0];
}

function wakeDownloadQueue(delay = 0) {
  if (queueRunning) {
    queueWakePending = true;
    return;
  }
  if (queueTimer !== null) clearTimeout(queueTimer);
  queueTimer = setTimeout(() => {
    queueTimer = null;
    void runDownloadQueue();
  }, delay);
}

function wakeDownloadQueueIfIdle() {
  if (queueTimer === null) wakeDownloadQueue();
}

async function runDownloadQueue() {
  if (queueRunning) return;
  queueRunning = true;
  let delay;
  try {
    delay = await pollDownloadQueue();
  } catch (error) {
    console.error("StreamDock queue check failed", error);
    delay = CONNECTION_RETRY_MS.at(-1);
  } finally {
    queueRunning = false;
    const wakePending = queueWakePending;
    queueWakePending = false;
    if (wakePending || delay != null) wakeDownloadQueue(wakePending ? 0 : delay);
  }
}

async function keepQueueAlarm(enabled) {
  if (queueAlarmEnabled === enabled) return;
  if (enabled) {
    // Timers are fast while the worker lives. An alarm wakes it if Chrome suspends it.
    if (!await chrome.alarms.get(DOWNLOAD_QUEUE_ALARM)) {
      await chrome.alarms.create(DOWNLOAD_QUEUE_ALARM, { periodInMinutes: 1 });
    }
  } else {
    await chrome.alarms.clear(DOWNLOAD_QUEUE_ALARM);
  }
  queueAlarmEnabled = enabled;
}

async function downloadRequest(url, options = {}) {
  const controller = new AbortController();
  const external = options.signal;
  const abort = () => controller.abort();
  if (external?.aborted) abort();
  else external?.addEventListener("abort", abort, { once: true });
  const timer = setTimeout(() => controller.abort(), 10_000);
  try {
    const response = await fetch(url, { cache: "no-store", ...options, signal: controller.signal });
    const data = await response.json().catch(() => ({}));
    return { ok: response.ok, status: response.status, data };
  } finally {
    clearTimeout(timer);
    external?.removeEventListener("abort", abort);
  }
}

async function postDownload(secret) {
  const telegram = secret.transport === "telegram";
  const { youtube_tab_id, ...streamPayload } = secret;
  const payload = telegram ? {
    filename: secret.filename, total_bytes: secret.total_bytes,
    mime_type: secret.mime_type, client_request_id: secret.client_request_id
  } : streamPayload;
  const headers = { "Content-Type": "application/json", "X-StreamDock-Extension": "1" };
  if (!telegram && Number.isInteger(youtube_tab_id)) {
    const session = await readYouTubeSession(youtube_tab_id, payload.stream_url);
    if (session) headers["X-StreamDock-YouTube-Session"] = session;
  }
  return downloadRequest(`${APP_URL}/api/extension/${telegram ? "browser-download" : "download"}`, {
    method: "POST",
    headers, redirect: "error",
    body: JSON.stringify(payload)
  });
}

async function sharedQueueRequest(path = "", options = {}) {
  try {
    const response = await downloadRequest(`${APP_URL}/api/extension/queue${path}`, {
      ...options, headers: { "X-StreamDock-Extension": "1", "Content-Type": "application/json" }
    });
    return response.ok ? response.data : null;
  } catch {
    return null;
  }
}

function observedJob(job) {
  return {
    job_id: job.id, title: safeText(job.title, "Видео со страницы", 260),
    source_host: /^[\w.-]{1,255}$/.test(job.sourceHost || "") ? job.sourceHost : "",
    queued_at: job.queuedAt || job.createdAt || 0,
    finished: isFinishedJob(job) ? job.status : null
  };
}

function sharedJob(entry, local) {
  const task = entry.task;
  const localTransition = local && (
    (local.resumeRequested && isFinishedJob(task)) ||
    (local.stage === "cancelling" && task.status !== "cancelled") ||
    (task.interrupted && !isFinishedJob(local))
  );
  return {
    ...local, ...(!localTransition && taskSnapshotFields(local || {}, task)),
    id: entry.job_id, title: entry.title, sourceHost: entry.source_host || local?.sourceHost,
    createdAt: local?.createdAt || entry.queued_at, queuedAt: entry.queued_at,
    updatedAt: Math.max(local?.updatedAt || 0, entry.updated_at || 0),
    shared: true, canClear: entry.can_clear && !localTransition
  };
}

async function getQueueResponse() {
  const { jobs } = await readJobs();
  const entries = Object.values(jobs).filter((job) =>
    /^[a-zA-Z0-9_-]{8,64}$/.test(job.id) && (job.taskId || job.submissionAttempted || isFinishedJob(job))
  ).slice(0, 250).map(observedJob);
  const shared = entries.length
    ? await sharedQueueRequest("/sync", { method: "POST", body: JSON.stringify(entries) })
    : await sharedQueueRequest();
  if (!Array.isArray(shared?.jobs)) return { ok: true, jobs, shared: false };
  const removed = new Set(shared.removed || []);
  if (removed.size) await forgetQueueJobs(removed);
  const merged = Object.fromEntries(Object.entries(jobs).filter(([id]) => !removed.has(id)));
  for (const entry of shared.jobs) {
    if (!entry?.job_id || !entry.task) continue;
    merged[entry.job_id] = sharedJob(entry, jobs[entry.job_id]);
  }
  return { ok: true, jobs: merged, shared: true };
}

async function clearSharedQueue(jobId) {
  const before = await getQueueResponse();
  if (!before.shared) return { ok: false, message: "Запустите актуальный StreamDock и повторите очистку." };
  const suffix = jobId ? `?job_id=${encodeURIComponent(jobId)}` : "";
  const result = await sharedQueueRequest(`/clear${suffix}`, { method: "POST" });
  if (!Array.isArray(result?.removed)) {
    return { ok: false, message: "Не удалось очистить очередь. Проверьте связь со StreamDock и попробуйте ещё раз." };
  }
  const localWaiting = Object.values(before.jobs).filter((job) =>
    (!jobId || job.id === jobId) && !job.shared && job.stage === "queued"
  ).map((job) => job.id);
  const removed = new Set(result.removed);
  await forgetQueueJobs(removed, localWaiting);
  const after = await getQueueResponse();
  const errors = { ...result.errors };
  if (jobId && after.jobs[jobId] && !removed.has(jobId) && !result.kept_active?.includes(jobId)) {
    errors[jobId] ||= "Запись ещё в очереди. Повторите очистку.";
  }
  return { ...after, removed: [...removed], errors, keptActive: result.kept_active };
}

async function requestReceipt(jobId, { cancel = false, onlyUnaccepted = false } = {}) {
  const suffix = cancel ? `/cancel${onlyUnaccepted ? "?only_unaccepted=true" : ""}` : "";
  try {
    const response = await downloadRequest(`${APP_URL}/api/extension/requests/${encodeURIComponent(jobId)}${suffix}`, {
      method: cancel ? "POST" : "GET", headers: { "X-StreamDock-Extension": "1" }
    });
    return response.ok && REQUEST_STATES.has(response.data?.state) ? response.data : null;
  } catch {
    return null;
  }
}

function recoverableSource(job) {
  const url = job.recoveryUrl;
  if (!url || (youtubeVideoUrl(url) !== url && instagramReel(url)?.url !== url)) return null;
  return {
    client_request_id: job.id, stream_url: url, page_url: url, title: job.title, stream_kind: "video",
    request_headers: {}, include_transcription: job.includeTranscription, include_details: job.includeDetails
  };
}

function isRejectedRequest(status) {
  return status >= 400 && status < 500 && status !== 408 && status !== 429;
}

function isMediaDnsFailure(response) {
  return response.status === 503 && response.data?.detail?.code === "media_dns_unavailable";
}

async function retryConnection(job, patch = {}) {
  const attempts = Math.min((job.connectionAttempts || 0) + 1, CONNECTION_RETRY_MS.length);
  const delay = CONNECTION_RETRY_MS[attempts - 1];
  await updateJob(job.id, {
    status: job.taskId && !job.resumeRequested ? "running" : "pending",
    stage: "reconnecting",
    message: "Восстанавливаем связь со StreamDock",
    error: null, speedBytesPerSecond: null, etaSeconds: null, connectionLost: true,
    ...patch,
    connectionAttempts: attempts, retryAt: Date.now() + delay
  });
  return delay;
}

async function failDownloadJob(job, message, error, canResume = false) {
  stopTelegramTransfer(job.id);
  await updateJob(job.id, {
    status: "failed", stage: "error", message, error, canResume,
    retryAt: null, connectionAttempts: 0, connectionLost: false, resumeRequested: false
  });
}

async function acceptDownload(job, data) {
  await updateJob(job.id, {
    taskId: data.task_id,
    stage: "preparing",
    bundleId: typeof data.bundle_id === "string" && /^[a-f0-9]{32}$/.test(data.bundle_id)
      ? data.bundle_id : job.bundleId || null,
    folderName: safeText(data.folder_name, job.folderName || "", 180) || null,
    message: job.resumeRequested || job.recovering ? "Продолжаем с сохранённого места" : "Начинаем скачивание",
    connectionAttempts: 0, sourceAttempts: 0, submissionFailures: 0, retryAt: null, connectionLost: false,
    canResume: false, resumeRequested: false, recovering: false, error: null
  });
  return 0;
}

function hasReceiptTask(receipt) {
  return Boolean(receipt?.task_id && ["active", "completed", "failed"].includes(receipt.state));
}

async function rejectUnconfirmedJob(job, message, error) {
  const receipt = await requestReceipt(job.id, { cancel: true, onlyUnaccepted: true });
  if (hasReceiptTask(receipt)) return acceptDownload(job, receipt);
  if (receipt?.state !== "cancelled" && !(receipt?.state === "interrupted" && !receipt.recoverable)) {
    return retryConnection(job);
  }
  await failDownloadJob(job, message, error);
  await chrome.storage.session.remove(jobSecretKey(job.id));
  return 0;
}

async function reconcileSubmission(job, response) {
  if (response?.data?.detail?.code === "app_stopping") return retryConnection(job);
  const receipt = await requestReceipt(job.id);
  if (!receipt) return retryConnection(job);
  if (hasReceiptTask(receipt)) return acceptDownload(job, receipt);
  if (receipt.state === "missing" || (receipt.state === "interrupted" && receipt.recoverable)) {
    const submissionFailures = (job.submissionFailures || 0) + 1;
    if (submissionFailures < SUBMISSION_FAILURE_LIMIT) {
      return retryConnection(job, {
        submissionFailures, connectionLost: false, message: "StreamDock не принял задачу. Повторяем"
      });
    }
    // Atomically fence off any delayed POST before letting the next job start.
    return rejectUnconfirmedJob(job, "StreamDock не принял загрузку",
      "Проверьте свободное место и доступ к видео. Очередь продолжится со следующего ролика.");
  }
  await failDownloadJob(job, "StreamDock не принял загрузку",
    "Проверьте свободное место и доступ к видео. Следующий ролик продолжит скачиваться.");
  await chrome.storage.session.remove(jobSecretKey(job.id));
  return 0;
}

async function submitDownloadJob(job) {
  const stored = job.resumeRequested ? {} : await chrome.storage.session.get(jobSecretKey(job.id));
  const secret = stored[jobSecretKey(job.id)] || (!job.resumeRequested && recoverableSource(job));
  if (!job.resumeRequested && !secret) {
    if (job.submissionAttempted) {
      return rejectUnconfirmedJob(job, "Нужна исходная страница",
        "Откройте страницу с видео и добавьте ролик в очередь снова.");
    }
    await failDownloadJob(job, "Данные этой загрузки больше недоступны",
      "Вернитесь на страницу с видео и добавьте его в очередь снова.");
    return 0;
  }

  const prepared = await updateJob(job.id, {
    status: "pending", submissionAttempted: true,
    ...(job.stage === "reconnecting" ? {} : {
      stage: "preparing",
      message: job.resumeRequested ? "Продолжаем с сохранённого места" : "Подключаемся к источнику видео"
    })
  });
  if (!prepared || isFinishedJob(prepared) || prepared.stage === "cancelling") return 0;

  let response;
  try {
    response = job.resumeRequested
      ? await downloadRequest(`${APP_URL}/api/extension/download/${encodeURIComponent(job.taskId)}/resume`, {
        method: "POST", headers: { "X-StreamDock-Extension": "1" }
      })
      : await postDownload(secret);
  } catch {
    return reconcileSubmission(job);
  }
  if (isMediaDnsFailure(response)) {
    const sourceAttempts = (job.sourceAttempts || 0) + 1;
    if (sourceAttempts <= 3) {
      return retryConnection(job, {
        sourceAttempts, connectionLost: false,
        message: "Восстанавливаем соединение с сервером видео"
      });
    }
    return rejectUnconfirmedJob(job, "Сервер видео недоступен",
      safeText(response.data.detail.message, "Откройте страницу с видео и попробуйте снова.", 300));
  }
  if (isRejectedRequest(response.status)) {
    if (job.submissionAttempted && !job.taskId && !job.resumeRequested) {
      return rejectUnconfirmedJob(job, "Не удалось начать загрузку",
        safeText(response.data?.detail, "Откройте страницу с видео и попробуйте снова.", 300));
    }
    await failDownloadJob(job, job.resumeRequested ? "Не удалось продолжить загрузку" : "Не удалось начать загрузку",
      safeText(response.data?.detail, "Откройте страницу с видео и попробуйте снова.", 300));
    await chrome.storage.session.remove(jobSecretKey(job.id));
    return 0;
  }
  const taskId = safeText(response.data?.task_id, "", 80);
  if (!response.ok || !taskId) return reconcileSubmission(job, response);
  return acceptDownload(job, { ...response.data, task_id: taskId });
}

async function resumeDownloadJob(jobId) {
  const result = await queueJobMutation(async () => {
    const { jobs, currentJobId } = await readJobs();
    const job = jobs[jobId];
    if (job?.resumeRequested) return { ok: true, job };
    if (job?.status !== "failed" || !job.taskId || !job.canResume) return { ok: false, job };
    const resumed = {
      ...job, status: "pending", stage: "queued", canResume: false, resumeRequested: true,
      queuedAt: nextQueuedAt(jobs), updatedAt: Math.max(Date.now(), (job.updatedAt || 0) + 1),
      message: "Загрузка продолжится после предыдущих роликов", error: null,
      connectionAttempts: 0, retryAt: null
    };
    jobs[jobId] = resumed;
    await persistJobs(jobs, currentJobId);
    return { ok: true, job: resumed };
  });
  if (!result.job) {
    const { jobs } = await getQueueResponse();
    const job = jobs[jobId];
    if (!job?.shared || !job.canResume) return { ok: false, job };
    const response = await downloadRequest(`${APP_URL}/api/extension/download/${encodeURIComponent(job.taskId)}/resume`, {
      method: "POST", headers: { "X-StreamDock-Extension": "1" }
    });
    return { ok: response.ok, job: (await getQueueResponse()).jobs[jobId] };
  }
  if (result.ok) wakeDownloadQueueIfIdle();
  return result;
}

function taskSnapshotFields(job, task) {
  const files = Array.isArray(task.files) ? task.files.slice(0, 60).map((file) => ({
    name: safeText(file.name, "Файл", 260),
    role: safeText(file.role, "other", 40),
    download_url: /^\/api\/tasks\/[a-zA-Z0-9_-]+\/files\/\d+$/.test(file.download_url) ? file.download_url : null
  })) : [];
  const telegramRetrying = !isFinishedJob(task) && job.transferRetryAt > Date.now();
  return {
    taskId: safeText(task.task_id, job.taskId, 80),
    status: task.status,
    stage: telegramRetrying ? "reconnecting" : safeText(task.stage, "preparing", 40),
    progress: safeNumber(task.progress),
    message: telegramRetrying ? "Возобновляем передачу из Telegram" : safeText(task.message, "Загрузка продолжается", 300),
    error: task.status === "failed" ? safeText(job.transferError || task.error, "", 300) || null : null,
    canResume: task.can_resume === true,
    mediaReady: task.media_ready === true,
    files,
    fileName: files[0]?.name || null,
    folderName: safeText(task.folder_name, job.folderName || "", 180) || null,
    fileCount: files.length,
    warnings: Array.isArray(task.warnings) ? task.warnings.slice(0, 30).map((value) => safeText(value, "", 300)) : [],
    detailsStatus: ["disabled", "available", "limited", "error"].includes(task.details_status) ? task.details_status : "disabled",
    videoQuality: safeNumber(task.video_quality) ?? job.videoQuality ?? null,
    downloadedBytes: safeNumber(task.downloaded_bytes),
    totalBytes: safeNumber(task.total_bytes),
    speedBytesPerSecond: safeNumber(task.speed_bytes_per_second),
    etaSeconds: safeNumber(task.eta_seconds),
    connectionAttempts: 0, retryAt: null, connectionLost: false
  };
}

function storeTaskSnapshot(job, task, options) {
  return updateJob(job.id, taskSnapshotFields(job, task), options);
}

async function recoverRequest(job, missingTask) {
  const receipt = await requestReceipt(job.id);
  if (!receipt) return retryConnection(job);
  if (receipt.state === "interrupted" && receipt.recoverable) {
    await updateJob(job.id, { taskId: null, stage: "preparing", status: "pending", recovering: true,
      resumeRequested: false, message: "Восстанавливаем загрузку после перезапуска", retryAt: null });
    return 0;
  }
  if (receipt.state === "active") return retryConnection(job, { connectionLost: false });
  if (receipt.state === "cancelling") {
    await updateJob(job.id, { status: "running", stage: "cancelling", cancellationSent: true, retryAt: null });
    return 0;
  }
  if (receipt.state === "cancel_failed") {
    await storeCancellationFailure(job.id, receipt.error);
    return 0;
  }
  if (receipt.state === "cancelled") {
    await finishJobCancellation(job.id, "Загрузка отменена");
    return 0;
  }
  if (receipt.state === "completed") {
    await updateJob(job.id, { status: "completed", stage: "completed", message: "Файлы уже сохранены", error: null });
  } else {
    if (receipt.state === "missing" && !missingTask) return retryConnection(job, { connectionLost: false });
    await failDownloadJob(job, "Не удалось подтвердить состояние загрузки",
      "Проверьте папку downloads. Если готового файла нет, откройте источник и добавьте ролик снова.");
  }
  await chrome.storage.session.remove(jobSecretKey(job.id));
  return 0;
}

async function pollDownloadQueue() {
  const { jobs } = await readJobs();
  const job = nextDownloadJob(Object.values(jobs));
  await keepQueueAlarm(Boolean(job));
  if (!job) return null;
  if (job.retryAt > Date.now()) return job.retryAt - Date.now();
  if (job.stage === "cancelling" || jobCancellations.has(job.id)) {
    const result = await cancelJob(job.id);
    if (result.ok) return 0;
    if (result.connected) return TASK_POLL_MS;
    return retryConnection(job, { status: "running", stage: "cancelling", message: result.job?.message });
  }
  if (!job.taskId || job.resumeRequested) return submitQueuedJob(job);

  const next = nextDownloadJob(Object.values(jobs).filter((item) =>
    (!item.taskId || item.resumeRequested) && item.stage !== "cancelling"
  ));
  const startingTelegram = job.transport === "telegram" && job.stage !== "queued" && !telegramTransfers.has(job.id);
  if (next && !(next.retryAt > Date.now()) && !startingTelegram &&
      Array.isArray((await sharedQueueRequest())?.jobs)) return submitQueuedJob(next);

  let response;
  try {
    response = await downloadRequest(`${APP_URL}/api/tasks/${encodeURIComponent(job.taskId)}`);
  } catch {
    return retryConnection(job);
  }
  if (response.status === 404) return recoverRequest(job, true);
  const task = response.data;
  if (task?.interrupted) return retryConnection(job);
  if (!response.ok || !["pending", "running", ...FINISHED_JOB_STATES].includes(task?.status)) {
    return recoverRequest(job, false);
  }
  if (task.status === "cancelled") {
    stopTelegramTransfer(job.id);
    await finishJobCancellation(job.id, safeText(task.message, "Загрузка отменена", 300));
    return 0;
  }
  const updated = await storeTaskSnapshot(job, task);
  if (!updated || updated.stage === "cancelling") return 0;
  if (isFinishedJob(updated)) {
    stopTelegramTransfer(job.id);
    await chrome.storage.session.remove(jobSecretKey(job.id));
    return 0;
  }
  if (updated.stage !== "queued" && job.transport !== "http" &&
      !telegramTransfers.has(job.id) && !(updated.transferRetryAt > Date.now())) {
    if (updated.transferError) {
      await telegramRequest(`/${encodeURIComponent(job.taskId)}/fail`, { method: "POST" }).catch(() => {});
    } else {
      const key = jobSecretKey(job.id);
      const secret = (await chrome.storage.session.get(key))[key];
      if (secret?.transport === "telegram") startTelegramTransfer(job.id, secret);
    }
  }
  return TASK_POLL_MS;
}

function submitQueuedJob(job) {
  const submission = submitDownloadJob(job).finally(() => jobSubmissions.delete(job.id));
  jobSubmissions.set(job.id, submission);
  return submission;
}
