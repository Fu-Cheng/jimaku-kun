// 字幕君：在網頁本身的環境（MAIN world）執行，掛鉤 Media Source Extensions。
// 影片播放器每次把聲音資料塞進 SourceBuffer，我們就複製一份，並記下它在影片中佔的時間範圍。
(() => {
  if (window.__jimakuHooked) return;
  window.__jimakuHooked = true;

  const TAG = "__jimaku__";
  const MS = window.MediaSource || window.ManagedMediaSource;
  if (!MS || !window.SourceBuffer) return;

  let enabled = true;

  let nextId = 1;
  const pageKey = Math.random().toString(36).slice(2, 8);
  const msIds = new WeakMap();
  const sbInfo = new WeakMap();
  const AUDIO_CODEC = /mp4a|opus|vorbis|ac-3|ec-3|flac|aac/i;

  const post = (msg, transfer) => window.postMessage({ [TAG]: true, ...msg }, "*", transfer || []);

  window.addEventListener("message", (ev) => {
    if (ev.source === window && ev.data && ev.data[TAG] && ev.data.type === "enable") {
      enabled = !!ev.data.value;
    }
  });

  const sidOf = (ms) => {
    let id = msIds.get(ms);
    if (!id) {
      id = `${pageKey}-${nextId++}`;
      msIds.set(ms, id);
    }
    return id;
  };

  // blob: URL → 串流 id，讓 content script 知道哪個 <video> 對應哪個串流
  const origCreateURL = URL.createObjectURL;
  URL.createObjectURL = function (obj) {
    const url = origCreateURL.apply(this, arguments);
    try {
      if (obj instanceof MS) post({ type: "url", sid: sidOf(obj), url });
    } catch (e) {}
    return url;
  };

  const origAdd = MS.prototype.addSourceBuffer;
  MS.prototype.addSourceBuffer = function (mime) {
    const sb = origAdd.apply(this, arguments);
    try {
      const m = String(mime);
      const audio = m.startsWith("audio/") || AUDIO_CODEC.test(m.split("codecs")[1] || "");
      sbInfo.set(sb, { sid: sidOf(this), mime: m, audio });
      if (audio) post({ type: "stream", sid: sidOf(this), mime: m });
    } catch (e) {}
    return sb;
  };

  const ranges = (sb) => {
    try {
      const b = sb.buffered, r = [];
      for (let i = 0; i < b.length; i++) r.push([b.start(i), b.end(i)]);
      return r;
    } catch (e) {
      return null;
    }
  };

  // after − before：這次 append 新增的時間範圍
  const added = (before, after) => {
    const out = [];
    for (const [s, e] of after) {
      let segs = [[s, e]];
      for (const [bs, be] of before) {
        const next = [];
        for (const [x, y] of segs) {
          if (be <= x || bs >= y) { next.push([x, y]); continue; }
          if (bs > x) next.push([x, bs]);
          if (be < y) next.push([be, y]);
        }
        segs = next;
      }
      for (const g of segs) if (g[1] - g[0] > 0.01) out.push(g);
    }
    return out;
  };

  // 從 append 的資料裡切出 init segment（WebM 的 EBML header / MP4 的 ftyp+moov）。
  // 每次送出時都附上，這樣伺服器重開或擴充功能重新載入後，影片播到一半也能繼續解碼。
  const initPart = (u) => {
    if (u.length >= 4 && u[0] === 0x1a && u[1] === 0x45 && u[2] === 0xdf && u[3] === 0xa3) {
      for (let i = 4; i + 4 <= u.length; i++) {
        if (u[i] === 0x1f && u[i + 1] === 0x43 && u[i + 2] === 0xb6 && u[i + 3] === 0x75) return u.slice(0, i);
      }
      return u.slice();
    }
    const box = (p) => String.fromCharCode(u[p + 4], u[p + 5], u[p + 6], u[p + 7]);
    if (u.length >= 8 && (box(0) === "ftyp" || box(0) === "moov")) {
      let p = 0;
      while (p + 8 <= u.length) {
        const name = box(p);
        if (["moof", "mdat", "sidx", "emsg", "styp"].includes(name)) return u.slice(0, p);
        const size = ((u[p] << 24) >>> 0) + (u[p + 1] << 16) + (u[p + 2] << 8) + u[p + 3];
        if (size < 8) break;
        p += size;
      }
      return u.slice();
    }
    return null;
  };

  const origAppend = SourceBuffer.prototype.appendBuffer;
  SourceBuffer.prototype.appendBuffer = function (data) {
    const info = sbInfo.get(this);
    if (!info || !info.audio || !enabled) return origAppend.apply(this, arguments);

    let bytes, before, initLen = 0;
    try {
      bytes = data instanceof ArrayBuffer
        ? new Uint8Array(data.slice(0))
        : new Uint8Array(data.buffer, data.byteOffset, data.byteLength).slice();
      before = ranges(this) || [];
      const ini = initPart(bytes);
      if (ini) {
        info.init = ini;
        initLen = ini.length;
      } else if (info.init) {
        initLen = info.init.length;
        const both = new Uint8Array(info.init.length + bytes.length);
        both.set(info.init, 0);
        both.set(bytes, info.init.length);
        bytes = both;
      }
    } catch (e) {
      return origAppend.apply(this, arguments);
    }

    const sb = this;
    const finish = (ok) => {
      sb.removeEventListener("updateend", onEnd);
      sb.removeEventListener("error", onErr);
      if (!ok) return;
      const add = added(before, ranges(sb) || []);
      let start = null, end = null, align = "end";
      if (add.length) {
        start = Math.min(...add.map((a) => a[0]));
        end = Math.max(...add.map((a) => a[1]));
        // 新資料是補在既有 buffer 的「前面」→ 以開頭對齊；一般往後接 → 以結尾對齊
        if (before.some(([bs]) => Math.abs(bs - end) < 0.05)) align = "start";
      }
      let tso = 0;
      try { tso = sb.timestampOffset || 0; } catch (e) {}
      post({ type: "chunk", sid: info.sid, mime: info.mime, start, end, align, tso, initLen, data: bytes.buffer },
           [bytes.buffer]);
    };
    const onEnd = () => finish(true);
    const onErr = () => finish(false);
    sb.addEventListener("updateend", onEnd);
    sb.addEventListener("error", onErr);
    try {
      return origAppend.apply(this, arguments);
    } catch (e) {
      finish(false);
      throw e;
    }
  };
})();
