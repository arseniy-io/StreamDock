const APP_URL = "http://127.0.0.1:8765";
const JOBS_KEY = "downloadJobs";
let jobId = new URLSearchParams(location.search).get("job");
const previewMode = new URLSearchParams(location.search).get("preview");
const queueMode = !jobId && (!previewMode || previewMode.startsWith("queue-"));
const pageTitle = document.querySelector("#pageTitle");
const queuePanel = document.querySelector("#queuePanel");
const queueEmpty = document.querySelector("#queueEmpty");
const queueList = document.querySelector("#queueList");
const clearQueueButton = document.querySelector("#clearQueueButton");
const queueFeedback = document.querySelector("#queueFeedback");
const clearDialog = document.querySelector("#clearDialog");
const clearTitle = document.querySelector("#clearTitle");
const clearDescription = document.querySelector("#clearDescription");
const confirmClearButton = document.querySelector("#confirmClearButton");
const downloadCard = document.querySelector("#downloadCard");

const stateEyebrow = document.querySelector("#stateEyebrow");
const jobTitle = document.querySelector("#jobTitle");
const sourceHost = document.querySelector("#sourceHost");
const sourceQuality = document.querySelector("#sourceQuality");
const qualityValue = document.querySelector("#qualityValue");
const stateIcon = document.querySelector("#stateIcon");
const stageTitle = document.querySelector("#stageTitle");
const stageMessage = document.querySelector("#stageMessage");
const progressValue = document.querySelector("#progressValue");
const progressTrack = document.querySelector("#progressTrack");
const progressBar = document.querySelector("#progressBar");
const statsGrid = document.querySelector("#statsGrid");
const downloadedValue = document.querySelector("#downloadedValue");
const speedValue = document.querySelector("#speedValue");
const etaValue = document.querySelector("#etaValue");
const notice = document.querySelector("#notice");
const noticeTitle = document.querySelector("#noticeTitle");
const noticeText = document.querySelector("#noticeText");
const cancelButton = document.querySelector("#cancelButton");
const removeJobButton = document.querySelector("#removeJobButton");
const retryButton = document.querySelector("#retryButton");
const openFolderButton = document.querySelector("#openFolderButton");
const openQueueButton = document.querySelector("#openQueueButton");
const openAppButton = document.querySelector("#openAppButton");
const closeButton = document.querySelector("#closeButton");
const safeCloseNote = document.querySelector("#safeCloseNote");
const resultFiles = document.querySelector("#resultFiles");

let currentJob = null;
let queueData = {};
let queueOrder = [];
let queueRefresh = null;
let clearTarget = null;
let clearing = false;
const queueRows = new Map();
const finalStates = new Set(["completed", "failed", "cancelled"]);

function waitingJob(job) {
  return job.stage === "queued" && (job.status === "pending" || !job.taskId || job.resumeRequested);
}

function canClearJob(job) {
  return job?.canClear ?? Boolean(job?.id && (finalStates.has(job.status) || waitingJob(job)));
}

function formatBytes(value) {
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0) return "-";
  const units = ["Б", "КБ", "МБ", "ГБ"];
  let amount = value;
  let unit = 0;
  while (amount >= 1024 && unit < units.length - 1) {
    amount /= 1024;
    unit += 1;
  }
  const digits = unit === 0 || amount >= 100 ? 0 : amount >= 10 ? 1 : 2;
  return `${amount.toFixed(digits)} ${units[unit]}`;
}

function formatDuration(value) {
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0) return "-";
  const totalSeconds = Math.round(value);
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  return minutes > 0 ? `${minutes} мин ${seconds} сек` : `${seconds} сек`;
}

