// 字幕君：背景 service worker，負責和本機伺服器溝通（網頁本身不能直接連 localhost）。
// 伺服器位址和連線密碼可以在選單裡改（例如 Linux 上的 Chrome 連到 Mac 的伺服器）
let SERVER = "http://127.0.0.1:8765";
let KEY = "";
const settingsReady = chrome.storage.local.get({ server: SERVER, key: "" }).then((s) => {
  SERVER = s.server || SERVER;
  KEY = s.key || "";
});
chrome.storage.onChanged.addListener((ch) => {
  if (ch.server) SERVER = ch.server.newValue || "http://127.0.0.1:8765";
  if (ch.key) KEY = ch.key.newValue || "";
});
const headers = () => (KEY ? { "X-Jimaku-Key": KEY } : {});

// 片段要依序送出（同一段聲音可能被切成好幾塊，順序不能亂）。
// 伺服器還沒開時先存著（最多約 3 分鐘份量），等伺服器開了再一起補送，
// 這樣影片播到一半才開伺服器，已經緩衝好的部分也不會漏掉。
let queue = Promise.resolve();
let backlog = [];
const MAX_BACKLOG = 400;

async function sendChunk(item) {
  await settingsReady;
  const r = await fetch(`${SERVER}/chunk?${item.params}`, { method: "POST", body: item.body, headers: headers() });
  if (!r.ok) throw new Error("HTTP " + r.status);
}

async function flush(item) {
  if (item) backlog.push(item);
  if (backlog.length > MAX_BACKLOG) backlog = backlog.slice(-MAX_BACKLOG);
  while (backlog.length) {
    await sendChunk(backlog[0]); // 失敗就丟出例外，留在 backlog 下次再試
    backlog.shift();
  }
}

function b64ToBytes(b64) {
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

chrome.runtime.onMessage.addListener((msg, _sender, reply) => {
  if (msg.type === "chunk") {
    const params = new URLSearchParams({
      sid: msg.sid, mime: msg.mime || "", align: msg.align || "end",
      start: msg.start ?? "", end: msg.end ?? "", tso: msg.tso || 0, initlen: msg.initLen || 0,
    });
    const item = { params: params.toString(), body: b64ToBytes(msg.b64) };
    queue = queue
      .then(() => flush(item))
      .then(() => reply({ ok: true }))
      .catch((e) => reply({ ok: false, error: String(e) }));
    return true;
  }
  if (msg.type === "poll") {
    const params = new URLSearchParams({ sid: msg.sid, t: msg.t, paused: msg.paused ? "1" : "0",
      active: msg.active === false ? "0" : "1" });
    settingsReady
      .then(() => fetch(`${SERVER}/subs?${params}`, { headers: headers() }))
      .then((r) => {
        if (backlog.length) queue = queue.then(() => flush(null)).catch(() => {});
        return r.json();
      })
      .then(reply)
      .catch(() => reply({ offline: true }));
    return true;
  }
  return false;
});
