/* Shared by the popup and service worker so the badge counts the displayed list. */
function youtubeVideoUrl(value) {
  try {
    const url = new URL(value);
    if (!["http:", "https:"].includes(url.protocol) || url.username || url.password || url.port) return null;
    let videoId;
    if (["youtu.be", "www.youtu.be"].includes(url.hostname)) {
      videoId = url.pathname.match(/^\/([A-Za-z0-9_-]{11})\/?$/)?.[1];
    } else if (["youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"].includes(url.hostname)) {
      videoId = /^\/watch\/?$/.test(url.pathname)
        ? url.searchParams.get("v")
        : url.pathname.match(/^\/shorts\/([A-Za-z0-9_-]{11})\/?$/)?.[1];
    }
    return videoId?.length === 11 && /^[A-Za-z0-9_-]{11}$/.test(videoId) ? `https://www.youtube.com/watch?v=${videoId}` : null;
  } catch { return null; }
}

function instagramPage(value) {
  try {
    const url = new URL(value);
    return ["instagram.com", "www.instagram.com", "m.instagram.com"].includes(url.hostname);
  } catch { return false; }
}

function instagramReel(value) {
  try {
    const url = new URL(value);
    if (!instagramPage(value) || !["http:", "https:"].includes(url.protocol) || url.username || url.password) return null;
    const match = url.pathname.match(/^\/(?:[\w.]+\/)?(reel|reels|p|tv)\/([A-Za-z0-9_-]{1,64})\/?$/);
    if (!match || match[2] === "audio") return null;
    const kind = ["reel", "reels"].includes(match[1]) ? "reel" : match[1];
    return { url: `https://www.instagram.com/${kind}/${match[2]}/`, shortcode: match[2] };
  } catch { return null; }
}

function instagramMediaUrl(value) {
  try {
    const url = new URL(value);
    return ["http:", "https:"].includes(url.protocol) &&
      ["cdninstagram.com", "fbcdn.net"].some(domain => url.hostname === domain || url.hostname.endsWith(`.${domain}`));
  } catch { return false; }
}

function telegramMedia(value) {
  try {
    const url = new URL(value);
    if (url.origin !== "https://web.telegram.org") return null;
    const match = url.pathname.match(/^\/k\/stream\/([^/]+)$/);
    if (!match) return null;
    const info = JSON.parse(decodeURIComponent(match[1]));
    if (info.location?._ !== "inputDocumentFileLocation" || info.location.thumb_size ||
        !/^\d+$/.test(String(info.location.id)) ||
        !Number.isSafeInteger(info.size) || info.size <= 0 || info.size > 20 * 1024 ** 3 ||
        !["video/mp4", "video/webm", "video/quicktime"].includes(info.mimeType)) return null;
    return {
      key: `telegram:${info.dcId}:${info.location.id}`,
      filename: String(info.fileName || "Видео из Telegram.mp4").slice(0, 240),
      totalBytes: info.size,
      mimeType: info.mimeType
    };
  } catch {
    return null;
  }
}