function stageLabel(stage) {
  return {
    media_ready: "Видео сохранено",
    preparing: "Подключение",
    reconnecting: "Переподключение",
    pending: "Подготовка",
    downloading: "Скачивание",
    processing: "Обработка",
    preparing_audio: "Подготовка аудио",
    details: "Сведения Instagram",
    cover: "Обложка",
    detecting_language: "Определение языка",
    waiting: "Ожидание транскрибации",
    loading_model: "Загрузка модели",
    transcribing: "Транскрибация",
    refining: "Проверка текста",
    queued: "Ожидание транскрибации",
    model: "Подготовка модели",
    gigaam_model: "Подготовка модели",
    whisper_model: "Подготовка модели",
    gigaam_transcribing: "Транскрибация",
    hybrid_selecting: "Проверка текста",
    hybrid_checking: "Проверка текста",
    saving: "Сохранение",
    cancelling: "Отменяем загрузку",
    cancel_failed: "Отмена не завершена",
    completed: "Готово",
    cancelled: "Отменено",
    error: "Ошибка",
    disconnected: "Нет связи"
  }[stage] || "Загрузка";
}

function setStateIcon(state, waiting) {
  stateIcon.className = "state-icon";
  if (state === "completed") stateIcon.classList.add("is-success");
  else if (state === "cancelled") stateIcon.classList.add("is-cancelled");
  else if (state === "failed") stateIcon.classList.add("is-error");
  else if (waiting) stateIcon.classList.add("is-waiting");
  else stateIcon.classList.add("is-working");
}

function renderJob(job) {
  if (!job) return;
  if (currentJob?.id === job.id && currentJob.updatedAt > job.updatedAt) return;
  currentJob = job;
  downloadCard.hidden = false;
  jobTitle.textContent = job.title || "Видео со страницы";
  const showFileName = !["cancelling", "cancel_failed", "cancelled"].includes(job.stage);
  sourceHost.textContent = (showFileName && job.fileName) || job.sourceHost || "Локальный видеопоток";
  document.title = queueMode ? "Очередь загрузок - StreamDock" : `${job.title || "Загрузка"} - StreamDock`;
  renderStatus(job);
}

