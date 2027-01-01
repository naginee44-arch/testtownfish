import ctypes
import json
import os
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox

import cv2
import mss
import numpy as np
from PIL import Image, ImageTk

# ============================================================
# Windows SendInput (Hardware Scan Code - works in DirectX/FiveM)
# ============================================================
PUL = ctypes.POINTER(ctypes.c_ulong)
KEYEVENTF_SCANCODE = 0x0008
KEYEVENTF_KEYUP = 0x0002
SCAN_SPACE = 0x39

VK_F6 = 0x75
VK_F7 = 0x76


class KeyBdInput(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", PUL),
    ]


class HardwareInput(ctypes.Structure):
    _fields_ = [
        ("uMsg", ctypes.c_ulong),
        ("wParamL", ctypes.c_short),
        ("wParamH", ctypes.c_ushort),
    ]


class MouseInput(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_ulong),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", PUL),
    ]


class InputUnion(ctypes.Union):
    _fields_ = [
        ("ki", KeyBdInput),
        ("mi", MouseInput),
        ("hi", HardwareInput),
    ]


class Input(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_ulong),
        ("ii", InputUnion),
    ]


user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


SW_RESTORE = 9


def get_cursor_pos():
    pt = POINT()
    if user32.GetCursorPos(ctypes.byref(pt)):
        return (int(pt.x), int(pt.y))
    return None


def set_cursor_pos(pos):
    if pos is not None:
        user32.SetCursorPos(int(pos[0]), int(pos[1]))


def find_fivem_window():
    """Find the top-level visible FiveM window handle (HWND), or None."""
    result = []
    EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def _cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.lower()
        if "fivem" in title or "cfx.re" in title or "grand theft auto v" in title:
            result.append(hwnd)
            return False
        return True

    user32.EnumWindows(EnumWindowsProc(_cb), 0)
    return result[0] if result else None


def focus_window(hwnd) -> bool:
    """Reliably bring hwnd to the foreground on Windows."""
    if not hwnd or not user32.IsWindow(hwnd):
        return False
    fg_hwnd = user32.GetForegroundWindow()
    if fg_hwnd == hwnd:
        return True

    cur_tid = kernel32.GetCurrentThreadId()
    fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
    tgt_tid = user32.GetWindowThreadProcessId(hwnd, None)

    attached_fg = False
    attached_tgt = False
    try:
        if fg_tid and fg_tid != cur_tid:
            attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
        if tgt_tid and tgt_tid != cur_tid and tgt_tid != fg_tid:
            attached_tgt = bool(user32.AttachThreadInput(cur_tid, tgt_tid, True))

        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False
    finally:
        if attached_tgt:
            user32.AttachThreadInput(cur_tid, tgt_tid, False)
        if attached_fg:
            user32.AttachThreadInput(cur_tid, fg_tid, False)


def send_space(down: bool):
    extra = ctypes.c_ulong(0)
    flags = KEYEVENTF_SCANCODE | (0 if down else KEYEVENTF_KEYUP)
    ii = InputUnion()
    ii.ki = KeyBdInput(0, SCAN_SPACE, flags, 0, ctypes.pointer(extra))
    inp = Input(ctypes.c_ulong(1), ii)
    user32.SendInput(1, ctypes.pointer(inp), ctypes.sizeof(inp))


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


# Make process DPI-aware so screen coordinates match mss 1:1
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass


# ============================================================
# Config persistence
# ============================================================
def _get_config_path() -> str:
    if getattr(sys, "frozen", False):
        base = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "testtownfish")
        os.makedirs(base, exist_ok=True)
        return os.path.join(base, "config.json")
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")


CONFIG_PATH = _get_config_path()

DEFAULT_CONFIG = {
    "roi": None,  # {"left": int, "top": int, "width": int, "height": int}
    "kd": 0.18,
    "kf": 0.05,
    "offset": 0.00,
    "deadzone": 0.010,
    "always_on_top": True,
    "show_preview": True,
    "auto_focus_fivem": True,
}


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            cfg.update(data)
        except Exception:
            pass
    return cfg


def save_config(cfg: dict):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
    except Exception:
        pass


