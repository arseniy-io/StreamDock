const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const info = { dcId: 2, location: { _: "inputDocumentFileLocation", id: "1234567890123456789" },
  size: 900000, mimeType: "video/mp4", fileName: "sample.mp4" };
const stream = (value = info) => `https://web.telegram.org/k/stream/${encodeURIComponent(JSON.stringify(value))}`;
const page = "https://web.telegram.org/k/#-123";
const context = vm.createContext({ URL, console, setTimeout, clearTimeout, AbortController, AbortSignal,
  Uint8Array, btoa, atob, location: new URL(page) });
for (const file of ["media-candidates.js", "telegram-transfer.js"]) {
  vm.runInContext(fs.readFileSync(path.join(__dirname, "..", "browser-extension", file), "utf8"), context);
}

async function main() {
  const parsed = context.telegramMedia(stream());
  assert.equal(parsed.filename, "sample.mp4");
  assert.equal(parsed.totalBytes, 900000);
  assert.equal(context.telegramMedia("https://web.telegram.org/k/"), null);
  assert.equal(context.telegramMedia(stream().replace("web.telegram.org", "web.telegram.org.evil.test")), null);
  assert.equal(context.telegramMedia(stream({ ...info, mimeType: "image/jpeg" })), null);
  assert.equal(context.telegramMedia(stream({ ...info, location: { ...info.location, thumb_size: "m" } })), null);
  const refreshed = stream({ ...info, location: { ...info.location, file_reference: [1, 2, 3] } });
  const videos = context.visibleMediaCandidates([
    { url: refreshed, hasAudioVideo: true }, { url: stream(), hasAudioVideo: true },
    { url: "https://web.telegram.org/k/", hasAudioVideo: true },
    { url: stream({ ...info, location: { ...info.location, id: "123456" } }), hasAudioVideo: true },
    { url: stream({ ...info, location: { ...info.location, id: "234567" } }) }
  ]);
  assert.equal(videos.length, 2, "renewed file references must not inflate the count");
  assert.equal(videos[0].url, refreshed);
  const ordinary = context.visibleMediaCandidates([
    { url: "https://a.test/one/master.m3u8", hasAudioVideo: true }, { url: "https://a.test/one/media.m3u8" },
    { url: "https://a.test/two/media.m3u8", hasAudioVideo: true }, { url: "https://a.test/other.mp4" }
  ]);
  assert.equal(ordinary.length, 2, "verified playlists remain visible for both videos");

  context.document = { baseURI: page, querySelectorAll: () => [
    { currentSrc: "", src: page, getAttribute: () => null },
    { currentSrc: stream(), src: stream(), getAttribute: () => stream(), videoWidth: 360, webkitAudioDecodedByteCount: 100 }
  ] };
  context.performance = { getEntriesByType: () => [{ name: "https://old-chat.test/old.mp4" }] };
  assert.equal(context.scanPageForMedia().length, 1, "empty src and historical requests are not videos");
  assert.equal(context.scanPageForMedia()[0].hasAudioVideo, true);

  let fetches = 0;
  context.fetch = async (_url, options) => {
    fetches += 1;
    assert.equal(options.headers.Range, "bytes=0-524287");
    return new Response(new Uint8Array([0, 1, 2, 3]), {
      status: 206, headers: { "Content-Range": "bytes 0-3/900000", "Content-Type": "video/mp4" }
    });
  };
  const chunk = await context.readTelegramChunk(stream(), 0, info.size, page);
  assert.equal(chunk.length, 4, "advance by actual returned range");
  assert.deepEqual([...Buffer.from(chunk.data, "base64")], [0, 1, 2, 3]);
  assert.ok((await context.readTelegramChunk(stream(), 0, info.size, page + "4")).error);
  assert.equal(fetches, 1, "never read from a different chat or account");
  for (const response of [
    () => new Response("<html>Login</html>", { headers: { "Content-Type": "text/html" } }),
    () => new Response(new Uint8Array([1, 2]), { status: 206,
      headers: { "Content-Range": "bytes 4-5/900000", "Content-Type": "video/mp4" } }),
    () => new Response(new Uint8Array([1, 2]), { status: 206,
      headers: { "Content-Range": "bytes 0-3/900000", "Content-Type": "video/mp4" } })
  ]) {
    context.fetch = async () => response();
    assert.ok((await context.readTelegramChunk(stream(), 0, info.size, page)).error);
  }
  console.log("telegram media discovery and range transfer ok");
}
main().catch((error) => { console.error(error); process.exitCode = 1; });