function renderStatus(status) {
  const state = status.status || "running";
  const stage = status.stage || "preparing";
  const completed = state === "completed";
  const failed = state === "failed";
  const cancelled = state === "cancelled";
  const cancelling = stage === "cancelling";
  const cancellationFailed = stage === "cancel_failed";
  const disconnected = state === "disconnected";
  const queued = waitingJob(status);
  const waiting = queued || stage === "reconnecting" || disconnected;
  const resumable = Boolean(status.can_resume ?? status.canResume ?? currentJob?.canResume) && !completed && !cancelled;
  const terminal = completed || failed || cancelled;
  const showResults = !cancelling && !cancelled && !cancellationFailed;
  const mediaReady = showResults && Boolean(status.media_ready ?? status.mediaReady ?? currentJob?.mediaReady);
  const quality = status.videoQuality;
  sourceQuality.hidden = !Number.isSafeInteger(quality) || quality <= 0;
  qualityValue.textContent = sourceQuality.hidden ? "" : `${quality}p`;
  const reportedProgress = typeof status.progress === "number"
    ? Math.max(0, Math.min(100, status.progress))
    : null;
  const progress = completed
    ? 100
    : terminal && !resumable
      ? null
      : reportedProgress === null ? null : Math.min(99, reportedProgress);

  setStateIcon(state, waiting);
  stateEyebrow.textContent = completed ? currentJob?.includeTranscription ? "Видео и текст сохранены" : "Видео сохранено" : failed ? "Загрузка не завершена" : cancelled ? "Загрузка отменена" : "Загрузка видео";
  if (mediaReady && !terminal) stateEyebrow.textContent = "Видео сохранено";
  stageTitle.textContent = resumable ? "Загрузка прервана"
    : queued ? "В очереди" : disconnected ? "Переподключение" : stageLabel(stage);
  stageMessage.textContent = status.message || "Загрузка продолжается";
  const savedFiles = showResults && Array.isArray(status.files) ? status.files : [];
  const files = mediaReady && !terminal ? savedFiles.filter(file => file.role === "video") : savedFiles;
  resultFiles.hidden = !files.length;
  resultFiles.replaceChildren();
  files.forEach(file => {
    const link = document.createElement("a");
    link.className = "result-file";
    link.textContent = file.name;
    if (typeof file.download_url === "string" && /^\/api\/tasks\/[a-zA-Z0-9_-]+\/files\/\d+$/.test(file.download_url)) {
      link.href = `${APP_URL}${file.download_url}`;
      link.setAttribute("download", file.name);
    }
    resultFiles.append(link);
  });

  progressTrack.hidden = !showResults;
  progressValue.hidden = !showResults;
  progressTrack.classList.toggle("is-indeterminate", showResults && progress === null && !terminal && !waiting);
  progressTrack.setAttribute("aria-valuemin", "0");
  progressTrack.setAttribute("aria-valuemax", "100");
  if (progress !== null) {
    progressBar.style.width = `${progress}%`;
    progressValue.textContent = `${Math.round(progress)}%`;
    progressTrack.setAttribute("aria-valuenow", String(Math.round(progress)));
  } else {
    progressBar.style.width = terminal || waiting ? "0" : "38%";
    progressValue.textContent = completed
      ? "100%"
      : terminal ? (cancelled ? "Отменено" : "Не завершено") : waiting ? "Ожидание" : "В процессе";
    progressTrack.removeAttribute("aria-valuenow");
  }

  const downloaded = status.downloadedBytes ?? status.downloaded_bytes;
  const total = status.totalBytes ?? status.total_bytes;
  const speed = status.speedBytesPerSecond ?? status.speed_bytes_per_second;
  const eta = status.etaSeconds ?? status.eta_seconds;
  statsGrid.hidden = !showResults || (downloaded == null && total == null && speed == null && eta == null);
  downloadedValue.textContent = total ? `${formatBytes(downloaded || 0)} из ${formatBytes(total)}` : formatBytes(downloaded);
  speedValue.textContent = speed ? `${formatBytes(speed)}/с` : "-";
  etaValue.textContent = formatDuration(eta);

  const limited = completed && (status.details_status === "limited" || status.details_status === "error" || currentJob?.detailsStatus === "limited" || currentJob?.detailsStatus === "error");
  notice.hidden = !(failed || limited);
  notice.classList.toggle("is-error", failed);
  if (failed) {
    noticeTitle.textContent = cancellationFailed ? "Не удалось удалить все файлы"
      : savedFiles.length ? "Обработка ролика не завершена" : "Не удалось завершить загрузку";
    noticeText.textContent = status.error || "Вернитесь на страницу с видео и попробуйте снова.";
  } else if (limited) {
    noticeTitle.textContent = "Видео сохранено. Часть сведений недоступна";
    noticeText.textContent = "Полученные показатели и причины отсутствия данных записаны в файле «Ролик.md».";
  }

  const canCancelFailedJob = failed && (resumable || savedFiles.length || cancellationFailed);
  const canRemove = queueMode && canClearJob(currentJob);
  removeJobButton.hidden = !canRemove;
  removeJobButton.disabled = clearing;
  cancelButton.hidden = canRemove || (terminal && !canCancelFailedJob) || !currentJob?.id;
  cancelButton.disabled = cancelling;
  cancelButton.textContent = cancelling ? "Отменяем..." : resumable ? "Удалить скачанные части" : "Отменить загрузку";
  retryButton.hidden = !resumable && !(status.connectionLost && status.connectionAttempts >= 3);
  retryButton.textContent = resumable ? "Продолжить загрузку" : "Запустить StreamDock";
  openFolderButton.hidden = !completed && !((failed || mediaReady) && savedFiles.length);
  if (completed && (status.folder_name || currentJob?.folderName)) {
    sourceHost.textContent = `Папка: ${status.folder_name || currentJob.folderName}`;
  }
  closeButton.hidden = queueMode || !terminal;
  safeCloseNote.textContent = resumable
    ? "Скачанные части сохранены. Нажмите «Продолжить загрузку», когда соединение восстановится."
    : terminal
    ? completed ? "Все файлы готовы. Эту вкладку можно закрыть, а папку ролика перенести целиком."
      : failed && savedFiles.length
        ? "Сохранённые файлы доступны через «Открыть папку». Чтобы повторить обработку, вернитесь на страницу ролика."
        : "Эту вкладку можно закрыть. Для новой загрузки вернитесь на страницу ролика."
    : mediaReady ? "Видео уже сохранено. Текст создаётся из локального файла. Эту вкладку можно закрыть."
    : "Эту вкладку можно закрыть: очередь продолжит работать в фоне.";
}

