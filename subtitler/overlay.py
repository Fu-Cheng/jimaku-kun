"""透明置頂的字幕視窗 + 選單列圖示。"""
from __future__ import annotations

import html
import time

from PyQt6.QtCore import QObject, QPoint, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QAction, QActionGroup, QColor, QFont, QIcon, QPainter, QPixmap
from PyQt6.QtWidgets import QApplication, QLabel, QMenu, QSystemTrayIcon, QVBoxLayout, QWidget

MODES = {"both": "原文＋中文", "zh": "只顯示中文", "src": "只顯示原文"}


class Bridge(QObject):
    """背景執行緒 → UI 執行緒。"""
    partial = pyqtSignal(int, str)
    final = pyqtSignal(int, str, str)
    translation = pyqtSignal(int, str)
    status = pyqtSignal(str)


def _mac_overlay(widget: QWidget, click_through: bool) -> None:
    """讓視窗在所有桌面（含全螢幕影片）上方顯示、不搶焦點、可點擊穿透。"""
    try:
        import objc
        from AppKit import (
            NSStatusWindowLevel,
            NSWindowCollectionBehaviorCanJoinAllSpaces,
            NSWindowCollectionBehaviorFullScreenAuxiliary,
            NSWindowCollectionBehaviorStationary,
        )
        view = objc.objc_object(c_void_p=int(widget.winId()))
        win = view.window()
        win.setLevel_(NSStatusWindowLevel)
        win.setCollectionBehavior_(
            NSWindowCollectionBehaviorCanJoinAllSpaces
            | NSWindowCollectionBehaviorFullScreenAuxiliary
            | NSWindowCollectionBehaviorStationary)
        win.setHidesOnDeactivate_(False)
        win.setHasShadow_(False)
        win.setIgnoresMouseEvents_(click_through)
    except Exception as e:  # 非 macOS 或 pyobjc 有問題時，退回 Qt 原生行為
        print("overlay: pyobjc 設定失敗：", e)


def _set_accessory_app() -> None:
    """不顯示 Dock 圖示，這樣才能浮在其他程式的全螢幕畫面上。"""
    try:
        from AppKit import NSApplication, NSApplicationActivationPolicyAccessory
        NSApplication.sharedApplication().setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    except Exception:
        pass


class SubtitleOverlay(QWidget):
    def __init__(self, mode: str = "both", font_size: int = 30, clear_after: float = 8.0) -> None:
        super().__init__(None, Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint
                         | Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.mode = mode
        self.font_size = font_size
        self.clear_after = clear_after
        self.locked = True
        self._drag: QPoint | None = None

        # 目前畫面上的內容
        self.cur_id = -1
        self.src = ""
        self.zh = ""
        self.partial = ""
        self.last_update = 0.0

        self.label = QLabel(self)
        self.label.setWordWrap(True)
        self.label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.label.setTextFormat(Qt.TextFormat.RichText)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 12, 24, 12)
        lay.addWidget(self.label)

        screen = QApplication.primaryScreen().availableGeometry()
        w = int(screen.width() * 0.8)
        self.resize(w, 160)
        self.move(screen.x() + (screen.width() - w) // 2, screen.y() + screen.height() - 200)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(500)
        self._render()

    # ---------- 事件 ----------
    def on_partial(self, seg_id: int, text: str) -> None:
        if seg_id < self.cur_id:
            return
        self.partial = text
        self._touch()

    def on_final(self, seg_id: int, text: str, lang: str) -> None:
        self.cur_id = seg_id
        self.src, self.zh, self.partial = text, "", ""
        self._touch()

    def on_translation(self, seg_id: int, text: str) -> None:
        if seg_id == self.cur_id:
            self.zh = text
            self._touch()

    def clear(self) -> None:
        self.src = self.zh = self.partial = ""
        self._render()

    # ---------- 顯示 ----------
    def _touch(self) -> None:
        self.last_update = time.monotonic()
        self._render()

    def _tick(self) -> None:
        if (self.src or self.partial) and time.monotonic() - self.last_update > self.clear_after:
            self.clear()

    def _render(self) -> None:
        big, small = self.font_size, max(12, int(self.font_size * 0.62))
        shadow = "color:white;"
        rows: list[str] = []
        esc = html.escape
        if self.mode in ("both", "src"):
            # 講話中：顯示即時預覽；否則顯示上一句的原文
            src = self.partial or self.src
            if src:
                size = small if self.mode == "both" else big
                color = "#bbbbbb" if self.partial else "#e8e8e8"
                rows.append(f'<div style="font-size:{size}px;color:{color};">{esc(src)}</div>')
        if self.mode in ("both", "zh"):
            if self.zh:
                rows.append(f'<div style="font-size:{big}px;{shadow}font-weight:600;">{esc(self.zh)}</div>')
            elif self.src and self.mode == "zh":
                rows.append(f'<div style="font-size:{small}px;color:#999;">…</div>')
        self.label.setText("".join(rows))
        self.label.setVisible(bool(rows) or not self.locked)
        self.update()

    def paintEvent(self, _e) -> None:
        if not self.label.text() and self.locked:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 150 if self.locked else 190))
        p.drawRoundedRect(self.rect(), 14, 14)
        if not self.locked:
            p.setPen(QColor(255, 200, 0))
            p.drawRoundedRect(self.rect().adjusted(1, 1, -1, -1), 14, 14)
            p.drawText(self.rect().adjusted(10, 6, -10, -6),
                       Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft,
                       "拖曳移動 · 右下角拖曳調整大小 · 完成後在選單列鎖定")

    # ---------- 解鎖時可拖曳/縮放 ----------
    def set_locked(self, locked: bool) -> None:
        self.locked = locked
        _mac_overlay(self, click_through=locked)
        self._render()

    def mousePressEvent(self, e) -> None:
        if not self.locked:
            self._drag = e.globalPosition().toPoint()
            self._resizing = (self.width() - e.position().x() < 30
                              and self.height() - e.position().y() < 30)
            self._start_geo = self.geometry()

    def mouseMoveEvent(self, e) -> None:
        if self._drag is None:
            return
        d = e.globalPosition().toPoint() - self._drag
        g = self._start_geo
        if self._resizing:
            self.resize(max(300, g.width() + d.x()), max(80, g.height() + d.y()))
        else:
            self.move(g.topLeft() + d)

    def mouseReleaseEvent(self, _e) -> None:
        self._drag = None