# ============================================================
# Vision Detector (calibrated on TEST TOWN Fishing UI)
# ============================================================
def analyze_roi(roi_bgr: np.ndarray):
    """
    Analyze the captured vertical REEL bar ROI (BGR image).
    Returns:
        (active: bool, fish_y_norm: float | None, box_center_norm: float | None,
         box_top_px: int | None, box_bot_px: int | None, is_green: bool)
    """
    h, w = roi_bgr.shape[:2]
    if h < 40 or w < 15:
        return False, None, None, None, None, False

    b = roi_bgr[:, :, 0].astype(np.float32)
    g = roi_bgr[:, :, 1].astype(np.float32)
    r = roi_bgr[:, :, 2].astype(np.float32)

    # 1. Check if REEL bar is currently visible (predominantly blue/teal)
    blue_ratio = float(np.mean((b > r + 25.0) & (b > 35.0)))
    if blue_ratio < 0.68:
        return False, None, None, None, None, False

    # 2. Detect Fish Icon (white outline in horizontal center of track)
    cx1, cx2 = int(w * 0.16), max(int(w * 0.84), int(w * 0.16) + 1)
    cb, cg, cr = b[:, cx1:cx2], g[:, cx1:cx2], r[:, cx1:cx2]

    white_mask = (cr > 100.0) & (cg > 110.0) & (cb > 120.0) & ((cb - cr) < 90.0)
    # Exclude horizontal borders spanning most of the width
    row_white_frac = white_mask.mean(axis=1)
    white_mask[row_white_frac > 0.72, :] = False
    white_mask[:3, :] = False
    white_mask[-3:, :] = False

    win = max(5, int(h * 0.07))
    row_counts = white_mask.sum(axis=1).astype(np.float32)
    conv = np.convolve(row_counts, np.ones(win, dtype=np.float32), mode="same")

    fish_y_norm = None
    if conv.max() >= 5.0:
        peak = int(np.argmax(conv))
        lo = max(0, peak - win)
        hi = min(h, peak + win + 1)
        ys = np.arange(lo, hi, dtype=np.float32)
        ws = row_counts[lo:hi]
        wsum = float(ws.sum())
        if wsum > 0:
            fish_y_norm = float((ys * ws).sum() / wsum) / float(h)

    # 3. Detect Catch Box (both blue/inactive and green/active states)
    ib = np.median(cb, axis=1)
    ig = np.median(cg, axis=1)

    # Green/teal state when fish is inside the box (G/B jumps from ~0.50 to ~0.85+)
    gb_ratio = ig / (ib + 1.0)
    green_score = np.clip((gb_ratio - 0.62) / 0.25, 0.0, 1.0)

    # Blue state brightness excess above linear vertical background gradient
    ys_all = np.arange(h, dtype=np.float32)
    top_bg = float(np.percentile(ib[: h // 2], 25))
    bot_bg = float(np.percentile(ib[h // 2 :], 25))
    bg_line = top_bg + (bot_bg - top_bg) * (ys_all - h * 0.25) / max(1.0, h * 0.5)
    bright_excess = np.clip((ib - bg_line - 12.0) / 25.0, 0.0, 1.0)

    # Left/right rim border R-channel
    edge_w = max(2, int(w * 0.12))
    edge_r = np.maximum(r[:, :edge_w].max(axis=1), r[:, -edge_w:].max(axis=1))
    edge_score = np.clip((edge_r - 22.0) / 35.0, 0.0, 1.0)

    row_box_score = np.maximum(green_score * 1.5, 0.55 * bright_excess + 0.45 * edge_score)
    row_box_score[:4] = 0.0
    row_box_score[-4:] = 0.0

    box_h = max(10, int(h * 0.35))
    box_conv = np.convolve(row_box_score, np.ones(box_h, dtype=np.float32) / box_h, mode="valid")
    box_top = int(np.argmax(box_conv))
    box_bot = box_top + box_h
    box_center_norm = (box_top + box_h / 2.0) / float(h)
    is_green = float(green_score[box_top:box_bot].mean()) > 0.35

    return True, fish_y_norm, box_center_norm, box_top, box_bot, is_green


# ============================================================
# Fullscreen Drag-to-Select ROI Overlay
# ============================================================
class ROISelector(tk.Toplevel):
    def __init__(self, master, on_selected):
        super().__init__(master)
        self.on_selected = on_selected
        self.start_x = 0
        self.start_y = 0
        self.rect_id = None

        # Cover full virtual screen (multi-monitor safe)
        with mss.mss() as sct:
            vmon = sct.monitors[0]
        self.vleft = vmon["left"]
        self.vtop = vmon["top"]
        self.vwidth = vmon["width"]
        self.vheight = vmon["height"]

        self.overrideredirect(True)
        self.geometry(f"{self.vwidth}x{self.vheight}+{self.vleft}+{self.vtop}")
        self.attributes("-topmost", True)
        self.attributes("-alpha", 0.30)
        self.configure(bg="black", cursor="crosshair")

        self.canvas = tk.Canvas(
            self,
            width=self.vwidth,
            height=self.vheight,
            bg="black",
            highlightthickness=0,
        )
        self.canvas.pack(fill=tk.BOTH, expand=True)

        # Instruction banner on primary monitor center
        cx = -self.vleft + self.winfo_screenwidth() // 2
        cy = -self.vtop + 90
        self.canvas.create_rectangle(
            cx - 290, cy - 28, cx + 290, cy + 28, fill="#111827", outline="#38bdf8", width=2
        )
        self.canvas.create_text(
            cx,
            cy,
            text="ลากคลุมเฉพาะแท่งสีน้ำเงินด้านใน (REEL) แล้วปล่อยเมาส์  |  กด ESC เพื่อยกเลิก",
            fill="white",
            font=("Segoe UI", 12, "bold"),
        )

        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Escape>", lambda e: self.destroy())
        self.focus_force()

    def _on_press(self, event):
        self.start_x = event.x
        self.start_y = event.y
        if self.rect_id:
            self.canvas.delete(self.rect_id)
        self.rect_id = self.canvas.create_rectangle(
            self.start_x, self.start_y, event.x, event.y, outline="#22d3ee", width=2, fill="#0ea5e9"
        )

    def _on_drag(self, event):
        if self.rect_id:
            self.canvas.coords(self.rect_id, self.start_x, self.start_y, event.x, event.y)

    def _on_release(self, event):
        x1 = min(self.start_x, event.x)
        y1 = min(self.start_y, event.y)
        x2 = max(self.start_x, event.x)
        y2 = max(self.start_y, event.y)
        w = x2 - x1
        h = y2 - y1
        self.destroy()
        if w >= 20 and h >= 60:
            roi = {
                "left": int(self.vleft + x1),
                "top": int(self.vtop + y1),
                "width": int(w),
                "height": int(h),
            }
            self.on_selected(roi)


# ============================================================
# Main Application
# ============================================================
class FishBotApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("testtownfish")
        self.root.configure(bg="#0f172a")
        self.root.resizable(False, False)

        self.cfg = load_config()
        self.running = False
        self.stop_event = threading.Event()
        self.space_held = False

        # Shared state for GUI preview & status
        self.state_lock = threading.Lock()
        self.status_text = "หยุดทำงาน (กด F6 เพื่อเริ่ม)"
        self.status_color = "#94a3b8"
        self.latest_preview = None
        self.fps = 0.0
        self.last_fish_y = None
        self.last_box_y = None

        self._build_ui()
        self.root.attributes("-topmost", bool(self.cfg.get("always_on_top", True)))

        # Start worker & hotkey threads
        self.worker_thread = threading.Thread(target=self._bot_loop, daemon=True)
        self.worker_thread.start()

        self.hotkey_thread = threading.Thread(target=self._hotkey_loop, daemon=True)
        self.hotkey_thread.start()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._ui_tick()

    def _build_ui(self):
        style = ttk.Style()
        style.theme_use("clam")
        style.configure("TFrame", background="#0f172a")
        style.configure("Card.TFrame", background="#1e293b")
        style.configure("TLabel", background="#0f172a", foreground="#e2e8f0", font=("Segoe UI", 10))
        style.configure("Card.TLabel", background="#1e293b", foreground="#e2e8f0", font=("Segoe UI", 9))
        style.configure("TCheckbutton", background="#0f172a", foreground="#cbd5e1", font=("Segoe UI", 9))

        main = tk.Frame(self.root, bg="#0f172a", padx=14, pady=12)
        main.pack(fill=tk.BOTH, expand=True)

        # Header
        hdr = tk.Frame(main, bg="#0f172a")
        hdr.pack(fill=tk.X, pady=(0, 8))
        tk.Label(
            hdr,
            text="ตัวช่วยกด Space ตกปลา",
            bg="#0f172a",
            fg="#38bdf8",
            font=("Segoe UI", 13, "bold"),
        ).pack(side=tk.LEFT)

        admin_txt = "Admin ✓" if is_admin() else "Normal"
        admin_fg = "#4ade80" if is_admin() else "#fbbf24"
        tk.Label(
            hdr,
            text=admin_txt,
            bg="#1e293b",
            fg=admin_fg,
            font=("Segoe UI", 8, "bold"),
            padx=6,
            pady=2,
        ).pack(side=tk.RIGHT)

        # Status Card
        card = tk.Frame(main, bg="#1e293b", padx=10, pady=8, highlightbackground="#334155", highlightthickness=1)
        card.pack(fill=tk.X, pady=(0, 10))

        self.lbl_status = tk.Label(
            card, text=self.status_text, bg="#1e293b", fg=self.status_color, font=("Segoe UI", 10, "bold")
        )
        self.lbl_status.pack(anchor="w")

        sub_row = tk.Frame(card, bg="#1e293b")
        sub_row.pack(fill=tk.X, pady=(4, 0))
        self.lbl_space = tk.Label(
            sub_row, text="SPACE: ปล่อย", bg="#334155", fg="#cbd5e1", font=("Segoe UI", 9, "bold"), padx=8, pady=2
        )
        self.lbl_space.pack(side=tk.LEFT)
        self.lbl_fps = tk.Label(sub_row, text="FPS: 0", bg="#1e293b", fg="#94a3b8", font=("Segoe UI", 9))
        self.lbl_fps.pack(side=tk.RIGHT)

        # Middle: Controls + Live Preview
        mid = tk.Frame(main, bg="#0f172a")
        mid.pack(fill=tk.X, pady=(0, 10))

        left_col = tk.Frame(mid, bg="#0f172a")
        left_col.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 10))

        # Action Buttons
        self.btn_toggle = tk.Button(
            left_col,
            text="เริ่มทำงาน (F6)",
            command=self.toggle_running,
            bg="#0284c7",
            fg="white",
            activebackground="#0369a1",
            activeforeground="white",
            relief=tk.FLAT,
            font=("Segoe UI", 10, "bold"),
            pady=7,
            cursor="hand2",
        )
        self.btn_toggle.pack(fill=tk.X, pady=(0, 6))

        self.btn_roi = tk.Button(
            left_col,
            text="เลือกกรอบแท่งปลา (F7)",
            command=self.select_roi,
            bg="#334155",
            fg="#f1f5f9",
            activebackground="#475569",
            activeforeground="white",
            relief=tk.FLAT,
            font=("Segoe UI", 9, "bold"),
            pady=6,
            cursor="hand2",
        )
        self.btn_roi.pack(fill=tk.X, pady=(0, 6))

        self.lbl_roi = tk.Label(
            left_col, text=self._roi_label_text(), bg="#0f172a", fg="#94a3b8", font=("Segoe UI", 8)
        )
        self.lbl_roi.pack(anchor="w", pady=(0, 8))

        # Tuning sliders
        self.kd_var = tk.DoubleVar(value=float(self.cfg.get("kd", 0.18)))
        self.kf_var = tk.DoubleVar(value=float(self.cfg.get("kf", 0.05)))
        self.off_var = tk.DoubleVar(value=float(self.cfg.get("offset", 0.00)))

        self._add_slider(left_col, "กันเด้ง / นุ่มนวล (Kd)", self.kd_var, 0.02, 0.40, 0.01)
        self._add_slider(left_col, "ดักหน้าปลา (Kf)", self.kf_var, 0.00, 0.20, 0.01)
        self._add_slider(left_col, "ชดเชยตำแหน่ง (Offset)", self.off_var, -0.10, 0.10, 0.01)

        # Checkboxes
        self.topmost_var = tk.BooleanVar(value=bool(self.cfg.get("always_on_top", True)))
        self.preview_var = tk.BooleanVar(value=bool(self.cfg.get("show_preview", True)))
        self.autofocus_var = tk.BooleanVar(value=bool(self.cfg.get("auto_focus_fivem", True)))

        chk_row = tk.Frame(left_col, bg="#0f172a")
        chk_row.pack(fill=tk.X, pady=(6, 0))
        tk.Checkbutton(
            chk_row,
            text="อยู่บนสุด",
            variable=self.topmost_var,
            command=self._on_opts_change,
            bg="#0f172a",
            fg="#cbd5e1",
            selectcolor="#1e293b",
            activebackground="#0f172a",
            activeforeground="#cbd5e1",
            font=("Segoe UI", 9),
        ).pack(side=tk.LEFT, padx=(0, 10))
        tk.Checkbutton(
            chk_row,
            text="พรีวิว",
            variable=self.preview_var,
            command=self._on_opts_change,
            bg="#0f172a",
            fg="#cbd5e1",
            selectcolor="#1e293b",
            activebackground="#0f172a",
            activeforeground="#cbd5e1",
            font=("Segoe UI", 9),
        ).pack(side=tk.LEFT)

        chk_row2 = tk.Frame(left_col, bg="#0f172a")
        chk_row2.pack(fill=tk.X, pady=(2, 0))
        tk.Checkbutton(
            chk_row2,
            text="สลับจอ FiveM ตอนปลามา + คืนเมาส์",
            variable=self.autofocus_var,
            command=self._on_opts_change,
            bg="#0f172a",
            fg="#cbd5e1",
            selectcolor="#1e293b",
            activebackground="#0f172a",
            activeforeground="#cbd5e1",
            font=("Segoe UI", 9),
        ).pack(side=tk.LEFT)

        # Right col: Live Preview Canvas
        self.preview_frame = tk.Frame(mid, bg="#1e293b", padx=4, pady=4, highlightbackground="#334155", highlightthickness=1)
        self.preview_frame.pack(side=tk.RIGHT, fill=tk.Y)
        self.preview_label = tk.Label(
            self.preview_frame,
            text="ยังไม่มี\nภาพพรีวิว",
            bg="#020617",
            fg="#64748b",
            width=10,
            height=13,
            font=("Segoe UI", 8),
        )
        self.preview_label.pack()

        # Footer tip
        tip = (
            "วิธีใช้: 1) รอปลากินเบ็ดแล้วกด F7 ลากคลุมเฉพาะแท่งสีน้ำเงิน\n"
            "2) กด F6 เพื่อเริ่ม/หยุดได้ตลอดเวลา (หากเกมไม่รับปุ่ม ให้รัน start_admin.bat)"
        )
        tk.Label(main, text=tip, bg="#0f172a", fg="#64748b", font=("Segoe UI", 8), justify=tk.LEFT).pack(anchor="w")

    def _add_slider(self, parent, title, var, mn, mx, res):
        row = tk.Frame(parent, bg="#0f172a")
        row.pack(fill=tk.X, pady=(2, 0))
        tk.Label(row, text=title, bg="#0f172a", fg="#cbd5e1", font=("Segoe UI", 8)).pack(side=tk.LEFT)
        val_lbl = tk.Label(row, text=f"{var.get():.2f}", bg="#0f172a", fg="#38bdf8", font=("Segoe UI", 8, "bold"))
        val_lbl.pack(side=tk.RIGHT)

        def _on_slide(_):
            val_lbl.config(text=f"{var.get():.2f}")
            self._save_sliders()

        scale = tk.Scale(
            parent,
            from_=mn,
            to=mx,
            resolution=res,
            orient=tk.HORIZONTAL,
            variable=var,
            command=_on_slide,
            showvalue=False,
            bg="#0f172a",
            fg="#38bdf8",
            troughcolor="#1e293b",
            highlightthickness=0,
            bd=0,
            sliderlength=14,
            length=190,
        )
        scale.pack(fill=tk.X)

    def _save_sliders(self):
        self.cfg["kd"] = round(float(self.kd_var.get()), 3)
        self.cfg["kf"] = round(float(self.kf_var.get()), 3)
        self.cfg["offset"] = round(float(self.off_var.get()), 3)
        save_config(self.cfg)

    def _on_opts_change(self):
        top = bool(self.topmost_var.get())
        self.root.attributes("-topmost", top)
        self.cfg["always_on_top"] = top
        self.cfg["show_preview"] = bool(self.preview_var.get())
        self.cfg["auto_focus_fivem"] = bool(self.autofocus_var.get())
        save_config(self.cfg)

    def _roi_label_text(self):
        roi = self.cfg.get("roi")
        if not roi:
            return "กรอบ: ยังไม่ได้เลือก"
        return f"กรอบ: {roi['left']},{roi['top']} ({roi['width']}x{roi['height']})"

    def select_roi(self):
        if self.running:
            self.toggle_running()
        self.root.withdraw()
        self.root.after(150, self._open_selector)

    def _open_selector(self):
        def _done(roi):
            self.cfg["roi"] = roi
            save_config(self.cfg)
            self.lbl_roi.config(text=self._roi_label_text())
            self.root.deiconify()

        sel = ROISelector(self.root, _done)
        sel.bind("<Destroy>", lambda e: self.root.deiconify() if e.widget is sel else None)

    def toggle_running(self):
        if not self.running:
            if not self.cfg.get("roi"):
                messagebox.showwarning("ยังไม่ได้เลือกกรอบ", "กรุณากด 'เลือกกรอบแท่งปลา (F7)' และลากคลุมแท่งสีน้ำเงินก่อนครับ")
                return
            self.running = True
            self.btn_toggle.config(text="หยุดทำงาน (F6)", bg="#dc2626", activebackground="#b91c1c")
        else:
            self.running = False
            self._set_space(False)
            self.btn_toggle.config(text="เริ่มทำงาน (F6)", bg="#0284c7", activebackground="#0369a1")
            with self.state_lock:
                self.status_text = "หยุดทำงาน (กด F6 เพื่อเริ่ม)"
                self.status_color = "#94a3b8"

    def _set_space(self, hold: bool):
        if hold != self.space_held:
            send_space(hold)
            self.space_held = hold

    def _hotkey_loop(self):
        prev_f6 = False
        prev_f7 = False
        while not self.stop_event.is_set():
            f6 = bool(user32.GetAsyncKeyState(VK_F6) & 0x8000)
            f7 = bool(user32.GetAsyncKeyState(VK_F7) & 0x8000)
            if f6 and not prev_f6:
                self.root.after(0, self.toggle_running)
            if f7 and not prev_f7:
                self.root.after(0, self.select_roi)
            prev_f6 = f6
            prev_f7 = f7
            time.sleep(0.04)

    def _bot_loop(self):
        prev_time = time.perf_counter()
        prev_box_y = None
        prev_fish_y = None
        box_vy = 0.0
        fish_vy = 0.0
        fps_smooth = 0.0
        preview_timer = 0.0

        # Auto-focus FiveM & restore previous window/cursor state
        switched_to_game = False
        prev_hwnd = None
        prev_cursor = None
        inactive_since = None

        def _restore_prev_focus():
            nonlocal switched_to_game, prev_hwnd, prev_cursor, inactive_since
            if switched_to_game:
                if prev_hwnd and user32.IsWindow(prev_hwnd):
                    focus_window(prev_hwnd)
                if prev_cursor is not None:
                    set_cursor_pos(prev_cursor)
                switched_to_game = False
                prev_hwnd = None
                prev_cursor = None
                inactive_since = None

        with mss.mss() as sct:
            while not self.stop_event.is_set():
                roi = self.cfg.get("roi")
                if not roi:
                    self._set_space(False)
                    _restore_prev_focus()
                    time.sleep(0.05)
                    continue

                if not self.running and not self.cfg.get("show_preview", True):
                    self._set_space(False)
                    _restore_prev_focus()
                    time.sleep(0.05)
                    continue

                t0 = time.perf_counter()
                dt = max(0.002, min(0.15, t0 - prev_time))
                prev_time = t0

                try:
                    raw = sct.grab(roi)
                    frame = np.asarray(raw)[:, :, :3]  # BGRA -> BGR
                except Exception:
                    self._set_space(False)
                    time.sleep(0.05)
                    continue

                active, fish_y, box_y, bt, bb, is_green = analyze_roi(frame)

                if self.running:
                    if active and fish_y is not None and box_y is not None:
                        inactive_since = None
                        # Switch focus to FiveM if user was on another window
                        if self.cfg.get("auto_focus_fivem", True) and not switched_to_game:
                            fivem_hwnd = find_fivem_window()
                            cur_fg = user32.GetForegroundWindow()
                            if fivem_hwnd and cur_fg != fivem_hwnd:
                                prev_hwnd = cur_fg
                                prev_cursor = get_cursor_pos()
                                if focus_window(fivem_hwnd):
                                    switched_to_game = True

                        # Update smoothed velocities (units: normalized height / second)
                        if prev_box_y is not None:
                            inst_bvy = (box_y - prev_box_y) / dt
                            box_vy = 0.45 * inst_bvy + 0.55 * box_vy
                        else:
                            box_vy = 0.0

                        if prev_fish_y is not None:
                            inst_fvy = (fish_y - prev_fish_y) / dt
                            fish_vy = 0.35 * inst_fvy + 0.65 * fish_vy
                        else:
                            fish_vy = 0.0

                        prev_box_y = box_y
                        prev_fish_y = fish_y

                        kd = float(self.cfg.get("kd", 0.18))
                        kf = float(self.cfg.get("kf", 0.05))
                        offset = float(self.cfg.get("offset", 0.00))
                        deadzone = float(self.cfg.get("deadzone", 0.010))

                        # Positive error => box is BELOW fish (y is larger) => press SPACE to go UP
                        pred_box_y = box_y + kd * box_vy
                        pred_fish_y = fish_y + kf * fish_vy + offset
                        control = pred_box_y - pred_fish_y

                        if control > deadzone:
                            self._set_space(True)
                        elif control < -deadzone:
                            self._set_space(False)

                        status = "กำลังดึงปลา! (อยู่ในกรอบ ✓)" if is_green else "กำลังดึงปลา! (กำลังไล่ตาม)"
                        color = "#4ade80" if is_green else "#38bdf8"
                    else:
                        self._set_space(False)
                        prev_box_y = None
                        prev_fish_y = None
                        box_vy = 0.0
                        fish_vy = 0.0
                        if switched_to_game:
                            if inactive_since is None:
                                inactive_since = t0
                            elif (t0 - inactive_since) >= 0.35:
                                _restore_prev_focus()
                        status = "รอปลากินเบ็ด..."
                        color = "#fbbf24"
                else:
                    self._set_space(False)
                    _restore_prev_focus()
                    prev_box_y = None
                    prev_fish_y = None
                    status = "หยุดทำงาน (กด F6 เพื่อเริ่ม)"
                    color = "#94a3b8"

                inst_fps = 1.0 / dt
                fps_smooth = inst_fps if fps_smooth == 0 else (0.15 * inst_fps + 0.85 * fps_smooth)

                # Update preview image at ~20 FPS to keep CPU super low
                preview_img = None
                if self.cfg.get("show_preview", True) and (t0 - preview_timer) >= 0.05:
                    preview_timer = t0
                    vis = frame.copy()
                    if active and bt is not None and bb is not None:
                        box_col = (80, 255, 120) if is_green else (0, 230, 255)
                        cv2.rectangle(vis, (2, bt), (vis.shape[1] - 3, bb), box_col, 2)
                    if active and fish_y is not None:
                        fy_px = int(fish_y * vis.shape[0])
                        cv2.circle(vis, (vis.shape[1] // 2, fy_px), 5, (0, 60, 255), -1)
                        cv2.circle(vis, (vis.shape[1] // 2, fy_px), 6, (255, 255, 255), 1)
                    vis_rgb = cv2.cvtColor(vis, cv2.COLOR_BGR2RGB)
                    # Resize to fit preview box nicely (width=76, height=220)
                    vis_resized = cv2.resize(vis_rgb, (76, 220), interpolation=cv2.INTER_AREA)
                    preview_img = Image.fromarray(vis_resized)

                with self.state_lock:
                    self.status_text = status
                    self.status_color = color
                    self.fps = fps_smooth
                    if preview_img is not None:
                        self.latest_preview = preview_img

                # Target ~100 Hz when active, ~25 Hz when idle
                sleep_s = 0.008 if (self.running and active) else 0.035
                elapsed = time.perf_counter() - t0
                if sleep_s > elapsed:
                    time.sleep(sleep_s - elapsed)

    def _ui_tick(self):
        with self.state_lock:
            st = self.status_text
            sc = self.status_color
            fps = self.fps
            pimg = self.latest_preview
            self.latest_preview = None

        self.lbl_status.config(text=st, fg=sc)
        self.lbl_fps.config(text=f"FPS: {fps:.0f}")
        if self.space_held:
            self.lbl_space.config(text="SPACE: กดค้าง ▲", bg="#0284c7", fg="white")
        else:
            self.lbl_space.config(text="SPACE: ปล่อย ▼", bg="#334155", fg="#cbd5e1")

        if self.cfg.get("show_preview", True) and pimg is not None:
            tk_img = ImageTk.PhotoImage(pimg)
            self.preview_label.config(image=tk_img, text="", width=76, height=220)
            self.preview_label.image = tk_img
        elif not self.cfg.get("show_preview", True):
            self.preview_label.config(image="", text="ปิดพรีวิว", width=10, height=13)

        self.root.after(40, self._ui_tick)

    def _on_close(self):
        self.stop_event.set()
        self._set_space(False)
        self.root.destroy()


def main():
    root = tk.Tk()
    FishBotApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