function renderCancelled(task = {}) {
  renderJob({
    ...currentJob,
    ...task,
    title: task.title || currentJob?.title || "Загрузка отменена",
    sourceHost: task.sourceHost || currentJob?.sourceHost || "StreamDock",
    status: "cancelled",
    stage: "cancelled",
    progress: null,
    message: "Загрузка отменена",
    fileName: null
  });
}

function queueLabel(job) {
  if (job.stage === "cancel_failed") return stageLabel(job.stage);
  if (job.status === "failed") return job.canResume ? "Можно продолжить" : "Не завершено";
  if (job.status === "completed") return "Готово";
  if (waitingJob(job)) return "В очереди";
  if (job.stage === "downloading" && typeof job.progress === "number") {
    return `Скачивание · ${Math.min(99, Math.round(job.progress))}%`;
  }
  return stageLabel(job.stage);
}

function renderQueue(jobs) {
  queueData = jobs;
  queuePanel.hidden = false;
  const entries = Object.values(jobs);
  const admitted = (job) => !waitingJob(job) && Boolean(job.taskId || job.submissionAttempted);
  const active = entries.filter((job) => !finalStates.has(job.status)).sort((a, b) =>
    Number(admitted(b)) - Number(admitted(a)) || (a.queuedAt || a.createdAt) - (b.queuedAt || b.createdAt));
  const history = entries.filter((job) => finalStates.has(job.status)).sort((a, b) =>
    (b.updatedAt || b.createdAt) - (a.updatedAt || a.createdAt));
  const ordered = [...active, ...history];
  if (!jobs[jobId]) jobId = ordered[0]?.id || null;
  queueEmpty.hidden = ordered.length > 0;
  downloadCard.hidden = !jobId;
  clearQueueButton.hidden = ordered.length === 0;
  clearQueueButton.disabled = clearing || !ordered.some(canClearJob);
  const ids = ordered.map((job) => job.id);
  const focused = document.activeElement;
  for (const [id] of queueRows) if (!jobs[id]) queueRows.delete(id);
  for (const job of ordered) {
    if (!queueRows.has(job.id)) {
      const row = document.createElement("li");
      const button = document.createElement("button");
      button.type = "button";
      button.className = "secondary-button queue-row";
      button.dataset.jobId = job.id;
      button.setAttribute("aria-controls", "downloadCard");
      const title = document.createElement("span");
      const state = document.createElement("span");
      title.className = "queue-row__title";
      state.className = "queue-row__state";
      button.append(title, state);
      button.addEventListener("click", () => {
        jobId = button.dataset.jobId;
        renderQueue(queueData);
      });
      row.append(button);
      queueRows.set(job.id, { row, button, title, state });
    }
    const { button, title, state } = queueRows.get(job.id);
    const nextTitle = job.title || "Видео со страницы";
    const nextLabel = queueLabel(job);
    if (title.textContent !== nextTitle) title.textContent = nextTitle;
    if (state.textContent !== nextLabel) state.textContent = nextLabel;
    button.setAttribute("aria-pressed", String(job.id === jobId));
  }
  if (ids.join() !== queueOrder.join()) {
    queueList.replaceChildren(...ids.map((id) => queueRows.get(id).row));
    queueOrder = ids;
    if (focused?.dataset?.jobId) {
      (queueRows.get(focused.dataset.jobId)?.button || queueRows.get(jobId)?.button || queueEmpty)
        .focus({ preventScroll: true });
    }
  }
  if (jobId && JSON.stringify(currentJob) !== JSON.stringify(jobs[jobId])) {
    renderJob(jobs[jobId]);
  } else {
    removeJobButton.disabled = clearing;
  }
}

function refreshQueue() {
  if (queueRefresh || clearing) return queueRefresh;
  queueRefresh = chrome.runtime.sendMessage({ type: "GET_QUEUE" })
    .then((response) => {
      if (!clearing && response?.ok) renderQueue(response.jobs || {});
    }).catch(() => {}).finally(() => { queueRefresh = null; });
  return queueRefresh;
}

