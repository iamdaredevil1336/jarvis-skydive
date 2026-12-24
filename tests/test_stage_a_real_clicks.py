"""
Stage a Real Windows Desktop Verification: 10 Real Mouse & 125% DPI Click Tests.

Launches an independent GUI child process (so PID != test PID and OS treats it
just like Chrome/Notepad/Explorer) rendered at Windows native DPI scaling
(125% on 1920x1200). Exercises real Win32 SendInput mouse moves, clicks,
normalized & resized screenshot coordinates, UIA lookup, mini-target precision,
double-click, right-click context menu, drag selection, wheel scroll, background
window focus-recovery click, self-window guard, safety confirmations, and
annotated screenshot logs under `<repo>/logs/actions/`.

Run directly (NOT under offscreen mode):
    python3.14 tests/test_stage_a_real_clicks.py
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time

os.environ.pop("QT_QPA_PLATFORM", None)
os.environ.pop("JARVIS_DISABLE_ACTION_SCREENSHOTS", None)

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image
from actions import computer_control, skydive_control
from core import action_logger, confirm, platform_support, screenact, screenview
from core.skydive import SkydiveController, get_cursor_pos, logical_to_normalized

_CHILD_SCRIPT = r'''
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from PyQt6.QtCore import QPoint, Qt, pyqtSignal
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QApplication, QLabel, QLineEdit, QListWidget, QMainWindow,
    QMenu, QPushButton, QScrollArea, QVBoxLayout, QHBoxLayout, QWidget,
)

STATE = {
    "btn_normal": 0,
    "btn_norm": 0,
    "btn_scaled": 0,
    "btn_uia": 0,
    "btn_mini": 0,
    "btn_bg": 0,
    "btn_send": 0,
    "btn_delete": 0,
    "btn_pay": 0,
    "dbl_clicks": [],
    "ctx_opens": 0,
    "menu_picks": [],
    "line_selected": "",
    "scroll_value": 0,
}
_SNAP_LOCK = threading.Lock()
_LATEST_SNAP = {}
_ACTION_FLAGS = {}

class Win(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("JARVIS Stage-A Real Click Target")
        self.setGeometry(260, 140, 880, 620)
        central = QWidget()
        self.setCentralWidget(central)
        lay = QVBoxLayout(central)
        lay.setSpacing(10)
        lay.setContentsMargins(16, 16, 16, 16)

        row1 = QHBoxLayout()
        self.btn_normal = QPushButton("Run Action")
        self.btn_normal.setFixedSize(140, 42)
        self.btn_normal.clicked.connect(lambda: STATE.__setitem__("btn_normal", STATE["btn_normal"] + 1))
        row1.addWidget(self.btn_normal)

        self.btn_norm = QPushButton("Norm Target")
        self.btn_norm.setFixedSize(140, 42)
        self.btn_norm.clicked.connect(lambda: STATE.__setitem__("btn_norm", STATE["btn_norm"] + 1))
        row1.addWidget(self.btn_norm)

        self.btn_scaled = QPushButton("Scaled 720p")
        self.btn_scaled.setFixedSize(140, 42)
        self.btn_scaled.clicked.connect(lambda: STATE.__setitem__("btn_scaled", STATE["btn_scaled"] + 1))
        row1.addWidget(self.btn_scaled)

        self.btn_uia = QPushButton("UIA Button")
        self.btn_uia.setFixedSize(140, 42)
        self.btn_uia.clicked.connect(lambda: STATE.__setitem__("btn_uia", STATE["btn_uia"] + 1))
        row1.addWidget(self.btn_uia)

        self.btn_mini = QPushButton("X")
        self.btn_mini.setFixedSize(26, 24)
        self.btn_mini.clicked.connect(lambda: STATE.__setitem__("btn_mini", STATE["btn_mini"] + 1))
        row1.addWidget(self.btn_mini)
        lay.addLayout(row1)

        row2 = QHBoxLayout()
        self.btn_bg = QPushButton("Refocus Action")
        self.btn_bg.setFixedSize(140, 38)
        self.btn_bg.clicked.connect(lambda: STATE.__setitem__("btn_bg", STATE["btn_bg"] + 1))
        row2.addWidget(self.btn_bg)

        self.btn_send = QPushButton("Send Message")
        self.btn_send.setFixedSize(130, 38)
        self.btn_send.clicked.connect(lambda: STATE.__setitem__("btn_send", STATE["btn_send"] + 1))
        row2.addWidget(self.btn_send)

        self.btn_delete = QPushButton("Delete File")
        self.btn_delete.setFixedSize(130, 38)
        self.btn_delete.clicked.connect(lambda: STATE.__setitem__("btn_delete", STATE["btn_delete"] + 1))
        row2.addWidget(self.btn_delete)

        self.btn_pay = QPushButton("Pay $50")
        self.btn_pay.setFixedSize(130, 38)
        self.btn_pay.clicked.connect(lambda: STATE.__setitem__("btn_pay", STATE["btn_pay"] + 1))
        row2.addWidget(self.btn_pay)
        lay.addLayout(row2)

        self.line = QLineEdit("Select this exact sample text by dragging cursor")
        self.line.setFont(QFont("Segoe UI", 12))
        self.line.setFixedHeight(36)
        self.line.selectionChanged.connect(lambda: STATE.__setitem__("line_selected", self.line.selectedText()))
        lay.addWidget(self.line)

        mid = QHBoxLayout()
        self.lst = QListWidget()
        self.lst.addItems(["LoFi Chill Mix #1", "Python Async Tutorial", "System Status Item"])
        self.lst.setFixedWidth(360)
        self.lst.itemDoubleClicked.connect(lambda it: STATE["dbl_clicks"].append(it.text()))
        mid.addWidget(self.lst)

        self.ctx_box = QLabel("RIGHT-CLICK AREA")
        self.ctx_box.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.ctx_box.setStyleSheet("background: #142234; color: #9ee7ff; border: 1px solid #00d4ff;")
        self.ctx_box.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        def _open_ctx(pos):
            STATE["ctx_opens"] += 1
            menu = QMenu(self.ctx_box)
            a1 = menu.addAction("Inspect Item")
            a2 = menu.addAction("Copy Coordinates")
            chosen = menu.exec(self.ctx_box.mapToGlobal(pos))
            if chosen is not None:
                STATE["menu_picks"].append(chosen.text())
        self.ctx_box.customContextMenuRequested.connect(_open_ctx)
        mid.addWidget(self.ctx_box, 1)

        self.scroll = QScrollArea()
        sc_inner = QWidget()
        sc_lay = QVBoxLayout(sc_inner)
        for i in range(40):
            sc_lay.addWidget(QLabel(f"Scrollable Row #{i + 1}"))
        self.scroll.setWidget(sc_inner)
        self.scroll.verticalScrollBar().valueChanged.connect(lambda v: STATE.__setitem__("scroll_value", int(v)))
        mid.addWidget(self.scroll, 1)
        lay.addLayout(mid, 1)

    def widget_center(self, w: QWidget) -> tuple[int, int]:
        # Convert Qt DIP global coordinates to Windows native physical pixels (GetCursorPos space)
        gp = w.mapToGlobal(QPoint(w.width() // 2, w.height() // 2))
        dpr = float(self.devicePixelRatioF() or 1.0)
        return int(round(gp.x() * dpr)), int(round(gp.y() * dpr))

    def snapshot(self) -> dict:
        out = dict(STATE)
        out["pid"] = int(QApplication.applicationPid())
        out["dpr"] = float(self.devicePixelRatioF() or 1.0)
        out["window_rect_dip"] = [self.x(), self.y(), self.width(), self.height()]
        # Include line drag start/end + list item 0 + scroll center
        lr = self.line
        gp_line = lr.mapToGlobal(QPoint(0, lr.height() // 2))
        dpr = out["dpr"]
        item0_rect = self.lst.visualItemRect(self.lst.item(0))
        gp_item0 = self.lst.viewport().mapToGlobal(item0_rect.center())
        out["targets"] = {
            "btn_normal": self.widget_center(self.btn_normal),
            "btn_norm": self.widget_center(self.btn_norm),
            "btn_scaled": self.widget_center(self.btn_scaled),
            "btn_uia": self.widget_center(self.btn_uia),
            "btn_mini": self.widget_center(self.btn_mini),
            "btn_bg": self.widget_center(self.btn_bg),
            "btn_send": self.widget_center(self.btn_send),
            "btn_delete": self.widget_center(self.btn_delete),
            "btn_pay": self.widget_center(self.btn_pay),
            "list_item0": (int(round(gp_item0.x() * dpr)), int(round(gp_item0.y() * dpr))),
            "ctx_box": self.widget_center(self.ctx_box),
            "scroll_area": self.widget_center(self.scroll.viewport()),
            "drag_start": (int(round((gp_line.x() + 14) * dpr)), int(round(gp_line.y() * dpr))),
            "drag_end": (int(round((gp_line.x() + 260) * dpr)), int(round(gp_line.y() * dpr))),
        }
        return out

class DummyOther(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Other Unfocused App")
        self.setGeometry(40, 620, 180, 120)
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("Dummy Background"))

def main():
    port = int(sys.argv[1])
    app = QApplication(sys.argv)
    win = Win()
    other = DummyOther()
    win.show()
    other.show()
    win.raise_()
    win.activateWindow()

    class Bridge(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            if self.path == "/state":
                with _SNAP_LOCK:
                    data = dict(_LATEST_SNAP)
                body = json.dumps(data).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/focus_other":
                _ACTION_FLAGS["focus_other"] = True
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")
            elif self.path == "/quit":
                _ACTION_FLAGS["quit"] = True
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"bye")

    def _tick():
        if _ACTION_FLAGS.pop("focus_other", False):
            other.raise_()
            other.activateWindow()
        if _ACTION_FLAGS.pop("quit", False):
            app.quit()
            return
        snap = win.snapshot()
        with _SNAP_LOCK:
            _LATEST_SNAP.clear()
            _LATEST_SNAP.update(snap)

    from PyQt6.QtCore import QTimer
    t = QTimer(win)
    t.setInterval(30)
    t.timeout.connect(_tick)
    t.start()
    _tick()

    srv = ThreadingHTTPServer(("127.0.0.1", port), Bridge)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    app.exec()

if __name__ == "__main__":
    main()
'''


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _http_get(port: int, path: str) -> bytes:
    import urllib.request
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=3.0) as r:
        return r.read()


def _get_state(port: int) -> dict:
    return json.loads(_http_get(port, "/state").decode("utf-8"))


def run_10_real_click_tests() -> int:
    if sys.platform != "win32":
        print("Real Windows click tests require Windows OS.")
        return 1

    dpi_mode = platform_support.ensure_dpi_awareness()
    dpi_scale = platform_support.monitor_dpi_scale(0, 0)
    print(f"DPI Mode: {dpi_mode} | Scale: {dpi_scale:.2f} ({int(round(dpi_scale * 100))}%)")

    # Configure isolated session log folder inside logs/actions/stage_a_verify/
    log_dir = ROOT / "logs" / "actions" / f"stage_a_real_{int(time.time())}"
    action_logger.set_log_dir(log_dir)

    skydive_control.bind_runtime(SkydiveController(initial_mode="act", persist_fn=None))
    # Stage a verifies raw hardware pointer arrival after clicks; dual-cursor restore is disabled for this test harness.
    old_preserve = getattr(screenact, "PRESERVE_PERSONAL_CURSOR", True)
    screenact.PRESERVE_PERSONAL_CURSOR = False

    port = _free_port()
    tmp_py = Path(tempfile.gettempdir()) / f"jarvis_stage_a_target_{port}.py"
    tmp_py.write_text(_CHILD_SCRIPT, encoding="utf-8")

    saved_cursor = get_cursor_pos()
    proc = subprocess.Popen([sys.executable, str(tmp_py), str(port)])
    results: list[tuple[str, bool, str]] = []

    try:
        # Wait for target GUI bridge
        deadline = time.monotonic() + 10.0
        snap = None
        while time.monotonic() < deadline:
            try:
                snap = _get_state(port)
                if snap and "targets" in snap:
                    break
            except Exception:
                time.sleep(0.2)
        if not snap or "targets" not in snap:
            raise RuntimeError("Target test window did not start cleanly.")

        print(f"Target PID={snap['pid']} | Own PID={os.getpid()} | Qt DPR={snap['dpr']}")
        time.sleep(0.35)
        snap = _get_state(port)
        tgts = snap["targets"]

        def _record(name: str, passed: bool, detail: str):
            results.append((name, passed, detail))
            tag = "PASS" if passed else "FAIL"
            print(f"  [{tag}] {name}: {detail}")

        # TEST 1: Direct logical click on Run Action
        tx, ty = tgts["btn_normal"]
        r1 = computer_control.computer_control({"action": "click", "x": tx, "y": ty, "label": "Run Action"})
        time.sleep(0.15)
        s1 = _get_state(port)
        c1 = get_cursor_pos()
        err1 = (((c1[0] - tx) ** 2 + (c1[1] - ty) ** 2) ** 0.5) if c1 else 999
        _record(
            "TEST 1 (Direct Logical Click at 125% DPI)",
            s1["btn_normal"] == 1 and err1 <= 3.0 and "Clicked" in r1,
            f"clicks={s1['btn_normal']}, cursor={c1}, target=({tx},{ty}), err={err1:.1f}px",
        )

        # TEST 2: Normalized [0..1000] coordinate click
        tx2, ty2 = tgts["btn_norm"]
        nx2, ny2, _, _ = logical_to_normalized(tx2, ty2)
        r2 = computer_control.computer_control({"action": "click", "x": nx2, "y": ny2, "coord_space": "normalized", "label": "Norm Target"})
        time.sleep(0.15)
        s2 = _get_state(port)
        _record(
            "TEST 2 (Normalized 0..1000 Click)",
            s2["btn_norm"] == 1 and "Clicked" in r2,
            f"norm=({nx2},{ny2}) -> target=({tx2},{ty2}), clicks={s2['btn_norm']}",
        )

        # TEST 3: Resized 720p screenshot ('image') coordinate click
        cap_img, cap_mon, _ = screenview.capture()
        resized = cap_img.copy()
        resized.thumbnail((1280, 720), Image.Resampling.BILINEAR)
        fw, fh = resized.width, resized.height
        tx3, ty3 = tgts["btn_scaled"]
        ix3 = int(round((tx3 - cap_mon["left"]) * (fw / cap_mon["width"])))
        iy3 = int(round((ty3 - cap_mon["top"]) * (fh / cap_mon["height"])))
        r3 = computer_control.computer_control({
            "action": "click",
            "x": ix3,
            "y": iy3,
            "coord_space": "image",
            "frame_width": fw,
            "frame_height": fh,
            "label": "Scaled 720p",
        })
        time.sleep(0.15)
        s3 = _get_state(port)
        _record(
            "TEST 3 (Resized 720p Screenshot Coord Click)",
            s3["btn_scaled"] == 1 and "Clicked" in r3,
            f"frame={fw}x{fh} pt=({ix3},{iy3}) -> target=({tx3},{ty3}), clicks={s3['btn_scaled']}",
        )

        # TEST 4: Windows UIA target_text lookup click (zero coordinates supplied)
        r4 = computer_control.computer_control({"action": "click", "target_text": "UIA Button"})
        time.sleep(0.15)
        s4 = _get_state(port)
        _record(
            "TEST 4 (Windows UIA Text-Target Click)",
            s4["btn_uia"] == 1 and "Clicked" in r4,
            f"clicks={s4['btn_uia']}, res={r4}",
        )

        # TEST 5: Small 26x24 mini-button precision at 125% DPI
        tx5, ty5 = tgts["btn_mini"]
        r5 = computer_control.computer_control({"action": "click", "x": tx5, "y": ty5, "label": "Mini X"})
        time.sleep(0.15)
        s5 = _get_state(port)
        c5 = get_cursor_pos()
        err5 = (((c5[0] - tx5) ** 2 + (c5[1] - ty5) ** 2) ** 0.5) if c5 else 999
        _record(
            "TEST 5 (Small 26x24 Target Precision)",
            s5["btn_mini"] == 1 and err5 <= 3.0 and "Clicked" in r5,
            f"clicks={s5['btn_mini']}, cursor={c5}, target=({tx5},{ty5}), err={err5:.1f}px",
        )

        # TEST 6: Double-click on list item
        tx6, ty6 = tgts["list_item0"]
        r6 = computer_control.computer_control({"action": "double_click", "x": tx6, "y": ty6, "label": "LoFi Chill Mix #1"})
        time.sleep(0.20)
        s6 = _get_state(port)
        _record(
            "TEST 6 (Double-Click List Item)",
            len(s6["dbl_clicks"]) == 1 and "Double" in r6,
            f"dbl_clicks={s6['dbl_clicks']}",
        )

        # TEST 7: Right-click context menu + left-click popup menu item via UIA
        tx7, ty7 = tgts["ctx_box"]
        r7a = computer_control.computer_control({"action": "right_click", "x": tx7, "y": ty7, "label": "Context Area"})
        time.sleep(0.28)
        s7a = _get_state(port)
        r7b = computer_control.computer_control({"action": "click", "target_text": "Copy Coordinates"})
        time.sleep(0.20)
        s7b = _get_state(port)
        if not s7b["menu_picks"]:
            screenact.press("esc")
        _record(
            "TEST 7 (Right-Click + Popup Menu UIA Click)",
            s7a["ctx_opens"] == 1 and "Copy Coordinates" in s7b["menu_picks"],
            f"ctx_opens={s7a['ctx_opens']}, menu_picks={s7b['menu_picks']} ({r7a} / {r7b})",
        )

        # TEST 8: Drag text selection across QLineEdit
        dx1, dy1 = tgts["drag_start"]
        dx2, dy2 = tgts["drag_end"]
        r8 = computer_control.computer_control({"action": "drag", "x1": dx1, "y1": dy1, "x2": dx2, "y2": dy2})
        time.sleep(0.20)
        s8 = _get_state(port)
        _record(
            "TEST 8 (Click-and-Drag Text Selection)",
            len(s8["line_selected"]) >= 5 and "Dragged" in r8,
            f"selected={s8['line_selected']!r}",
        )

        # TEST 9: Wheel scroll down & up + unfocused background window focus-recovery click
        sx9, sy9 = tgts["scroll_area"]
        computer_control.computer_control({"action": "move", "x": sx9, "y": sy9})
        computer_control.computer_control({"action": "scroll", "direction": "down", "amount": 6})
        time.sleep(0.18)
        s9_down = _get_state(port)
        computer_control.computer_control({"action": "scroll", "direction": "up", "amount": 6})
        time.sleep(0.18)
        s9_up = _get_state(port)
        # Defocus target window onto DummyOther, then click Refocus Action button
        _http_get(port, "/focus_other")
        time.sleep(0.22)
        bx, by = tgts["btn_bg"]
        act9 = screenact.click(screenact.Point(bx, by, origin="vision", label="Refocus Action"), verify=True, max_retries=2)
        time.sleep(0.18)
        s9_bg = _get_state(port)
        _record(
            "TEST 9 (Scroll Down/Up + Background Refocus Click)",
            s9_down["scroll_value"] > 0 and s9_up["scroll_value"] < s9_down["scroll_value"] and s9_bg["btn_bg"] >= 1 and act9.ok,
            f"scroll_down={s9_down['scroll_value']}, scroll_up={s9_up['scroll_value']}, bg_clicks={s9_bg['btn_bg']}, verified={act9.verified}, attempts={act9.attempts}",
        )

        # TEST 10: Safety confirmations block Send/Delete/Pay + screenshot logs present
        shown_confirms = []
        confirm.bind(lambda t, d: shown_confirms.append((t, d)), lambda: None)
        try:
            res_snd = computer_control.computer_control({"action": "click", "x": tgts["btn_send"][0], "y": tgts["btn_send"][1], "target_text": "Send Message"})
            res_del = computer_control.computer_control({"action": "click", "x": tgts["btn_delete"][0], "y": tgts["btn_delete"][1], "target_text": "Delete File"})
            res_pay = computer_control.computer_control({"action": "click", "x": tgts["btn_pay"][0], "y": tgts["btn_pay"][1], "target_text": "Pay $50"})
        finally:
            confirm.resolve(False)
            confirm.bind(None, None)
        time.sleep(0.15)
        s10 = _get_state(port)
        pngs = list(log_dir.glob("step_*.png"))
        jsonl_lines = (log_dir / "actions.jsonl").read_text(encoding="utf-8").splitlines() if (log_dir / "actions.jsonl").exists() else []
        _record(
            "TEST 10 (Safety Confirmations & Action Click Screenshots)",
            (
                "CONFIRMATION_PENDING" in res_snd
                and "CONFIRMATION_PENDING" in res_del
                and "CONFIRMATION_PENDING" in res_pay
                and s10["btn_send"] == 0
                and s10["btn_delete"] == 0
                and s10["btn_pay"] == 0
                and len(pngs) >= 8
                and len(jsonl_lines) >= 8
            ),
            f"confirms={len(shown_confirms)}, accidental_clicks=({s10['btn_send']},{s10['btn_delete']},{s10['btn_pay']}), screenshots={len(pngs)}, log_dir={log_dir}",
        )

    finally:
        try:
            _http_get(port, "/quit")
        except Exception:
            pass
        try:
            proc.wait(timeout=3.0)
        except Exception:
            proc.kill()
        try:
            tmp_py.unlink(missing_ok=True)
        except Exception:
            pass
        if saved_cursor is not None:
            try:
                screenact._move_windows(saved_cursor[0], saved_cursor[1], duration=0.05)
            except Exception:
                pass
        action_logger.set_log_dir(None)
        screenact.PRESERVE_PERSONAL_CURSOR = old_preserve

    passed_n = sum(1 for _, ok, _ in results if ok)
    print(f"\nSUMMARY: {passed_n}/{len(results)} real desktop click tests passed.")
    return 0 if passed_n == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(run_10_real_click_tests())
