const LOCAL = "http://127.0.0.1:8765";
let SERVER = LOCAL, KEY = "";
const headers = () => (KEY ? { "X-Jimaku-Key": KEY } : {});
const DEFAULTS = { enabled: true, mode: "both", fontSize: 28, waitSubs: true, prepSec: 15, onlyClicked: true, stopAutoplay: false };
const $ = (id) => document.getElementById(id);

chrome.storage.local.get({ server: LOCAL, key: "" }).then((s) => {
  SERVER = s.server || LOCAL;
  KEY = s.key || "";
  $("server").value = SERVER === LOCAL ? "" : SERVER;
  $("key").value = KEY;
  if (SERVER !== LOCAL || location.search.includes("options") || window.innerWidth > 400) $("remote").open = true;
  refresh();
});

// 儲存伺服器設定：別台電腦的位址需要使用者同意擴充功能連過去
$("save").onclick = async () => {
  let url = $("server").value.trim() || LOCAL;
  if (!/^https?:\/\//.test(url)) url = "http://" + url;
  let u;
  try { u = new URL(url); } catch (e) { $("saved").textContent = "位址格式不對"; return; }
  if (!u.port && u.protocol === "http:") u.port = "8765";
  url = u.origin;
  if (!["127.0.0.1", "localhost"].includes(u.hostname)) {
    const ok = await chrome.permissions.request({ origins: [url + "/*"] });
    if (!ok) { $("saved").textContent = "沒有允許連線"; return; }
  }
  SERVER = url;
  KEY = $("key").value.trim();
  await chrome.storage.local.set({ server: SERVER, key: KEY });
  $("saved").textContent = "已儲存";
  refresh();
};

chrome.storage.local.get(DEFAULTS).then((s) => {
  $("enabled").checked = s.enabled;
  $("waitSubs").checked = s.waitSubs;
  $("onlyClicked").checked = s.onlyClicked;
  $("stopAutoplay").checked = s.stopAutoplay;
  $("prepSec").value = String(s.prepSec);
  document.querySelector(`input[name=mode][value=${s.mode}]`).checked = true;
  $("fontSize").value = s.fontSize;
  $("fsv").textContent = s.fontSize;
});

$("enabled").onchange = (e) => chrome.storage.local.set({ enabled: e.target.checked });
$("waitSubs").onchange = (e) => chrome.storage.local.set({ waitSubs: e.target.checked });
$("onlyClicked").onchange = (e) => chrome.storage.local.set({ onlyClicked: e.target.checked });
$("stopAutoplay").onchange = (e) => chrome.storage.local.set({ stopAutoplay: e.target.checked });
$("prepSec").onchange = (e) => chrome.storage.local.set({ prepSec: Number(e.target.value) });
for (const r of document.querySelectorAll("input[name=mode]")) {
  r.onchange = () => chrome.storage.local.set({ mode: r.value });
}
$("fontSize").oninput = (e) => {
  $("fsv").textContent = e.target.value;
  chrome.storage.local.set({ fontSize: Number(e.target.value) });
};

async function config(body) {
  const r = await fetch(`${SERVER}/config`, { method: "POST", body: JSON.stringify(body), headers: headers() });
  show(await r.json());
}
$("lang").onchange = (e) => config({ lang: e.target.value }).catch(offline);
$("translator").onchange = (e) => config({ translator: e.target.value }).catch(offline);

function offline() {
  $("remote").open = true; // 連不到 → 直接打開伺服器設定
  $("status").innerHTML = `<span class="off">● 連不到伺服器</span><br>${SERVER}`;
}

function show(s) {
  $("lang").value = s.lang;
  $("translator").value = s.translator;
  let html = '<span class="on">● 伺服器運作中</span>';
  const mins = (sec) => sec < 60 ? "不到 1 分鐘" : `${Math.floor(sec / 60)} 分鐘`;
  if (s.models === "unloaded") html += `<br>模型：已釋放省電（${mins(s.models_since)}前），播影片時會自動重新載入`;
  else if (s.models === "loading") html += "<br>模型：載入中…";
  else if (s.models === "loaded") html += "<br>模型：已載入" +
    (s.idle_minutes ? `（閒置 ${s.idle_minutes} 分鐘會自動釋放）` : "");
  if (s.rate) html += `<br>處理速度：${s.rate} 倍${s.rate < 1 ? "（比播放慢，會需要先等久一點）" : ""}`;
  for (const st of s.streams || []) {
    html += `<br>影片 ${st.t}s：原文領先 ${st.ahead}s，中文領先 ${st.ready ?? "?"}s，共 ${st.subs} 句` +
      (st.untranslated ? `（${st.untranslated} 句還沒翻）` : "");
    if (st.error) html += `<br><span class="off">${st.error}</span>`;
  }
  if (!(s.streams || []).length) html += "<br>等待影片播放…";
  $("status").innerHTML = html;
}

async function refresh() {
  try {
    const r = await fetch(`${SERVER}/status`, { headers: headers() });
    const j = await r.json();
    if (j.error) {
      $("status").innerHTML = `<span class="off">● ${j.error}</span>`;
      $("remote").open = true; // 密碼錯 → 直接打開伺服器設定
      return;
    }
    show(j);
  } catch (e) {
    offline();
  }
}
setInterval(refresh, 1000);