function onJobsChanged(changes, area) {
  if (area !== "local" || !changes[JOBS_KEY]) return;
  const { newValue, oldValue } = changes[JOBS_KEY];
  if (queueMode) {
    void refreshQueue();
    return;
  }
  const job = newValue?.[jobId];
  const previous = oldValue?.[jobId];
  if (job && (!currentJob || job.updatedAt !== previous?.updatedAt)) renderJob(job);
  else if (!job && previous?.stage === "cancelling") renderCancelled();
}

function confirmQueueCleanup(selected = null) {
  if (clearing) return;
  clearTarget = selected;
  clearTitle.textContent = selected ? "Убрать запись из очереди?" : "Очистить очередь?";
  clearDescription.textContent = selected
    ? selected.status === "completed"
      ? "Запись исчезнет из списка. Видео доступно в папке загрузок."
      : "Запись и сохранённые части незавершённой загрузки будут удалены."
    : "Будут убраны ожидающие и завершившиеся записи. Скачанные части прерванных загрузок будут удалены.";
  confirmClearButton.textContent = selected ? "Убрать из очереди" : "Очистить очередь";
  clearDialog.returnValue = "";
  clearDialog.showModal();
}

async function clearQueue() {
  if (clearDialog.returnValue !== "clear" || clearing) return;
  const selected = clearTarget;
  clearing = true;
  clearQueueButton.disabled = true;
  removeJobButton.disabled = true;
  queueFeedback.classList.remove("is-error");
  queueFeedback.textContent = "Убираем записи из очереди";
  let response;
  try {
    response = await chrome.runtime.sendMessage({ type: "CLEAR_QUEUE", jobId: selected?.id });
  } catch {
    response = null;
  } finally {
    clearing = false;
  }
  if (!response?.ok) {
    queueFeedback.classList.add("is-error");
    queueFeedback.textContent = response?.message || "Не удалось очистить очередь. Повторите попытку.";
    renderQueue(queueData);
    return;
  }
  renderQueue(response.jobs || {});
  if (Object.keys(response.errors || {}).length) {
    queueFeedback.classList.add("is-error");
    queueFeedback.textContent = "Некоторые записи остались. Проверьте доступ к скачанным частям и повторите очистку.";
  } else if (selected && response.keptActive?.includes(selected.id)) {
    queueFeedback.textContent = "Эта загрузка уже выполняется. Чтобы остановить её, нажмите «Отменить загрузку».";
  } else {
    queueFeedback.textContent = response.removed?.length ? "Записи убраны из очереди." : "Записей для очистки уже нет.";
  }
  if (selected || clearQueueButton.hidden || clearQueueButton.disabled) {
    (queueRows.get(jobId)?.button || queueEmpty).focus({ preventScroll: true });
  }
}

async function cancelDownload() {
  if (!currentJob?.id || currentJob.stage === "cancelling") return;
  const previous = currentJob;
  renderJob({
    ...currentJob,
    status: "running",
    stage: "cancelling",
    canResume: false,
    progress: null,
    message: "Останавливаем загрузку и удаляем файлы",
    error: null
  });
  try {
    const response = await chrome.runtime.sendMessage({ type: "CANCEL_JOB", jobId: previous.id });
    if (jobId !== previous.id) return;
    if (response?.job) renderJob(response.job);
    else if (response?.removed || response?.cancelled) renderCancelled();
    else throw new Error();
  } catch {
    if (jobId !== previous.id) return;
    if (currentJob.updatedAt === previous.updatedAt) renderJob(previous);
    notice.hidden = false;
    notice.classList.add("is-error");
    noticeTitle.textContent = "Очистка ещё не завершена";
    noticeText.textContent = "Проверьте, запущен ли StreamDock, и нажмите «Отменить загрузку» ещё раз.";
  }
}

