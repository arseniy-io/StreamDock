const APP_URL = "http://127.0.0.1:8765";
document.body.classList.toggle("is-page-preview", location.protocol !== "chrome-extension:");
const connectionCard = document.querySelector("#connectionCard");
const connectionTitle = document.querySelector("#connectionTitle");
const connectionText = document.querySelector("#connectionText");
const refreshButton = document.querySelector("#refreshButton");
const startButton = document.querySelector("#startButton");
const stopButton = document.querySelector("#stopButton");
const openAppButton = document.querySelector("#openAppButton");
const activeJobCard = document.querySelector("#activeJobCard");
const activeJobTitle = document.querySelector("#activeJobTitle");
const activeJobText = document.querySelector("#activeJobText");
const openProgressButton = document.querySelector("#openProgressButton");
const streamList = document.querySelector("#streamList");
const streamCount = document.querySelector("#streamCount");
const emptyState = document.querySelector("#emptyState");
const streamsTitle = document.querySelector("#streamsTitle");
const instagramDetailsOption = document.querySelector("#instagramDetailsOption");
const instagramIncludeDetails = document.querySelector("#instagramIncludeDetails");
const instagramDetailsError = document.querySelector("#instagramDetailsError");
const DETAILS_PREFERENCE = "instagram-include-details";
const JOBS_KEY = "downloadJobs";
instagramIncludeDetails.addEventListener("change", async () => {
  try {
    if (globalThis.chrome?.storage?.local) await chrome.storage.local.set({ [DETAILS_PREFERENCE]: instagramIncludeDetails.checked });
    else localStorage.setItem(DETAILS_PREFERENCE, String(instagramIncludeDetails.checked));
    instagramDetailsError.textContent = "";
  } catch { instagramDetailsError.textContent = "Выбор применится к этой загрузке. Настройку для следующего запуска сохранить не удалось."; }
});

let appOnline = false;
let appManaged = false;
let activeTab = null;
let currentDownloadJob = null;
let currentJobRead = 0;
let renderedCandidates = [];

function setConnectionState(result) {
  const state = result?.state || "error";
  appOnline = state === "running";
  appManaged = appOnline && result?.managed === true;

  connectionCard.className = "connection-card";
  const stateClass = appOnline && !appManaged ? "unmanaged" : state === "helper_missing" ? "error" : state;
  connectionCard.classList.add(`is-${stateClass}`);

  const labels = {
    checking: ["Проверяем приложение", "Связываемся с локальным помощником"],
    starting: ["Запускаем StreamDock", "Обычно это занимает несколько секунд"],
    stopping: ["Останавливаем StreamDock", "Завершаем процессы этого проекта"],
    stopped: ["StreamDock остановлен", "Нажмите «Запустить», чтобы начать работу"],
    helper_missing: ["Нужна однократная установка", result?.message],
    error: ["Не удалось выполнить действие", result?.message],
    running: appManaged
      ? ["StreamDock запущен", result?.message || "Можно скачивать видео"]
      : ["StreamDock запущен", result?.message || "Скачивание и остановка доступны"]
  };
  const [title, text] = labels[state] || labels.error;
  connectionTitle.textContent = title;
  connectionText.textContent = text || "Попробуйте ещё раз";

  const busy = state === "checking" || state === "starting" || state === "stopping";
  startButton.hidden = appOnline;
  startButton.disabled = busy || state === "helper_missing";
  startButton.textContent = state === "starting" ? "Запускаем..." : state === "error" ? "Повторить" : "Запустить";
  stopButton.hidden = !appOnline;
  stopButton.disabled = busy;
  stopButton.textContent = state === "stopping" ? "Останавливаем..." : "Остановить StreamDock";
  openAppButton.disabled = !appOnline;

  renderCandidates(renderedCandidates);
}

function safeHost(value) {
  try {
    return new URL(value).hostname;
  } catch {
    return "Источник видео";
  }
}

function downloadCandidates(candidates) {
  return visibleMediaCandidates(candidates, activeTab?.url);
}

async function collectPageCandidates() {
  const page = activeTab;
  if (!page?.id || !page.url?.startsWith("http")) return;
  try {
    const results = await chrome.scripting.executeScript({
      target: { tabId: page.id, allFrames: true },
      func: scanPageForMedia
    });
    const candidates = results.flatMap(({ result, frameId, documentId }) =>
      (result || []).map(candidate => ({ ...candidate, frameId, documentId })));
    if (candidates.length > 0) {
      await chrome.runtime.sendMessage({
        type: "SAVE_CANDIDATES",
        tabId: page.id,
        pageUrl: page.url,
        candidates
      });
    }
  } catch {
    // Системные страницы Chrome запрещают выполнение скриптов.
  }
}

async function listCandidates() {
  if (!activeTab?.id) return [];
  const response = await chrome.runtime.sendMessage({ type: "LIST_CANDIDATES", tabId: activeTab.id });
  return Array.isArray(response?.candidates) ? response.candidates : [];
}