function normalizeBrowserInstagramDetails(raw, pageUrl) {
  const reel = instagramReel(pageUrl);
  if (!reel || !raw || typeof raw !== "object" || raw.shortcode !== reel.shortcode || instagramReel(raw.canonical_url)?.shortcode !== reel.shortcode) return null;
  const result = { canonical_url: reel.url, shortcode: reel.shortcode };
  const textLimits = { observed_at: 40, post_id: 128, author_id: 128, username: 100, author_name: 300,
    description: 20000, published_at: 40, cover_url: 4000, media_type: 60 };
  for (const [key, limit] of Object.entries(textLimits)) {
    if (typeof raw[key] === "string" && raw[key].length <= limit) result[key] = raw[key];
  }
  if (!result.observed_at) return null;
  if (result.cover_url && !instagramMediaUrl(result.cover_url)) delete result.cover_url;
  for (const key of ["like_count", "comment_count", "view_count", "play_count"]) {
    if (Number.isSafeInteger(raw[key]) && raw[key] >= 0 && raw[key] <= 1e15) result[key] = raw[key];
  }
  for (const key of ["verified", "like_count_hidden"]) if (typeof raw[key] === "boolean") result[key] = raw[key];
  const allowedObject = (value, fields) => {
    if (!value || typeof value !== "object" || Array.isArray(value)) return null;
    return Object.fromEntries(fields.filter(key => typeof value[key] === "string" && value[key].length <= 1000).map(key => [key, value[key]]));
  };
  for (const key of ["coauthors", "tagged_users"]) {
    if (Array.isArray(raw[key])) result[key] = raw[key].slice(0, 100).map(value => allowedObject(value, ["pk", "id", "username", "full_name"])).filter(Boolean);
  }
  if (raw.location === "") result.location = "";
  else if (raw.location) result.location = allowedObject(raw.location, ["pk", "id", "name", "city", "address"]);
  if (raw.audio && typeof raw.audio === "object") {
    result.audio = {};
    for (const kind of ["music", "original_sound"]) {
      const item = allowedObject(raw.audio[kind], ["audio_id", "id", "title", "display_artist", "original_audio_title", "duration_in_ms"]);
      if (item) result.audio[kind] = item;
    }
  }
  return result;
}

