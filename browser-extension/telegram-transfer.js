const telegramTransfers = new Map();
const TELEGRAM_READ_MS = 20_000;

// Runs in Telegram's MAIN world: its service worker and authorized window supply
// bytes. No Telegram session keys or local application secrets enter this function.
async function readTelegramChunk(url, offset, totalBytes, pageUrl, deadline = Date.now() + 20_000) {
  if (Date.now() >= deadline) return { error: "Telegram не ответил вовремя", retryable: true };
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), deadline - Date.now());
  try {
    const parsed = new URL(url);
    if (location.href !== pageUrl || location.origin !== "https://web.telegram.org" ||
        parsed.origin !== location.origin || !/^\/k\/stream\/[^/]+$/.test(parsed.pathname)) {
      return { error: "Откройте исходную вкладку Telegram и начните загрузку снова" };
    }
    const end = Math.min(totalBytes, offset + 512 * 1024) - 1;
    const response = await fetch(url, {
      headers: { Range: `bytes=${offset}-${end}` },
      signal: controller.signal, redirect: "error"
    });
    const range = response.headers.get("Content-Range")?.match(/^bytes (\d+)-(\d+)\/(\d+)$/);
    const start = Number(range?.[1]);
    const stop = Number(range?.[2]);
    if (response.status !== 206 || !range || Number(range[3]) !== totalBytes ||
        start !== offset || stop < start || stop > end ||
        !/^video\//i.test(response.headers.get("Content-Type") || "")) {
      await response.body?.cancel();
      return {
        error: "Telegram не передал часть видео. Откройте видео и повторите загрузку",
        retryable: response.status === 408 || response.status === 429 || response.status >= 500
      };
    }
    // A service worker may return less than the requested range. Advance by its
    // actual Content-Range, not by the requested chunk size.
    const reader = response.body.getReader();
    const pieces = [];
    let length = 0;
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      length += value.length;
      if (length > stop - start + 1) {
        await reader.cancel();
        return { error: "Некорректный размер части видео" };
      }
      pieces.push(value);
    }
    if (length !== stop - start + 1) return { error: "Загрузка части видео прервалась", retryable: true };
    if (Date.now() >= deadline) return { error: "Telegram не ответил вовремя", retryable: true };
    let binary = "";
    for (const piece of pieces) {
      for (let index = 0; index < piece.length; index += 8192) {
        binary += String.fromCharCode(...piece.subarray(index, index + 8192));
      }
    }
    return { data: btoa(binary), length };
  } catch {
    return { error: "Нет ответа от Telegram. Откройте видео и повторите загрузку", retryable: true };
  } finally {
    clearTimeout(timer);
  }
}

async function telegramRequest(path, options = {}) {
  const { ok, status, data } = await downloadRequest(`${APP_URL}/api/extension/browser-download${path}`, {
    ...options, headers: { "X-StreamDock-Extension": "1", ...options.headers }
  });
  if (!ok) {
    throw telegramError(safeText(data?.detail, "Не удалось передать видео приложению"), !isRejectedRequest(status));
  }
  return data;
}

function telegramError(message, retryable = false) {
  return Object.assign(new Error(message), { retryable });
}

function stopTelegramTransfer(jobId) {
  telegramTransfers.get(jobId)?.abort();
}

function readFromTelegramTab(secret, offset, signal) {
  return new Promise((resolve, reject) => {
    const onAbort = () => finish(reject, telegramError("Загрузка отменена"));
    if (signal.aborted) { reject(telegramError("Загрузка отменена")); return; }
    const deadline = Date.now() + TELEGRAM_READ_MS;
    const timer = setTimeout(() => finish(reject, telegramError("Вкладка Telegram не ответила вовремя", true)),
      TELEGRAM_READ_MS + 1000);
    function finish(callback, value) {
      clearTimeout(timer);
      signal.removeEventListener("abort", onAbort);
      callback(value);
    }
    signal.addEventListener("abort", onAbort, { once: true });
    chrome.scripting.executeScript({
      target: { tabId: secret.tab_id, frameIds: [0] }, world: "MAIN",
      func: readTelegramChunk,
      args: [secret.stream_url, offset, secret.total_bytes, secret.page_url, deadline]
    }).then(
      (results) => finish(resolve, results[0]?.result),
      () => finish(reject, telegramError("Исходная вкладка Telegram недоступна. Откройте видео снова"))
    );
  });
}

function startTelegramTransfer(jobId, secret) {
  if (telegramTransfers.has(jobId)) return;
  const controller = new AbortController();
  telegramTransfers.set(jobId, controller);
  const { signal } = controller;
  void (async () => {
    const job = await getJob(jobId);
    if (!job?.taskId || signal.aborted) return;
    const path = `/${encodeURIComponent(job.taskId)}`;
    const status = await telegramRequest(path, { signal });
    if (isFinishedJob(status)) {
      await chrome.storage.session.remove(jobSecretKey(jobId));
      return;
    }
    let offset = status.offset;
    if (!Number.isSafeInteger(offset) || offset < 0 || offset > secret.total_bytes) {
      throw telegramError("Приложение вернуло неверный размер видео");
    }
    let recovered = Boolean(job.transferAttempts);
    while (offset < secret.total_bytes && !signal.aborted) {
      const current = await getJob(jobId);
      if (!current || current.stage === "cancelling" || isFinishedJob(current)) return;
      const part = await readFromTelegramTab(secret, offset, signal);
      if (!part?.data || part.error || !Number.isSafeInteger(part.length) ||
          part.length <= 0 || part.length > 512 * 1024) {
        throw telegramError(part?.error || "Telegram не передал часть видео", part?.retryable === true);
      }
      const bytes = Uint8Array.from(atob(part.data), (character) => character.charCodeAt(0));
      if (bytes.length !== part.length) throw telegramError("Не удалось прочитать часть видео");
      if (signal.aborted) return;
      let result;
      try {
        result = await telegramRequest(`${path}?offset=${offset}`, {
          method: "PUT", headers: { "Content-Type": "application/octet-stream" }, body: bytes, signal
        });
      } catch (error) {
        if (signal.aborted) return;
        // Even a terminal response to PUT can follow a lost successful acknowledgement.
        const accepted = await telegramRequest(path, { signal }).catch(() => null);
        if (accepted?.offset !== offset + bytes.length) throw error;
        result = accepted;
      }
      if (result.offset !== offset + bytes.length) throw telegramError("Нарушен порядок частей видео");
      offset = result.offset;
      if (recovered) {
        recovered = false;
        await updateJob(jobId, { transferAttempts: 0, transferRetryAt: null });
      }
    }
    if (!signal.aborted) await chrome.storage.session.remove(jobSecretKey(jobId));
  })().catch(async (error) => {
    if (signal.aborted) return;
    const job = await getJob(jobId);
    if (!job || job.stage === "cancelling" || isFinishedJob(job)) return;
    if (error.retryable === false) {
      await updateJob(jobId, { transferError: safeText(error.message, "Откройте видео и повторите загрузку", 300) });
    } else {
      const attempts = Math.min((job.transferAttempts || 0) + 1, CONNECTION_RETRY_MS.length);
      await updateJob(jobId, { transferAttempts: attempts, transferRetryAt: Date.now() + CONNECTION_RETRY_MS[attempts - 1] });
    }
  }).finally(() => {
    if (telegramTransfers.get(jobId) === controller) telegramTransfers.delete(jobId);
    wakeDownloadQueue();
  }).catch((error) => console.error("StreamDock could not update Telegram transfer", error));
}