function renderCandidates(candidates) {
  instagramDetailsOption.hidden = !candidates.some(candidate => candidate.source === "instagram");
  instagramIncludeDetails.disabled = !appOnline;
  renderedCandidates = Array.isArray(candidates) ? candidates : [];
  streamList.replaceChildren();
  streamCount.textContent = String(renderedCandidates.length);
  emptyState.hidden = renderedCandidates.length > 0;
  const instagram = instagramPage(activeTab?.url) || renderedCandidates.some(item => item.source === "instagram");
  streamList.classList.toggle("is-instagram", instagram);
  streamsTitle.textContent = instagram ? "Скачать ролик Instagram" : "Видео со звуком";
  if (instagram) {
    emptyState.querySelector("strong").textContent = instagramReel(activeTab?.url) ? "Видео пока не найдено" : "Откройте отдельный ролик";
    emptyState.querySelector("p").textContent = instagramReel(activeTab?.url)
      ? "Запустите ролик на несколько секунд и обновите список."
      : "Выберите ролик в профиле и запустите его. Для него появятся два варианта скачивания.";
  } else {
    emptyState.querySelector("strong").textContent = "Видео со звуком пока не найдено";
    emptyState.querySelector("p").textContent = "Запустите видео на странице на несколько секунд и нажмите обновить.";
  }

  renderedCandidates.forEach((candidate) => {
    const telegram = telegramMedia(candidate.url);
    const card = document.createElement("article");
    card.className = "stream-card";

    const top = document.createElement("div");
    top.className = "stream-card__top";

    const host = document.createElement("span");
    host.className = "stream-card__host";
    host.textContent = candidate.source === "instagram"
      ? candidate.includeTranscription ? "Видео, звук и транскрибация" : "Ролик Instagram"
      : safeHost(candidate.url);
    if (candidate.source === "instagram") card.classList.add("is-instagram");

    const kind = document.createElement("span");
    kind.className = "kind-badge is-recommended";
    kind.textContent = "Видео + звук";

    const url = document.createElement("p");
    url.className = "stream-card__url";
    url.textContent = telegram ? `${telegram.filename} · ${(telegram.totalBytes / 1024 / 1024).toFixed(1)} МБ` : candidate.url;
    url.title = telegram ? telegram.filename : candidate.url;

    const button = document.createElement("button");
    button.className = "primary-button";
    button.type = "button";
    button.textContent = candidate.source === "instagram" && candidate.includeTranscription
      ? "Скачать с транскрибацией" : "Скачать видео + звук";
    button.disabled = !appOnline;
    button.addEventListener("click", () => startDownload(candidate, button));

    top.append(host, kind);
    card.append(top, url);
    if (candidate.source === "instagram") {
      const hint = document.createElement("p");
      hint.className = "stream-card__recommendation";
      hint.textContent = candidate.includeTranscription
        ? "Видео, отдельное аудио и текст сохранятся в одной папке. Речь распознаётся на компьютере."
        : "Видео со звуком сохранится в отдельной папке этого ролика.";
      card.append(hint);
    }
    if (telegram) {
      const hint = document.createElement("p");
      hint.className = "stream-card__recommendation";
      hint.textContent = "Оставьте вкладку Telegram открытой до окончания загрузки.";
      card.append(hint);
    }
    card.append(button);
    streamList.append(card);
  });
}

async function checkApp() {
  setConnectionState({ state: "checking", message: "Проверяем приложение" });
  if (!globalThis.chrome?.runtime?.sendMessage) {
    try {
      const response = await fetch(`${APP_URL}/api/health`, { cache: "no-store" });
      setConnectionState(response.ok ? { state: "running", managed: false } : { state: "stopped" });
    } catch {
      setConnectionState({ state: "stopped" });
    }
    return;
  }
  const result = await chrome.runtime.sendMessage({ type: "APP_COMMAND", command: "status" });
  setConnectionState(result);
}

function isActiveJob(job) {
  return Boolean(job && !["completed", "failed", "cancelled"].includes(job.status));
}

async function loadCurrentJob() {
  if (!globalThis.chrome?.runtime?.sendMessage) return;
  const read = ++currentJobRead;
  const response = await chrome.runtime.sendMessage({ type: "GET_CURRENT_JOB" });
  if (read !== currentJobRead) return;
  currentDownloadJob = response?.job || null;
  activeJobCard.hidden = !isActiveJob(currentDownloadJob);
  if (!activeJobCard.hidden) {
    const title = {
      reconnecting: "Восстанавливаем соединение",
      queued: "Ролик в очереди",
      preparing: "Подключаемся к источнику",
      downloading: "Скачиваем видео",
      saving: "Сохраняем файлы",
      cancelling: "Отменяем загрузку"
    }[currentDownloadJob.stage] || "Обрабатываем ролик";
    const jobTitle = currentDownloadJob.title || "Откройте очередь, чтобы видеть прогресс.";
    if (activeJobTitle.textContent !== title) activeJobTitle.textContent = title;
    if (activeJobText.textContent !== jobTitle) activeJobText.textContent = jobTitle;
  }
}