function mediaCandidateKey(candidate) {
  const telegram = telegramMedia(candidate.url);
  if (telegram) return telegram.key;
  const master = kinescopeMasterUrl(candidate.url);
  return master?.split(/[?#]/, 1)[0] || candidate.url;
}

function kinescopeMasterUrl(value) {
  try {
    const url = new URL(value);
    if (url.hostname !== "kinescope.io" && !url.hostname.endsWith(".kinescope.io")) return null;
    if (!/\/(?:master|media)\.m3u8$/i.test(url.pathname)) return null;
    url.pathname = url.pathname.replace(/\/media\.m3u8$/i, "/master.m3u8");
    return url.href;
  } catch {
    return null;
  }
}

function hasAudioVideo(candidate) {
  return candidate?.hasAudioVideo === true && candidate.kind !== "audio";
}

function visibleMediaCandidates(candidates, pageUrl = null) {
  const currentPage = pageUrl || candidates[0]?.pageUrl;
  const youtubeUrl = youtubeVideoUrl(currentPage);
  if (youtubeUrl) {
    // YouTube воспроизводит раздельные фрагменты через blob/SABR. Загрузчику
    // нужна постоянная ссылка ролика, даже когда сетевые потоки не обнаружены.
    return [{ url: youtubeUrl, pageUrl: youtubeUrl, source: "youtube", kind: "video", requestHeaders: {} }];
  }
  if (instagramPage(currentPage)) {
    const reel = instagramReel(currentPage);
    if (!reel) return [];
    const matching = candidates.filter(item => instagramReel(item.pageUrl || item.url)?.url === reel.url &&
      item.kind !== "audio" && (instagramMediaUrl(item.url) || instagramReel(item.url)));
    const selected = matching.find(item => item.source === "instagram") || matching[0];
    if (!selected) return [];
    return [false, true].map(includeTranscription => ({
      ...selected, url: reel.url, pageUrl: reel.url, source: "instagram", kind: "video",
      pageTitle: `Ролик Instagram ${reel.shortcode}`, includeTranscription,
      instagramMediaUrl: selected.source === "instagram" ? selected.instagramMediaUrl || null : null
    }));
  }
  const unique = new Map();
  for (const candidate of candidates) {
    if (!hasAudioVideo(candidate)) continue;
    let url;
    try { url = new URL(candidate.url); } catch { continue; }
    if (url.hostname === "web.telegram.org" && !telegramMedia(candidate.url)) continue;
    const key = mediaCandidateKey(candidate);
    if (!unique.has(key)) unique.set(key, candidate);
  }
  const values = [...unique.values()];
  const masterDirectories = new Set(values.filter((item) =>
    /\/(master\.(m3u8|mpd)|manifest\.mpd)(?:[?#]|$)/i.test(item.url)
  ).map((item) => new URL(".", item.url).href));
  return values.filter((item) => {
    const url = new URL(item.url);
    return !/\.(m3u8|mpd)$/i.test(url.pathname) ||
      /\/(master\.(m3u8|mpd)|manifest\.mpd)$/i.test(url.pathname) ||
      !masterDirectories.has(new URL(".", url).href);
  });
}

// Self-contained: Chrome serializes this function into the selected page.
function scanPageForMedia() {
  const urls = new Map();
  const isTelegram = location.hostname === "web.telegram.org";
  if (["instagram.com", "www.instagram.com", "m.instagram.com"].includes(location.hostname)) {
    const match = location.pathname.match(/^\/(?:[\w.]+\/)?(reel|reels|p|tv)\/([A-Za-z0-9_-]{1,64})\/?$/);
    if (!match || match[2] === "audio") return [];
    const videos = [...document.querySelectorAll("video")].filter(video => {
      const bounds = video.getBoundingClientRect();
      return bounds.width > 0 && bounds.height > 0 && bounds.bottom > 0 && bounds.top < innerHeight;
    });
    if (!videos.length) return [];
    const video = videos.find(item => !item.paused) || videos[0];
    const currentSrc = video.currentSrc || video.src;
    const kind = ["reel", "reels"].includes(match[1]) ? "reel" : match[1];
    let mediaUrl = null;
    let instagramDetails = null;
    try {
      const parsed = new URL(currentSrc);
      if (videos.length === 1 && ["http:", "https:"].includes(parsed.protocol) &&
          ["cdninstagram.com", "fbcdn.net"].some(domain => parsed.hostname === domain || parsed.hostname.endsWith(`.${domain}`))) mediaUrl = parsed.href;
    } catch { /* Blob нельзя передавать локальному загрузчику. */ }
    // Начальные данные страницы связывают полный MP4 с кодом именно этого ролика.
    // Это даёт запасной источник даже при blob-проигрывателе и раздельном DASH.
    const queue = [];
    document.querySelectorAll('script[type="application/json"], script[data-sjs]').forEach(script => {
      const text = script.textContent || "";
      if (text.length > 2_000_000 || !text.includes(match[2]) || !text.includes("video_versions")) return;
      try {
        queue.push(JSON.parse(text, (key, value, context) => {
          // Большие ID не проходят через округлённый JavaScript Number.
          if (/^(?:id|pk|user_id|media_id|audio_id)$/.test(key) && typeof value === "number") {
            if (context?.source && /^\d+$/.test(context.source)) return context.source;
            return Number.isSafeInteger(value) ? String(value) : undefined;
          }
          return value;
        }));
      } catch { /* Пропускаем неполный JSON. */ }
    });
    let inspected = 0;
    while (queue.length && inspected++ < 25_000) {
      const node = queue.pop();
      if (!node || typeof node !== "object") continue;
      if ((node.code === match[2] || node.shortcode === match[2]) && Array.isArray(node.video_versions)) {
        const canonical = `https://www.instagram.com/${kind}/${match[2]}/`;
        instagramDetails = { canonical_url: canonical, shortcode: match[2], observed_at: new Date().toISOString() };
        const exactId = value => typeof value === "string" ? value.slice(0, 128) : Number.isSafeInteger(value) ? String(value) : null;
        const user = node.user || node.owner || {};
        for (const [key, value, limit] of [["post_id", exactId(node.pk || node.id), 128], ["author_id", exactId(user.pk || user.id), 128],
          ["username", user.username, 100], ["author_name", user.full_name, 300], ["media_type", node.product_type, 60]]) {
          if (typeof value === "string" && value.length <= limit) instagramDetails[key] = value;
        }
        if (typeof user.is_verified === "boolean") instagramDetails.verified = user.is_verified;
        if (node.caption === null) instagramDetails.description = "";
        else if (typeof node.caption?.text === "string" && node.caption.text.length <= 20000) instagramDetails.description = node.caption.text;
        for (const key of ["like_count", "comment_count", "view_count", "play_count"]) {
          if (Number.isSafeInteger(node[key]) && node[key] >= 0 && node[key] <= 1e15) instagramDetails[key] = node[key];
        }
        if (typeof node.like_and_view_counts_disabled === "boolean") instagramDetails.like_count_hidden = node.like_and_view_counts_disabled;
        if (typeof node.taken_at === "number" && Number.isFinite(node.taken_at) && node.taken_at > 0 && node.taken_at < 1e11) instagramDetails.published_at = new Date(node.taken_at * 1000).toISOString();
        const people = values => values.slice(0, 100).map(item => {
          const person = item?.user || item || {};
          const result = {};
          for (const key of ["pk", "id"]) { const id = exactId(person[key]); if (id !== null) result[key] = id; }
          for (const key of ["username", "full_name"]) if (typeof person[key] === "string" && person[key].length <= 300) result[key] = person[key];
          return result;
        });
        if (Array.isArray(node.coauthor_producers)) instagramDetails.coauthors = people(node.coauthor_producers);
        if (Array.isArray(node.usertags?.in)) instagramDetails.tagged_users = people(node.usertags.in);
        if (node.location === null) instagramDetails.location = "";
        else if (node.location && typeof node.location === "object") {
          instagramDetails.location = {};
          for (const key of ["pk", "id"]) { const id = exactId(node.location[key]); if (id !== null) instagramDetails.location[key] = id; }
          for (const key of ["name", "city", "address"]) if (typeof node.location[key] === "string" && node.location[key].length <= 300) instagramDetails.location[key] = node.location[key];
        }
        const clips = node.clips_metadata || {};
        const audio = {};
        for (const [audioKind, raw] of [["music", clips.music_info?.music_asset_info], ["original_sound", clips.original_sound_info]]) {
          if (!raw || typeof raw !== "object") continue;
          const result = {};
          for (const key of ["audio_id", "id", "duration_in_ms"]) { const id = exactId(raw[key]); if (id !== null) result[key] = id; }
          for (const key of ["title", "display_artist", "original_audio_title"]) if (typeof raw[key] === "string" && raw[key].length <= 300) result[key] = raw[key];
          if (Object.keys(result).length) audio[audioKind] = result;
        }
        if (Object.keys(audio).length) instagramDetails.audio = audio;
        const cover = Array.isArray(node.image_versions2?.candidates) ? [...node.image_versions2.candidates].sort((a, b) => (b.width || 0) * (b.height || 0) - (a.width || 0) * (a.height || 0))[0]?.url : null;
        if (typeof cover === "string") {
          try { const parsed = new URL(cover); if (parsed.protocol === "https:" && ["cdninstagram.com", "fbcdn.net"].some(domain => parsed.hostname === domain || parsed.hostname.endsWith(`.${domain}`))) instagramDetails.cover_url = cover; } catch {}
        }
        const version = node.video_versions.filter(item => typeof item.url === "string")
          .sort((a, b) => (b.width || 0) * (b.height || 0) - (a.width || 0) * (a.height || 0))[0];
        if (version) {
          try {
            const parsed = new URL(version.url);
            if (["http:", "https:"].includes(parsed.protocol) &&
                ["cdninstagram.com", "fbcdn.net"].some(domain => parsed.hostname === domain || parsed.hostname.endsWith(`.${domain}`))) mediaUrl = parsed.href;
          } catch { /* Используем постоянную ссылку, если прямой адрес некорректен. */ }
        }
        break;
      }
      for (const child of Object.values(node)) if (child && typeof child === "object") queue.push(child);
    }
    return [{ url: `https://www.instagram.com/${kind}/${match[2]}/`, kind: "video",
      source: "instagram", instagramMediaUrl: mediaUrl, instagramDetails }];
  }
  const add = (value, combined = false) => {
    if (typeof value !== "string" || !value.trim()) return;
    try {
      const parsed = new URL(value, document.baseURI);
      if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return;
      if (parsed.origin + parsed.pathname === location.origin + location.pathname) return;
      if (isTelegram && !/^\/k\/stream\//.test(parsed.pathname)) return;
      urls.set(parsed.href, combined || urls.get(parsed.href) === true);
    } catch { /* Blob and incomplete addresses are not ordinary network media. */ }
  };
  document.querySelectorAll("video, video source").forEach((element) => {
    const combined = element.videoWidth > 0 &&
      (element.webkitAudioDecodedByteCount > 0 || element.audioTracks?.length > 0);
    add(element.currentSrc, combined);
    // Empty src properties resolve to the page URL in some players.
    if (element.getAttribute("src")) add(element.src);
  });
  // Performance history spans in-page navigation, so it cannot identify this video.
  return [...urls].slice(0, 24).map(([url, hasAudioVideo]) => ({ url, hasAudioVideo, frameOrigin: location.origin }));
}

// Runs in the player frame so signed URLs use the browser's existing session.
async function inspectMediaManifest(url, kind, frameOrigin, includeCookies) {
  if (frameOrigin !== location.origin) return false;
  const audioCodec = /^(?:mp4a|aac|ac-3|ec-3|ac-4|opus|vorbis|flac|alac|mp3|mha1|mhm1)(?:\.|$)/i;
  const videoCodec = /^(?:avc1|avc3|hvc1|hev1|dvhe|dvh1|dvav|dva1|vp8|vp9|vp08|vp09|av01|mp4v|vvc1|vvi1|theora)(?:\.|$)/i;
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 2500);
  const maxBytes = 256 * 1024;
  try {
    const response = await fetch(url, { signal: controller.signal, redirect: "error",
      credentials: includeCookies ? "include" : "same-origin" });
    const type = response.headers.get("content-type") || "";
    if (!response.ok || !response.body || Number(response.headers.get("content-length")) > maxBytes ||
        /^(?:video|audio)\//i.test(type) && !/mpegurl/i.test(type)) return false;

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let text = "";
    let bytes = 0;
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      bytes += value.byteLength;
      if (bytes > maxBytes) return false;
      text += decoder.decode(value, { stream: true });
    }
    text += decoder.decode();
    if (kind === "hls") {
      if (!text.trimStart().startsWith("#EXTM3U")) return false;
      const attributes = (line) => Object.fromEntries(Array.from(
        line.slice(line.indexOf(":") + 1).matchAll(/(?:^|,)([A-Z0-9-]+)=(?:"([^"]*)"|([^,]*))/g),
        ([, name, quoted, plain]) => [name, quoted ?? plain]
      ));
      const lines = text.split(/\r?\n/);
      const audioGroups = new Set(lines.filter(line => line.startsWith("#EXT-X-MEDIA:"))
        .map(attributes).filter(item => item.TYPE === "AUDIO").map(item => item["GROUP-ID"]));
      return lines.filter(line => line.startsWith("#EXT-X-STREAM-INF:")).some(line => {
        const item = attributes(line);
        const codecs = (item.CODECS || "").split(",").map(codec => codec.trim());
        const video = codecs.some(codec => videoCodec.test(codec)) || /^\d+x\d+$/i.test(item.RESOLUTION || "");
        return video && (codecs.some(codec => audioCodec.test(codec)) || Boolean(item.AUDIO && audioGroups.has(item.AUDIO)));
      });
    }
    if (kind !== "dash" || /<!DOCTYPE/i.test(text)) return false;
    const manifest = new DOMParser().parseFromString(text, "application/xml").documentElement;
    if (manifest.localName !== "MPD") return false;
    const children = (node, name) => Array.from(node.children).filter(child => child.localName === name);
    return children(manifest, "Period").some(period => {
      const tracks = new Set();
      for (const set of children(period, "AdaptationSet")) {
        if (children(set, "ContentProtection").length) continue;
        for (const representation of children(set, "Representation")) {
          if (children(representation, "ContentProtection").length) continue;
          const type = representation.getAttribute("mimeType") || set.getAttribute("mimeType") || "";
          const content = set.getAttribute("contentType");
          const codecs = (representation.getAttribute("codecs") || set.getAttribute("codecs") || "").split(",")
            .map(codec => codec.trim());
          if (content === "video" || type.startsWith("video/") || codecs.some(codec => videoCodec.test(codec))) tracks.add("video");
          if (content === "audio" || type.startsWith("audio/") || codecs.some(codec => audioCodec.test(codec))) tracks.add("audio");
        }
      }
      return tracks.has("video") && tracks.has("audio");
    });
  } catch {
    return false;
  } finally {
    clearTimeout(timeout);
    controller.abort();
  }
}