async function startAndRetry() {
  const selected = jobId;
  retryButton.disabled = true;
  retryButton.textContent = "Запускаем...";
  const resumable = currentJob?.canResume === true;
  try {
    const status = await chrome.runtime.sendMessage({ type: "APP_COMMAND", command: "status" });
    const result = status?.state === "running"
      ? status
      : await chrome.runtime.sendMessage({ type: "APP_COMMAND", command: "start" });
    if (result?.state === "running") {
      if (resumable) {
        const response = await chrome.runtime.sendMessage({ type: "RESUME_JOB", jobId: selected });
        if (jobId !== selected) return;
        if (response?.job) renderJob(response.job);
        if (!response?.ok) throw new Error();
      }
    } else {
      if (jobId !== selected) return;
      notice.hidden = false;
      notice.classList.add("is-error");
      noticeTitle.textContent = "StreamDock не запустился";
      noticeText.textContent = result?.message || "Запустите install.bat и повторите попытку.";
    }
  } catch {
    if (jobId !== selected) return;
    notice.hidden = false;
    notice.classList.add("is-error");
    noticeTitle.textContent = "Не удалось продолжить загрузку";
    noticeText.textContent = "Обновите вкладку и повторите попытку. Скачанные части сохранены";
  } finally {
    retryButton.disabled = false;
    retryButton.textContent = currentJob?.canResume ? "Продолжить загрузку" : "Запустить StreamDock";
  }
}

async function openFolder() {
  if (!currentJob?.taskId) return;
  const selected = jobId;
  openFolderButton.disabled = true;
  try {
    const response = await fetch(`${APP_URL}/api/tasks/${encodeURIComponent(currentJob.taskId)}/open-folder`, { method: "POST" });
    if (!response.ok) throw new Error();
  } catch {
    if (jobId !== selected) return;
    notice.hidden = false;
    notice.classList.add("is-error");
    noticeTitle.textContent = "Не удалось открыть папку";
    noticeText.textContent = "Откройте папку downloads внутри проекта вручную.";
  } finally {
    openFolderButton.disabled = false;
  }
}

function renderPreview() {
  const preview = {
    id: "preview",
    title: previewMode === "long"
      ? "Очень длинное название учебного эфира о переходе от подробного чертежа к первой рабочей версии кода без сокращений"
      : "Эфир 4 - Из чертежа в первый код",
    sourceHost: "kinescope.io",
    taskId: "preview-task",
    status: "running",
    stage: "downloading",
    progress: 67,
    videoQuality: 1080,
    message: "Скачиваем видеопоток",
    downloadedBytes: 213_490_073,
    totalBytes: 318_590_976,
    speedBytesPerSecond: 7_340_032,
    etaSeconds: 17
  };
  if (previewMode === "resumable" || previewMode === "resumable-long") {
    Object.assign(preview, {
      title: previewMode === "resumable-long" ? "Очень длинное название учебного эфира о переходе от подробного чертежа к первой рабочей версии кода без сокращений" : preview.title,
      status: "failed", stage: "error", canResume: true, progress: 91,
      message: "Загрузка прервана. Скачанные части сохранены",
      error: "Сервер видео перестал передавать данные. Проверьте соединение и продолжите загрузку",
      downloadedBytes: 3_900_000_000, totalBytes: 4_200_000_000,
      speedBytesPerSecond: null, etaSeconds: null
    });
  }
  if (previewMode === "empty") {
    Object.assign(preview, { title: "Подготавливаем загрузку", taskId: null, stage: "preparing", progress: null,
      videoQuality: null,
      message: "Передаём видео локальному приложению", downloadedBytes: null, totalBytes: null,
      speedBytesPerSecond: null, etaSeconds: null });
  }
  if (previewMode === "queued") {
    Object.assign(preview, {
      status: "pending", stage: "queued", taskId: null, progress: null,
      videoQuality: null,
      message: "Загрузка начнётся после предыдущих роликов", downloadedBytes: null, totalBytes: null,
      speedBytesPerSecond: null, etaSeconds: null
    });
  } else if (previewMode === "reconnecting-long") {
    Object.assign(preview, {
      title: "Очень длинное название учебного эфира о переходе от подробного чертежа к первой рабочей версии кода без сокращений",
      stage: "reconnecting", message: "Восстанавливаем соединение с сервером видео",
      speedBytesPerSecond: null, etaSeconds: null
    });
  }
  if (previewMode?.startsWith("instagram")) {
    Object.assign(preview, { title: "Ролик Instagram Example_123", sourceHost: "Instagram",
      includeTranscription: true, stage: "gigaam_transcribing", message: "Распознаём речь из скачанного ролика",
      downloadedBytes: null, totalBytes: null, speedBytesPerSecond: null, etaSeconds: null });
    if (previewMode === "instagram-completed") {
      Object.assign(preview, { status: "completed", stage: "completed", progress: 100,
        folderName: "Ролик Instagram Example_123 9c271bd1", fileCount: 5,
        message: "Видео, аудио и транскрибация сохранены в одной папке" });
    } else if (previewMode === "instagram-failed") {
      Object.assign(preview, { status: "failed", stage: "error", progress: null, fileCount: 3,
        message: "Транскрибация не завершена", error: "В аудиодорожке не удалось обнаружить речь. Видео и аудио сохранены в папке ролика." });
    }
  }
  renderJob(preview);
}