globalThis.chrome?.storage?.onChanged?.addListener((changes, area) => {
  if (area === "local" && changes[JOBS_KEY]) void loadCurrentJob().catch(() => {});
});

async function runAppCommand(command) {
  if (command === "stop" && isActiveJob(currentDownloadJob)) {
    const confirmed = window.confirm("Остановка прервёт текущую загрузку. Остальные ролики будут ждать запуска StreamDock. Остановить?");
    if (!confirmed) return;
  }

  setConnectionState({ state: command === "start" ? "starting" : "stopping" });
  const result = await chrome.runtime.sendMessage({ type: "APP_COMMAND", command });
  setConnectionState(result);
  if (result?.state === "running") {
    await refreshCandidates();
  }
}

async function startDownload(candidate, button) {
  button.disabled = true;
  button.textContent = "Добавляем в очередь...";
  try {
    const response = await chrome.runtime.sendMessage({
      type: "START_DOWNLOAD",
      candidate: { ...candidate, tabId: activeTab?.id, includeDetails: candidate.source === "instagram" && instagramIncludeDetails.checked },
      page: {
        url: activeTab?.url || null,
        title: activeTab?.title || "Видео со страницы"
      }
    });
    if (response?.ok) {
      button.textContent = "Добавлено в очередь";
      if (response.progressOpened) {
        window.close();
        return;
      }
      connectionText.textContent = "Ролик добавлен. Прогресс доступен в очереди.";
      await loadCurrentJob().catch(() => {});
      return;
    }
    connectionCard.className = "connection-card is-error";
    connectionTitle.textContent = "Не удалось добавить ролик";
    connectionText.textContent = response?.message || "Обновите страницу и попробуйте снова";
  } catch {
    connectionCard.className = "connection-card is-error";
    connectionTitle.textContent = "Расширение нужно обновить";
    connectionText.textContent = "Откройте chrome://extensions, перезагрузите StreamDock и повторите скачивание.";
  }
  button.disabled = !appOnline;
  button.textContent = "Повторить скачивание";
}

async function refreshCandidates() {
  if (activeTab?.id && globalThis.chrome?.tabs?.get) {
    activeTab = await chrome.tabs.get(activeTab.id).catch(() => activeTab);
  }
  await collectPageCandidates();
  renderCandidates(downloadCandidates(await listCandidates()));
}

async function refresh() {
  refreshButton.disabled = true;
  refreshButton.setAttribute("aria-busy", "true");
  await Promise.all([checkApp(), refreshCandidates(), loadCurrentJob()]);
  refreshButton.disabled = false;
  refreshButton.removeAttribute("aria-busy");
}

refreshButton.addEventListener("click", refresh);
startButton.addEventListener("click", () => runAppCommand("start"));
stopButton.addEventListener("click", () => runAppCommand("stop"));
openAppButton.addEventListener("click", () => chrome.tabs.create({ url: APP_URL }));
openProgressButton.addEventListener("click", async () => {
  const response = await chrome.runtime.sendMessage({ type: "OPEN_QUEUE" }).catch(() => null);
  if (response?.ok) window.close();
  else {
    connectionCard.className = "connection-card is-error";
    connectionTitle.textContent = "Не удалось открыть очередь";
    connectionText.textContent = response?.message || "Обновите расширение и попробуйте снова.";
  }
});

async function initialize() {
  try {
    const saved = globalThis.chrome?.storage?.local ? (await chrome.storage.local.get(DETAILS_PREFERENCE))[DETAILS_PREFERENCE] : localStorage.getItem(DETAILS_PREFERENCE);
    instagramIncludeDetails.checked = saved !== false && saved !== "false";
  } catch { /* По умолчанию подробные сведения включены. */ }
  if (!globalThis.chrome?.tabs?.query) {
    await checkApp();
    if (new URLSearchParams(location.search).get("preview") === "long") {
      renderCandidates([
        {
          url: "https://very-long-media-domain.example.com/training/course/lesson/live/master.m3u8?temporary_access_token=preview-value-with-a-very-long-address",
          kind: "hls",
          hasAudioVideo: true
        }
      ]);
    } else if (["instagram", "instagram-offline", "instagram-profile"].includes(new URLSearchParams(location.search).get("preview"))) {
      const mode = new URLSearchParams(location.search).get("preview");
      activeTab = { url: mode === "instagram-profile" ? "https://www.instagram.com/example/reels/" : "https://www.instagram.com/reel/Example_123/" };
      setConnectionState({ state: mode === "instagram-offline" ? "stopped" : "running", managed: false });
      renderCandidates(downloadCandidates([{ url: activeTab.url, pageUrl: activeTab.url, source: "instagram", kind: "video" }]));
    } else {
      emptyState.hidden = false;
    }
    return;
  }
  [activeTab] = await chrome.tabs.query({ active: true, currentWindow: true });
  await refresh();
}

void initialize();
