// 字幕君：content script（隔離環境）。
// 1. 把 inject.js 抓到的聲音片段轉給背景程式 → 本機伺服器
// 2. 依 <video> 的播放時間，把字幕畫在影片上
(() => {
  const TAG = "__jimaku__";
  const IN_FRAME = window !== window.top;
  // 常見廣告公司的網域：整個框框（iframe）都是廣告 → 這一頁的字幕君完全不動作
  const AD_HOST = /(^|\.)(doubleclick\.net|googlesyndication\.com|googleadservices\.com|imasdk\.googleapis\.com|googletagservices\.com|adnxs\.com|amazon-adsystem\.com|criteo\.com|criteo\.net|taboola\.com|outbrain\.com|teads\.tv|spotxchange\.com|spotx\.tv|springserve\.com|innovid\.com|moatads\.com|adsrvr\.org|pubmatic\.com|rubiconproject\.com|smartadserver\.com|yieldmo\.com|connatix\.com|primis\.tech|aniview\.com|vidazoo\.com|ex\.co|playwire\.com|sharethrough\.com|adform\.net|openx\.net|33across\.com|undertone\.com|seedtag\.com|unrulymedia\.com|vdo\.ai|minutemedia-prebid\.com)$/i;
  const AD_FRAME = IN_FRAME && AD_HOST.test(location.hostname);
  if (AD_FRAME) return;
  // 影片外面包著的框框 id / class 看起來像廣告（ad、ads、advert、preroll、sponsored、ima-ad…）
  // 單獨的 ad / ads 後面不能接「-」：YouTube 播放器看過廣告後會一直掛著 ad-created、ad-interrupting 這類 class
  const AD_WORD = /(^|[\s_-])((ad|ads)([\s_]|$)|(advert|adverts|advertisement|advertising|preroll|pre-roll|midroll|sponsor|sponsored|ima-ad-container|vast|adunit|ad-slot|adslot|adbox|ad-container|adcontainer)([\s_-]|$))/i;
  function looksLikeAd(v) {
    let el = v, n = 0;
    while (el && el !== document.body && n++ < 10) {
      const name = (el.id || "") + " " + (el.getAttribute && el.getAttribute("class") || "");
      if (AD_WORD.test(name)) return true;
      if (el.getAttribute && /^(ad|advertisement|廣告)$/i.test(el.getAttribute("aria-label") || "")) return true;
      el = el.parentElement;
    }
    return false;
  }
  // 擴充功能被重新載入後，舊分頁裡這份程式就失效了：安靜停下，不要一直報錯
  const alive = () => { try { return !!chrome.runtime?.id; } catch (e) { return false; } };
  const DEFAULTS = { enabled: true, mode: "both", fontSize: 28, waitSubs: true, prepSec: 15, onlyClicked: true, stopAutoplay: false };
  let settings = { ...DEFAULTS };

  const urlToSid = new Map();
  const audioSids = new Set();
  let latestSid = null;
  const subsBySid = new Map(); // sid → Map(start → sub)
  let status = { ahead: 0, error: "", offline: false, models: "loaded" };

  // ---------------- 字幕還沒好就鎖住播放 ----------------
  // 伺服器回報：從播放位置往後「原文＋譯文都準備好」幾秒（ready），以及處理速度 rate
  // （每 1 秒真實時間能把幾秒影片做好）。
  //   播到還沒準備好的地方 → 暫停，而且鎖住：使用者按播放、或播放器自己繼續播，都會馬上再暫停。
  //   等準備好的秒數到達目標才自動繼續播：
  //     rate ≥ 1（處理比播放快）：目標 15 秒，之後就不會再停。
  //     rate < 1（處理比播放慢）：影片剩 L 秒，目標是 L ×（1 − rate）＋ 5 秒，播完前才不會被追上。
  //   YouTube 只會預先緩衝有限的長度：暫停中 15 秒都沒進展（緩衝用完）就先繼續播，免得永遠卡住。
  //   影片開頭、或跳到還沒處理過的地方：先準備好「開始前先準備」設定的秒數（預設 15 秒）才播。
  // 不想等的話，在擴充功能選單取消「字幕還沒好就先暫停影片」。
  const PAUSE_BELOW = 0.6, MAX_RESUME = 600;
  const prepSec = () => Math.max(0, Number(settings.prepSec) || 0);
  const minResume = () => Math.max(prepSec(), 8);
  let needPrep = new Set();  // 這些串流還沒做「開始前先準備」
  const seenSids = new Set();
  let known = { sid: null, from: 0, end: 0 }; // 伺服器說：影片 from～end 秒已經都準備好
  let holding = null;   // 正在被鎖住的 <video>
  let target = 15;
  let rate = null;
  let lastProgress = 0, lastEnd = 0;
  // 估計失準的自動修正：繼續播放後 90 秒內又因為字幕不夠而停下 → 代表上次估太樂觀，下次要準備的秒數加倍；
  // 連續 5 分鐘都沒再停 → 慢慢降回來。跳時間造成的暫停不算。
  let boost = 1, lastResumeAt = 0, lastSeekAt = 0, lastStallAt = 0;

  const leftOf = (video) =>
    (video.duration && isFinite(video.duration) ? video.duration : Infinity) - video.currentTime;

  function resumeTarget(video) {
    const left = leftOf(video);
    let need = minResume();
    const r = rate === null ? null : rate * 0.85; // 留一點餘裕
    if (r !== null && r < 1) need = Math.max(need, (isFinite(left) ? left : 300) * (1 - r) + 5);
    return Math.min(need * boost, MAX_RESUME, Math.max(0.5, left - 0.5));
  }

  // 目前位置往後已準備好幾秒；剛跳到伺服器還沒回報過的位置就當 0
  function readyAt(video, sid) {
    const t = video.currentTime;
    if (known.sid !== sid || t < known.from - 1 || t > known.end) return 0;
    return known.end - t;
  }

  function canHold(video) {
    return settings.enabled && settings.waitSubs && !status.offline && !status.error &&
      !video.ended && !document.querySelector(".ad-showing"); // YouTube 廣告時不鎖
  }

  function enforce(video, sid) {
    if (holding && holding !== video) holding = null;
    if (!canHold(video)) {
      if (holding) { holding = null; video.play().catch(() => {}); }
      return;
    }
    const ready = readyAt(video, sid);
    if (!seenSids.has(sid)) { seenSids.add(sid); needPrep.add(sid); } // 新影片
    if (needPrep.has(sid) && ready >= Math.min(prepSec(), leftOf(video) - 0.5)) needPrep.delete(sid);
    if (holding) {
      target = resumeTarget(video);
      const stuck = Date.now() - lastProgress > 15000 && ready >= 3; // 緩衝用完了，等也沒用
      if (ready >= target || stuck) {
        holding = null;
        needPrep.delete(sid);
        lastResumeAt = Date.now();
        video.play().catch(() => {});
      } else if (!video.paused) {
        video.pause(); // 鎖住：不管是誰按了播放
      }
    } else if (!video.paused && (ready < PAUSE_BELOW || needPrep.has(sid))) {
      const now = Date.now();
      const bySeek = now - lastSeekAt < 3000;
      if (!bySeek && !needPrep.has(sid)) { // 開頭準備、跳時間都不算「卡住」
        if (now - lastStallAt > 300000) boost = 1;              // 很久沒卡了，回到原本的估計
        if (lastResumeAt && now - lastResumeAt < 90000) boost = Math.min(boost * 2, 16); // 剛播沒多久又卡
        lastStallAt = now;
      }
      holding = video;
      lastProgress = Date.now();
      target = resumeTarget(video);
      video.pause();
    }
  }

  // 影片一有動靜（開始播、時間前進、跳時間）就馬上檢查，不用等下一次輪詢
  let lastCur = null;
  const hooked = new WeakSet();
  function hookVideo(video) {
    if (hooked.has(video)) return;
    hooked.add(video);
    const check = () => { if (lastCur && lastCur.video === video) enforce(video, lastCur.sid); };
    for (const ev of ["play", "playing", "timeupdate", "seeking"]) video.addEventListener(ev, check);
    video.addEventListener("seeking", () => {
      lastSeekAt = Date.now();
      if (lastCur && lastCur.video === video) needPrep.add(lastCur.sid); // 跳到新位置：也先準備
    }, true);
    video.addEventListener("seeked", () => { lastSeekAt = Date.now(); check(); pollSoon(); });
  }

  // ---------------- 設定 ----------------
  const tellPage = () => window.postMessage({ [TAG]: true, type: "enable", value: settings.enabled }, "*");
  chrome.storage.local.get(DEFAULTS).then((s) => { settings = s; tellPage(); });
  chrome.storage.onChanged.addListener((ch) => {
    for (const k in ch) settings[k] = ch[k].newValue;
    tellPage();
    render(true);
  });

  // ---------------- 轉送聲音 ----------------
  const toB64 = (buf) => {
    const u = new Uint8Array(buf);
    let s = "";
    for (let i = 0; i < u.length; i += 0x8000) s += String.fromCharCode.apply(null, u.subarray(i, i + 0x8000));
    return btoa(s);
  };

  window.addEventListener("message", (ev) => {
    if (ev.source !== window || !ev.data || !ev.data[TAG]) return;
    const m = ev.data;
    if (m.type === "url" && typeof m.url === "string") urlToSid.set(m.url, String(m.sid));
    else if (m.type === "stream") audioSids.add(String(m.sid));
    else if (m.type === "chunk" && settings.enabled && m.data instanceof ArrayBuffer) {
      latestSid = String(m.sid);
      if (!alive()) return;
      chrome.runtime.sendMessage({
        type: "chunk", sid: latestSid, mime: String(m.mime || ""),
        start: m.start, end: m.end, align: m.align === "start" ? "start" : "end",
        tso: Number(m.tso) || 0, initLen: Number(m.initLen) || 0, b64: toB64(m.data),
      }).catch(() => {});
    }
  });

  // ---------------- 找出正在播的影片 ----------------
  // 網頁上常常有好幾支影片（旁邊的廣告、預覽小影片…），只處理「主要那一支」：
  //   1. 有聲音的優先（旁邊的廣告幾乎都是靜音自動播放）
  //   2. 正在播放的優先
  //   3. 畫面上看得到的面積最大的
  // 角落浮動的小視窗廣告（常見是直播視訊廣告）：固定在畫面上（position: fixed）的小影片、
  // 或是沒有結尾的直播影片 —— 只要網頁上還有別支正常的影片，就不處理它
  function isFloating(v) {
    let el = v, n = 0;
    while (el && el !== document.body && n++ < 12) {
      if (getComputedStyle(el).position === "fixed") return true;
      el = el.parentElement;
    }
    return false;
  }
  const areaOf = (v) => { const r = v.getBoundingClientRect(); return r.width * r.height; };
  function isSideVideo(v, vids) {
    const others = vids.filter((o) => o !== v && o.readyState > 0);
    if (!others.length) return false; // 網頁上只有這一支（例如 YouTube 的迷你播放器）→ 照常處理
    if (v.duration === Infinity && others.some((o) => isFinite(o.duration) && o.duration > 0)) return true;
    return isFloating(v) && others.some((o) => areaOf(o) > areaOf(v) * 1.5);
  }

  // 只處理「你自己按播放」的影片：按下播放的那一刻，Chrome 會標記「使用者剛剛有點擊 / 按鍵」
  // （navigator.userActivation.isActive）；廣告自己自動播放時沒有這個標記 → 不處理。
  // 被選中之後就一直算數（同一個播放器換下一集也照常）。
  const clicked = new WeakSet();
  // 「自動暫停不是我按播放的影片」（選單裡打開）：網頁自己開始播的影片直接暫停（廣告、角落小視窗…）。
  // 例外：滑鼠正停在那支影片上（網站的「滑鼠移過去預覽」）→ 照常播。
  let mouseX = -1, mouseY = -1;
  document.addEventListener("mousemove", (e) => { mouseX = e.clientX; mouseY = e.clientY; }, { capture: true, passive: true });
  const underMouse = (v) => {
    const r = v.getBoundingClientRect();
    return mouseX >= r.left && mouseX <= r.right && mouseY >= r.top && mouseY <= r.bottom;
  };
  // 在影片上點過（按播放鈕、點畫面）→ 這支就算你要看的，之後不管多久才真的開始播都算
  // （例如按了播放先跳廣告、關掉廣告才開始播；或切到別的分頁再回來，網站自己繼續播）。
  // 角落浮動的小影片除外：去點它的關閉鈕不算。
  // 有些網站按了播放才建立 <video>：記住最後一次點的位置，1 分鐘內在那個位置開始播的影片也算。
  let lastDown = null;
  const markIfClicked = (v, x, y) => {
    const r = v.getBoundingClientRect();
    const vids = [...document.querySelectorAll("video")];
    if (x >= r.left && x <= r.right && y >= r.top && y <= r.bottom && !isSideVideo(v, vids)) clicked.add(v);
  };
  document.addEventListener("pointerdown", (e) => {
    if (!e.isTrusted) return;
    lastDown = { x: e.clientX, y: e.clientY, t: Date.now() };
    for (const v of document.querySelectorAll("video")) markIfClicked(v, e.clientX, e.clientY);
  }, { capture: true, passive: true });
  document.addEventListener("play", (e) => {
    const v = e.target;
    if (!(v instanceof HTMLVideoElement)) return;
    // 剛剛有點擊 / 按鍵就開始播 → 算你的（但角落浮動的小影片趁你剛點完就開始播，不算）
    if (!navigator.userActivation || navigator.userActivation.isActive) {
      if (!isSideVideo(v, [...document.querySelectorAll("video")])) { clicked.add(v); return; }
    }
    if (lastDown && Date.now() - lastDown.t < 60000) markIfClicked(v, lastDown.x, lastDown.y);
    if (clicked.has(v)) return;
    if (settings.enabled && settings.stopAutoplay && !clicked.has(v) && !underMouse(v)) v.pause();
  }, true);
  let hintVideo = null; // 自動播放、還沒被你按過播放的主要影片：提示一下怎麼開始字幕

  let lastPick = null;
  function currentVideo() {
    const vids = [...document.querySelectorAll("video")];
    hintVideo = null;
    let hintArea = innerWidth * innerHeight * 0.15;
    let best = null, bestScore = -1;
    for (const v of vids) {
      if (v.readyState === 0) continue;
      const r = v.getBoundingClientRect();
      const w = Math.max(0, Math.min(r.right, innerWidth) - Math.max(r.left, 0));
      const h = Math.max(0, Math.min(r.bottom, innerHeight) - Math.max(r.top, 0));
      const area = w * h;
      if (area < 100 && !document.fullscreenElement) continue;
      const audible = !v.muted && v.volume > 0;
      // 嵌在網頁裡的小框框（iframe）常常是廣告：這種只處理「有聲音」的影片
      // （廣告幾乎都是靜音自動播放；你真的在看的嵌入影片會有聲音）
      if (IN_FRAME && !audible) continue;
      if (looksLikeAd(v)) continue; // 看起來是廣告的影片：不處理（片頭廣告常常是有聲音的）
      if (isSideVideo(v, vids)) continue; // 角落浮動的小視窗、直播廣告
      if (settings.onlyClicked && !clicked.has(v)) {
        if (!IN_FRAME && audible && !v.paused && area > hintArea) { hintVideo = v; hintArea = area; }
        continue;
      }
      // 被字幕君暫停等字幕的影片，算作「正在播」；上一次選中、還在播（或在等字幕）的影片加分，
      // 不要因為旁邊別支影片也在播就換過去。你自己按暫停、改播另一支 → 就換到那支
      const playing = !v.paused || holding === v;
      const score = (audible ? 4e8 : 0) + (playing ? 2e8 : 0) + (v === lastPick && playing ? 1.5e8 : 0) + Math.min(area, 1.9e8);
      if (score > bestScore) { best = v; bestScore = score; }
    }
    lastPick = best;
    if (best) hintVideo = null;
    if (!best) return null;
    // YouTube 播放器正在播廣告 → 不辨識、不翻譯
    if (best.closest(".ad-showing")) return null;
    let sid = urlToSid.get(best.currentSrc || best.src);
    if (!sid && latestSid) {
      // 對不到時才用「最近送來聲音的串流」，但如果那個串流明確屬於別支影片（例如廣告）就不要用
      const others = new Set(vids.filter((v) => v !== best).map((v) => urlToSid.get(v.currentSrc || v.src)));
      if (!others.has(latestSid)) sid = latestSid;
    }
    return sid ? { video: best, sid } : null;
  }

  // ---------------- 向伺服器拿字幕 ----------------
  let pollTimer = null, polling = false;
  function pollSoon() {
    clearTimeout(pollTimer);
    if (!polling) poll();
  }
  async function poll() {
    if (!alive()) { document.getElementById("jimaku-overlay")?.remove(); return; }
    polling = true;
    const cur = settings.enabled && currentVideo();
    lastCur = cur || null;
    if (cur) {
      hookVideo(cur.video);
      const t = cur.video.currentTime;
      try {
        const r = await chrome.runtime.sendMessage({
          type: "poll", sid: cur.sid, t, paused: cur.video.paused,
          // 真的在看：有聲音，而且正在播放（或被字幕君暫停等字幕）。靜音廣告、你自己按暫停放著都不算
          active: !cur.video.muted && cur.video.volume > 0 && (!cur.video.paused || holding === cur.video),
        });
        if (r && !r.offline) {
          let map = subsBySid.get(cur.sid);
          if (!map) subsBySid.set(cur.sid, (map = new Map()));
          for (const s of r.subs || []) map.set(s.start.toFixed(2), s);
          status = { ahead: r.ahead, error: r.error || "", offline: false, models: r.models || "loaded" };
          if (typeof r.rate === "number" && r.rate > 0) rate = r.rate;
          const ready = r.ready ?? r.ahead ?? 0;
          known = { sid: cur.sid, from: t, end: t + ready };
          if (known.end > lastEnd + 0.05 || known.end < lastEnd - 1) lastProgress = Date.now();
          if (status.models !== "loaded") lastProgress = Date.now(); // 模型載入中不算卡住
          lastEnd = known.end;
        } else {
          status = { ahead: 0, error: "", offline: true, models: "loaded" };
        }
      } catch (e) {
        status.offline = true;
      }
      enforce(cur.video, cur.sid);
    }
    polling = false;
    pollTimer = setTimeout(poll, cur ? 700 : 1500);
  }
  poll();

  // ---------------- 顯示字幕 ----------------
  const box = document.createElement("div");
  box.id = "jimaku-overlay";
  Object.assign(box.style, {
    position: "fixed", zIndex: "2147483647", pointerEvents: "none", textAlign: "center",
    display: "none", fontFamily: "'PingFang TC','Heiti TC',sans-serif", lineHeight: "1.35",
  });
  const srcEl = document.createElement("div");
  const zhEl = document.createElement("div");
  const noteEl = document.createElement("div");
  for (const el of [srcEl, zhEl]) {
    Object.assign(el.style, {
      display: "table", margin: "4px auto", padding: "2px 12px", borderRadius: "6px",
      background: "rgba(0,0,0,0.62)", color: "#fff", whiteSpace: "pre-wrap",
      textShadow: "0 0 4px #000, 0 0 2px #000",
    });
  }
  Object.assign(noteEl.style, { display: "table", margin: "4px auto", padding: "1px 8px", borderRadius: "4px",
    background: "rgba(0,0,0,0.45)", color: "#ffd54f", fontSize: "12px" });
  box.append(srcEl, zhEl, noteEl);

  let lastKey = "";
  function render(force) {
    let cur = settings.enabled && currentVideo();
    if (!cur && settings.enabled && hintVideo) cur = { video: hintVideo, sid: null, hint: true };
    if (!cur) { box.style.display = "none"; return; }
    const { video, sid } = cur;
    const parent = document.fullscreenElement && document.fullscreenElement.tagName !== "VIDEO"
      ? document.fullscreenElement : document.documentElement;
    if (box.parentNode !== parent) parent.appendChild(box);

    const t = video.currentTime;
    let sub = null;
    const map = subsBySid.get(sid);
    if (map) {
      for (const s of map.values()) {
        if (s.start - 0.15 <= t && t < s.end + 0.4 && (!sub || s.start > sub.start)) sub = s;
      }
    }

    let note = "";
    if (cur.hint) note = "字幕君：這支影片是自動播放的，沒有產生字幕。要字幕的話請按一下暫停再播放";
    else if (status.offline) note = "字幕君：連不到伺服器";
    else if (status.error) note = "字幕君：" + status.error;
    else if (status.models !== "loaded") note = "字幕君：伺服器閒置太久已釋放模型，正在重新載入（通常十幾秒）…";
    else if (holding === video) note = `字幕君：字幕準備中 ${Math.floor(readyAt(video, sid))} / ${Math.ceil(target)} 秒` +
      (rate ? `（處理速度 ${rate.toFixed(1)} 倍）` : "") + "，好了會自動繼續播放…";
    else if (!video.paused && status.ahead < 1 && !sub) note = "字幕君：處理中…";

    const mode = settings.mode;
    const src = sub && (mode === "both" || mode === "src") ? sub.src : "";
    const zh = sub && (mode === "both" || mode === "zh") ? (sub.zh || (mode === "zh" ? "…" : "")) : "";
    const r = video.getBoundingClientRect();
    const key = [src, zh, note, r.left, r.bottom, r.width, mode, settings.fontSize].join("|");
    if (key === lastKey && !force) return;
    lastKey = key;

    const scale = Math.max(0.6, Math.min(1.8, r.height / 720));
    const big = Math.round(settings.fontSize * scale);
    const small = Math.round(big * (mode === "both" ? 0.68 : 1));
    srcEl.textContent = src;
    zhEl.textContent = zh;
    noteEl.textContent = note;
    srcEl.style.display = src ? "table" : "none";
    zhEl.style.display = zh ? "table" : "none";
    noteEl.style.display = note ? "table" : "none";
    srcEl.style.fontSize = small + "px";
    srcEl.style.color = mode === "both" ? "#e0e0e0" : "#fff";
    zhEl.style.fontSize = big + "px";
    zhEl.style.fontWeight = "600";

    box.style.left = r.left + r.width * 0.05 + "px";
    box.style.width = r.width * 0.9 + "px";
    box.style.bottom = Math.max(0, window.innerHeight - r.bottom) + r.height * 0.1 + "px";
    box.style.display = src || zh || note ? "block" : "none";
  }
  setInterval(render, 100);
})();