cancelButton.addEventListener("click", cancelDownload);
clearQueueButton.addEventListener("click", () => confirmQueueCleanup());
removeJobButton.addEventListener("click", () => confirmQueueCleanup(currentJob));
clearDialog.addEventListener("close", clearQueue);
retryButton.addEventListener("click", startAndRetry);
openFolderButton.addEventListener("click", openFolder);
openQueueButton.addEventListener("click", async () => {
  openQueueButton.disabled = true;
  const result = await chrome.runtime.sendMessage({ type: "OPEN_QUEUE" }).catch(() => null);
  openQueueButton.disabled = false;
  if (!result?.ok) {
    notice.hidden = false;
    notice.classList.add("is-error");
    noticeTitle.textContent = "Не удалось открыть очередь";
    noticeText.textContent = "Откройте очередь через значок StreamDock в Chrome.";
  }
});
openAppButton.addEventListener("click", () => chrome.tabs.create({ url: APP_URL }));
closeButton.addEventListener("click", () => window.close());

async function initialize() {
  pageTitle.textContent = queueMode ? "Очередь загрузок" : "Загрузка видео";
  openQueueButton.hidden = !jobId || queueMode;
  if (previewMode === "queue-empty" || previewMode === "queue-demo") {
    document.title = "Очередь загрузок - StreamDock";
    renderQueue(previewMode === "queue-empty" ? {} : {
      one: { id: "one", title: "Очень длинное название видео для проверки очереди на узком экране",
        status: "running", stage: "reconnecting", progress: 65, taskId: "preview", createdAt: 1, updatedAt: 1 },
      two: { id: "two", title: "Второй ролик", status: "pending", stage: "queued", createdAt: 2, updatedAt: 2 },
      three: { id: "three", title: "Видео сохранено", status: "completed", stage: "completed", createdAt: 0, updatedAt: 0 },
      four: { id: "four", title: "Видео недоступно", status: "failed", stage: "error", createdAt: 0, updatedAt: 0,
        error: "Откройте страницу с видео и добавьте ролик снова." }
    });
    return;
  }
  if (previewMode || !globalThis.chrome?.runtime?.sendMessage) {
    renderPreview();
    return;
  }
  let response;
  try {
    chrome.storage.onChanged.addListener(onJobsChanged);
    if (queueMode) {
      renderQueue({});
      await refreshQueue();
      setInterval(() => {
        if (document.visibilityState !== "hidden") void refreshQueue();
      }, 2000);
      return;
    }
    response = await chrome.runtime.sendMessage({ type: "GET_JOB", jobId });
  } catch {
    renderJob({
      title: "Расширение было перезагружено",
      sourceHost: "Обновите эту вкладку",
      status: "failed",
      stage: "error",
      message: "Старая страница потеряла связь со StreamDock",
      error: "Нажмите Ctrl+R, чтобы восстановить состояние загрузки."
    });
    return;
  }
  if (currentJob) return;
  if (!response?.job) {
    if (response?.cancelled) {
      renderCancelled();
      return;
    }
    renderJob({
      title: "Загрузка больше не хранится",
      sourceHost: "StreamDock",
      status: "failed",
      stage: "error",
      message: "Эта запись уже удалена из истории",
      error: "Если файл не появился в downloads, начните загрузку заново."
    });
    return;
  }

  renderJob(response.job);
}

void initialize();