def _tray_icon() -> QIcon:
    pm = QPixmap(44, 44)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    f = QFont()
    f.setPixelSize(36)
    f.setBold(True)
    p.setFont(f)
    p.setPen(QColor("black"))
    p.drawText(pm.rect(), Qt.AlignmentFlag.AlignCenter, "字")
    p.end()
    icon = QIcon(pm)
    icon.setIsMask(True)  # 讓 macOS 自動適應深色/淺色選單列
    return icon


class App:
    """組裝 overlay、選單列、pipeline。"""

    def __init__(self, pipeline_factory, translator_factory, initial_translator: str,
                 mode: str, font_size: int) -> None:
        self.qapp = QApplication.instance() or QApplication([])
        self.qapp.setQuitOnLastWindowClosed(False)
        _set_accessory_app()

        self.bridge = Bridge()
        self.overlay = SubtitleOverlay(mode=mode, font_size=font_size)
        self.bridge.partial.connect(self.overlay.on_partial)
        self.bridge.final.connect(self.overlay.on_final)
        self.bridge.translation.connect(self.overlay.on_translation)
        self.bridge.status.connect(self._on_status)

        self.translator_factory = translator_factory
        self.pipeline = pipeline_factory(self.bridge)
        self._build_tray(initial_translator)

    def _on_status(self, msg: str) -> None:
        print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)
        self.status_action.setText(msg[:60])

    def _build_tray(self, translator_kind: str) -> None:
        self.tray = QSystemTrayIcon(_tray_icon())
        self.tray.setToolTip("字幕君")
        menu = QMenu()
        self.status_action = menu.addAction("啟動中…")
        self.status_action.setEnabled(False)
        menu.addSeparator()

        # 顯示模式
        mode_menu = menu.addMenu("顯示模式")
        g = QActionGroup(mode_menu)
        for key, label in MODES.items():
            a = QAction(label, mode_menu, checkable=True, checked=(key == self.overlay.mode))
            a.triggered.connect(lambda _=False, k=key: self._set_mode(k))
            g.addAction(a)
            mode_menu.addAction(a)

        # 翻譯引擎
        tr_menu = menu.addMenu("翻譯引擎")
        g2 = QActionGroup(tr_menu)
        for key, label in (("claude", "Claude API"), ("local", "本地模型 (Qwen)"), ("off", "不翻譯")):
            a = QAction(label, tr_menu, checkable=True, checked=(key == translator_kind))
            a.triggered.connect(lambda _=False, k=key: self._set_translator(k))
            g2.addAction(a)
            tr_menu.addAction(a)

        menu.addSeparator()
        self.lock_action = QAction("鎖定字幕位置（點擊穿透）", menu, checkable=True, checked=True)
        self.lock_action.triggered.connect(self.overlay.set_locked)
        menu.addAction(self.lock_action)
        menu.addAction("字體放大", lambda: self._font(+4))
        menu.addAction("字體縮小", lambda: self._font(-4))
        menu.addAction("清除字幕", self.overlay.clear)
        menu.addSeparator()
        menu.addAction("結束", self.quit)
        self.tray.setContextMenu(menu)
        self.tray.show()
        self._menu = menu

    def _set_mode(self, mode: str) -> None:
        self.overlay.mode = mode
        self.pipeline.translate_enabled = (mode != "src") and self._translator_kind != "off"
        self.overlay._render()

    _translator_kind = ""

    def _set_translator(self, kind: str) -> None:
        self._translator_kind = kind
        if kind == "off":
            self.pipeline.translate_enabled = False
            self._on_status("翻譯已關閉")
            return
        try:
            self.pipeline.set_translator(self.translator_factory(kind))
            self.pipeline.translate_enabled = self.overlay.mode != "src"
            self._on_status(f"翻譯引擎：{kind}")
            if kind == "local":
                # 背景預先載入模型，避免第一句卡住
                import threading
                tr = self.pipeline.translator
                threading.Thread(target=lambda: (self.bridge.status.emit("載入本地翻譯模型中…"),
                                                 tr.load(),
                                                 self.bridge.status.emit("本地翻譯模型就緒")),
                                 daemon=True).start()
        except Exception as e:
            self._on_status(f"無法切換到 {kind}：{e}")

    def _font(self, delta: int) -> None:
        self.overlay.font_size = max(14, min(80, self.overlay.font_size + delta))
        self.overlay._render()

    def quit(self) -> None:
        self.pipeline.stop()
        self.qapp.quit()

    def run(self, translator_kind: str) -> int:
        self._translator_kind = translator_kind
        self.overlay.show()
        self.overlay.set_locked(True)
        self.pipeline.start()
        import signal
        signal.signal(signal.SIGINT, lambda *_: self.quit())
        # 讓 Python 有機會處理 Ctrl+C
        self._sig_timer = QTimer()
        self._sig_timer.timeout.connect(lambda: None)
        self._sig_timer.start(300)
        return self.qapp.exec()
