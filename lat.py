"""LAT: Load Any Thing. A small, local HTTP(S) download queue with resumable partial files."""

from __future__ import annotations

import email.message
import importlib.util
import os
import queue
import re
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, ttk


APP_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
DB_PATH = APP_DIR / "downloads.sqlite3"
CHUNK_SIZE = 128 * 1024
MAX_ACTIVE = 3

# Dark palette in the style of Windows 11.
P = {
    "bg": "#1c1c21",
    "surface": "#25252b",
    "surface_hover": "#2c2c33",
    "selected": "#26324a",
    "field": "#2e2e36",
    "field_hover": "#383841",
    "track": "#35353e",
    "border": "#3a3a44",
    "text": "#f3f3f6",
    "muted": "#a0a0ad",
    "subtle": "#6f6f7c",
    "accent": "#4c8dff",
    "accent_hover": "#68a0ff",
    "accent_pressed": "#3b76de",
    "success": "#3fb96a",
    "warning": "#e3a83f",
    "danger": "#f0625a",
}

STATUS_LOOK = {
    "running": ("Downloading", "accent"),
    "queued": ("Queued", "muted"),
    "paused": ("Paused", "warning"),
    "complete": ("Completed", "success"),
    "error": ("Failed", "danger"),
}

FILE_KINDS = (
    ({"mp4", "mkv", "webm", "mov", "avi", "m4v", "flv", "ts", "wmv"}, "#a77bf7"),
    ({"mp3", "m4a", "aac", "flac", "wav", "ogg", "opus", "wma"}, "#2fbfa0"),
    ({"zip", "rar", "7z", "tar", "gz", "xz", "bz2", "iso", "cab"}, "#e3a83f"),
    ({"exe", "msi", "apk", "dmg", "appx", "msix", "bat", "cmd"}, "#f0625a"),
    ({"pdf", "doc", "docx", "txt", "xls", "xlsx", "ppt", "pptx", "epub", "csv"}, "#4c8dff"),
    ({"png", "jpg", "jpeg", "gif", "webp", "svg", "bmp", "ico", "heic"}, "#ec6cb9"),
)
# Links that end in one of these extensions are plain files: download them
# directly (resumable) even when video mode is on.
DIRECT_EXTS = set().union(*(extensions for extensions, _color in FILE_KINDS))

QUALITY_CHOICES = (
    ("Highest available", 0),
    ("2160p (4K)", 2160),
    ("1440p", 1440),
    ("1080p", 1080),
    ("720p", 720),
    ("480p", 480),
)

DEFAULT_SETTINGS = {
    "download_folder": str(Path.home() / "Downloads"),
    "video_default": "1",
    "quality": "0",
}


def quality_label(height) -> str:
    try:
        height = int(height or 0)
    except (TypeError, ValueError):
        height = 0
    for label, value in QUALITY_CHOICES:
        if value == height:
            return label
    return QUALITY_CHOICES[0][0]


def quality_height(label: str) -> int:
    return dict(QUALITY_CHOICES).get(label, 0)


def format_size(value: int | float | None) -> str:
    if value is None:
        return "—"
    amount = max(0.0, float(value))
    units = ("B", "KB", "MB", "GB", "TB")
    for unit in units:
        if amount < 1024 or unit == units[-1]:
            return f"{amount:.0f} {unit}" if unit == "B" else f"{amount:.1f} {unit}"
        amount /= 1024
    return f"{amount:.1f} TB"


def format_rate(value: int | float | None) -> str:
    if not value or value < 1:
        return "—"
    return f"{format_size(value)}/s"


def format_eta(seconds: float | None) -> str:
    if not seconds or seconds <= 0 or seconds > 99 * 3600:
        return ""
    total = max(1, int(seconds + 0.999))
    if total < 60:
        return f"{total}s left"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m {secs:02d}s left"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m left"


def blend(color: str, base: str, weight: float) -> str:
    """Mix `color` over `base`; weight 1.0 returns `color`."""
    c = [int(color[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(base[i:i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(c[i] * weight + b[i] * (1 - weight)):02x}" for i in range(3))


def file_kind(filename: str) -> tuple[str, str]:
    ext = Path(filename).suffix.lower().lstrip(".")
    for extensions, color in FILE_KINDS:
        if ext in extensions:
            return ext.upper(), color
    label = ext.upper()[:4] if ext and len(ext) <= 5 and ext.isalnum() else "FILE"
    return label, P["muted"]


def connect_db() -> sqlite3.Connection:
    db = sqlite3.connect(DB_PATH, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def load_settings() -> dict[str, str]:
    values = dict(DEFAULT_SETTINGS)
    with connect_db() as db:
        for row in db.execute("SELECT key, value FROM settings"):
            values[row["key"]] = row["value"]
    return values


def save_settings(values: dict[str, str]):
    with connect_db() as db:
        db.executemany(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            list(values.items()),
        )


def safe_filename(value: str) -> str:
    value = urllib.parse.unquote(value).strip().strip(".")
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value)
    value = value.rstrip(" .")
    return value[:180] or "download"


def filename_from_response(url: str, headers) -> str:
    disposition = headers.get("Content-Disposition", "")
    msg = email.message.Message()
    msg["content-disposition"] = disposition
    name = msg.get_filename()
    if name:
        return safe_filename(name)
    path_name = Path(urllib.parse.urlsplit(url).path).name
    return safe_filename(path_name or "download")


def enable_dpi_awareness():
    """Render crisply on scaled Windows displays instead of bitmap-stretched."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            import ctypes
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def style_title_bar(root: tk.Tk):
    """Ask Windows for a dark title bar that matches the window background."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        root.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id()
        dwm = ctypes.windll.dwmapi
        on = ctypes.c_int(1)
        if dwm.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(on), ctypes.sizeof(on)) != 0:
            dwm.DwmSetWindowAttribute(hwnd, 19, ctypes.byref(on), ctypes.sizeof(on))
        r, g, b = (int(P["bg"][i:i + 2], 16) for i in (1, 3, 5))
        caption = ctypes.c_int(r | (g << 8) | (b << 16))  # COLORREF is 0x00BBGGRR
        dwm.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(caption), ctypes.sizeof(caption))
    except Exception:
        pass


def make_icon(size: int) -> tk.PhotoImage:
    """Draw the app icon: a blue rounded square with a download arrow."""
    image = tk.PhotoImage(width=size, height=size)
    radius = size * 0.22
    for y in range(size):
        for x in range(size):
            u, v = (x + 0.5) / size, (y + 0.5) / size
            dx = max(radius - (x + 0.5), 0, (x + 0.5) - (size - radius))
            dy = max(radius - (y + 0.5), 0, (y + 0.5) - (size - radius))
            if dx * dx + dy * dy > radius * radius:
                continue
            arrow = (
                (0.19 <= v <= 0.55 and abs(u - 0.5) <= 0.07)
                or (0.42 <= v <= 0.68 and abs(u - 0.5) <= (0.68 - v) * 1.05)
                or (0.76 <= v <= 0.83 and 0.25 <= u <= 0.75)
            )
            image.put("#ffffff" if arrow else P["accent"], to=(x, y))
    return image


def rounded_rect(canvas: tk.Canvas, x1, y1, x2, y2, r, **options):
    points = (x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
              x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1)
    return canvas.create_polygon(points, smooth=True, **options)


class FitLabel(tk.Label):
    """A label that shortens its text with an ellipsis instead of growing."""

    def __init__(self, parent, font: tkfont.Font, **options):
        super().__init__(parent, font=font, width=1, anchor="w", **options)
        self._font = font
        self._full = ""
        self.bind("<Configure>", lambda _event: self._fit(), add="+")

    def set_text(self, text: str):
        if text != self._full:
            self._full = text
            self._fit()

    def _fit(self):
        text = self._full
        available = self.winfo_width() - 6
        if available <= 10 or self._font.measure(text) <= available:
            self.configure(text=text)
            return
        low, high = 0, len(text)
        while low < high:
            mid = (low + high + 1) // 2
            if self._font.measure(text[:mid] + "…") <= available:
                low = mid
            else:
                high = mid - 1
        self.configure(text=text[:low].rstrip() + "…")


class ProgressBar(tk.Canvas):
    """A thin, rounded progress bar."""

    def __init__(self, parent, thickness: int, background: str):
        super().__init__(parent, height=thickness, bg=background, highlightthickness=0, bd=0)
        self.thickness = thickness
        self.value = 0.0
        self.color = P["accent"]
        self.indeterminate = False
        self.track = self.create_line(0, 0, 0, 0, fill=P["track"], width=thickness, capstyle="round")
        self.fill = self.create_line(0, 0, 0, 0, fill=self.color, width=thickness, capstyle="round")
        self.bind("<Configure>", lambda _event: self.draw())

    def set(self, value: float, color: str, indeterminate: bool = False):
        self.value = min(1.0, max(0.0, value))
        self.color = color
        self.indeterminate = indeterminate
        self.draw()

    def draw(self):
        width = self.winfo_width()
        radius = self.thickness / 2
        if width <= self.thickness:
            return
        self.coords(self.track, radius, radius, width - radius, radius)
        span = width - 2 * radius
        if self.indeterminate:
            segment = span * 0.25
            start = (time.monotonic() * 0.6 % 1.0) * (span + segment) - segment
            x0, x1 = max(0.0, start), min(span, start + segment)
        else:
            x0, x1 = 0.0, span * self.value
        if x1 - x0 <= 0.5 and not (self.value > 0 and not self.indeterminate):
            self.itemconfigure(self.fill, state="hidden")
            return
        self.coords(self.fill, radius + x0, radius, radius + max(x1, x0 + 0.5), radius)
        self.itemconfigure(self.fill, state="normal", fill=self.color)


class DownloadRow(tk.Frame):
    """One download shown as a card: type badge, name, status, progress, details."""

    def __init__(self, app: "DownloadApp", parent, item_id: str):
        px = app.px
        super().__init__(parent, bg=P["surface"], highlightthickness=1,
                         highlightbackground=P["surface"], highlightcolor=P["surface"])
        self.app = app
        self.item_id = item_id
        self.selected = False
        self.hovered = False
        self.status_color = P["muted"]
        self.last_key = None
        self.badge_key = None

        self.badge = tk.Canvas(self, width=px(40), height=px(40), bg=P["surface"], highlightthickness=0, bd=0)
        self.name = FitLabel(self, app.f_bold, fg=P["text"], bg=P["surface"])
        self.pill = tk.Label(self, font=app.f_pill, padx=px(9), pady=px(1))
        self.bar = ProgressBar(self, px(5), P["surface"])
        self.meta = FitLabel(self, app.f_small, fg=P["muted"], bg=P["surface"])
        self.right = tk.Label(self, font=app.f_small, fg=P["muted"], bg=P["surface"], anchor="e")

        self.badge.grid(row=0, column=0, rowspan=3, padx=(px(14), px(12)), pady=px(12))
        self.name.grid(row=0, column=1, sticky="ew", pady=(px(11), 0))
        self.pill.grid(row=0, column=2, sticky="e", padx=(px(10), px(14)), pady=(px(11), 0))
        self.bar.grid(row=1, column=1, columnspan=2, sticky="ew", padx=(0, px(14)), pady=(px(7), px(6)))
        self.meta.grid(row=2, column=1, sticky="ew", pady=(0, px(11)))
        self.right.grid(row=2, column=2, sticky="e", padx=(px(10), px(14)), pady=(0, px(11)))
        self.columnconfigure(1, weight=1)

        for widget in (self, *self.winfo_children()):
            widget.bind("<Button-1>", lambda _e: app.select(item_id))
            widget.bind("<Double-Button-1>", lambda _e: app.show_in_folder(item_id))
            widget.bind("<Button-3>", lambda e: app.show_context_menu(item_id, e))
            widget.bind("<Enter>", self._on_enter)
            widget.bind("<Leave>", self._on_leave)

        # "Open file · Open folder" links, shown on finished downloads.
        self.actions = tk.Frame(self, bg=P["surface"])
        self.links = []
        for text, command in (("Open file", lambda: app.open_file(item_id)),
                              ("·", None),
                              ("Open folder", lambda: app.show_in_folder(item_id))):
            link = tk.Label(self.actions, text=text, font=app.f_link if command else app.f_small,
                            fg=P["accent"] if command else P["subtle"], bg=P["surface"],
                            cursor="hand2" if command else "", padx=px(4))
            link.pack(side="left")
            link.bind("<Enter>", self._on_enter)
            link.bind("<Leave>", self._on_leave)
            link.bind("<Button-3>", lambda e: app.show_context_menu(item_id, e))
            if command:
                link.bind("<Button-1>", lambda _e, c=command: (app.select(item_id), c()))
                link.bind("<Enter>", lambda _e, w=link: w.configure(fg=P["accent_hover"], font=app.f_link_hover), add="+")
                link.bind("<Leave>", lambda _e, w=link: w.configure(fg=P["accent"], font=app.f_link), add="+")
            self.links.append(link)
        self.actions.bind("<Leave>", self._on_leave)
        self.actions.grid(row=2, column=2, sticky="e", padx=(px(10), px(10)), pady=(0, px(9)))
        self.actions.grid_remove()

    def _on_enter(self, _event):
        if not self.hovered:
            self.hovered = True
            self._paint()

    def _on_leave(self, _event):
        self.after_idle(self._check_hover)

    def _check_hover(self):
        if not self.winfo_exists():
            return
        widget = self.winfo_containing(*self.winfo_pointerxy())
        path, me = str(widget) if widget else "", str(self)
        inside = path == me or path.startswith(me + ".")
        if inside != self.hovered:
            self.hovered = inside
            self._paint()

    def set_selected(self, selected: bool):
        if selected != self.selected:
            self.selected = selected
            self._paint()

    def _paint(self):
        if self.selected:
            bg, border = P["selected"], P["accent"]
        elif self.hovered:
            bg, border = P["surface_hover"], P["surface_hover"]
        else:
            bg, border = P["surface"], P["surface"]
        self.configure(bg=bg, highlightbackground=border, highlightcolor=border)
        for widget in (self.badge, self.name, self.bar, self.meta, self.right, self.actions, *self.links):
            widget.configure(bg=bg)
        self.pill.configure(bg=blend(self.status_color, bg, 0.18), fg=self.status_color)

    def _draw_badge(self, filename: str):
        label, color = file_kind(filename)
        if self.badge_key == (label, color):
            return
        self.badge_key = (label, color)
        size = int(self.badge.cget("width"))
        self.badge.delete("all")
        rounded_rect(self.badge, 1, 1, size - 1, size - 1, self.app.px(10),
                     fill=blend(color, P["surface"], 0.2), outline="")
        self.badge.create_text(size / 2, size / 2, text=label, fill=color, font=self.app.f_badge)

    def update_from(self, row, downloaded: int, total: int | None, speed: float):
        status = row["status"]
        label, color_key = STATUS_LOOK.get(status, (status.title(), "muted"))
        color = P[color_key]
        running = status == "running"
        if status == "complete":
            fraction = 1.0
        elif total:
            fraction = downloaded / total if total > 0 else 0.0
        else:
            fraction = 0.0
        indeterminate = running and not total
        percent = f"{fraction * 100:.0f}%" if total else ""

        if status == "error":
            meta, meta_color = row["error"] or "The download failed.", P["danger"]
        else:
            if status == "complete":
                size_text = format_size(total or downloaded)
            elif total:
                size_text = f"{format_size(downloaded)} of {format_size(total)}"
            else:
                size_text = format_size(downloaded) if downloaded else "Waiting for size…"
            parts = [size_text]
            if running and total and speed > 1:
                eta = format_eta((total - downloaded) / speed)
                if eta:
                    parts.append(eta)
            parts.append(row["destination"])
            meta, meta_color = "   ·   ".join(parts), P["muted"]

        if running:
            right = "   ·   ".join(x for x in (percent, format_rate(speed) if speed > 1 else "") if x)
        elif status in ("paused", "queued"):
            right = percent
        else:
            right = ""

        key = (row["filename"], status, fraction, meta, right)
        if key == self.last_key and not indeterminate:
            return
        self.last_key = key
        self._draw_badge(row["filename"])
        self.name.set_text(row["filename"])
        if color != self.status_color or self.pill.cget("text") != label:
            self.status_color = color
            self.pill.configure(text=label)
            self._paint()
        self.bar.set(fraction, color, indeterminate)
        self.meta.set_text(meta)
        self.meta.configure(fg=meta_color)
        self.right.configure(text=right, fg=P["text"] if running else P["muted"])
        if status == "complete":
            self.right.grid_remove()
            self.actions.grid()
        else:
            self.actions.grid_remove()
            self.right.grid()


class ScrollList(tk.Frame):
    """A scrollable column of rows with an empty-state message."""

    def __init__(self, parent, app: "DownloadApp"):
        super().__init__(parent, bg=P["bg"])
        self.app = app
        self.canvas = tk.Canvas(self, bg=P["bg"], highlightthickness=0, bd=0, yscrollincrement=app.px(24))
        self.inner = tk.Frame(self.canvas, bg=P["bg"])
        self.window = self.canvas.create_window(0, 0, window=self.inner, anchor="nw")
        self.scroll = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview,
                                    style="Thin.Vertical.TScrollbar")
        self.canvas.configure(yscrollcommand=self._on_yscroll)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.inner.bind("<Configure>", lambda _e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(self.window, width=e.width))
        for widget in (self.canvas, self.inner):
            widget.bind("<Button-1>", lambda _e: app.select(None))
        app.root.bind_all("<MouseWheel>", self._on_wheel, add="+")

        self.empty = tk.Frame(self, bg=P["bg"])
        icon = tk.Canvas(self.empty, width=app.px(56), height=app.px(56), bg=P["bg"], highlightthickness=0)
        icon.create_oval(1, 1, app.px(55), app.px(55), fill=P["surface"], outline="")
        icon.create_text(app.px(28), app.px(28), text=app.icon_glyph, fill=P["accent"], font=app.f_icon)
        icon.pack()
        tk.Label(self.empty, text="No downloads yet", font=app.f_section, fg=P["text"], bg=P["bg"]).pack(pady=(app.px(12), app.px(2)))
        tk.Label(self.empty, text="Paste a link above and press Enter to start.",
                 font=app.f_body, fg=P["muted"], bg=P["bg"]).pack()

    def set_empty(self, empty: bool):
        if empty:
            self.empty.place(relx=0.5, rely=0.42, anchor="center")
        else:
            self.empty.place_forget()

    def _on_yscroll(self, first, last):
        self.scroll.set(first, last)
        needed = float(first) > 0.0 or float(last) < 1.0
        if needed and not self.scroll.winfo_ismapped():
            self.scroll.pack(side="right", fill="y", padx=(self.app.px(6), 0), before=self.canvas)
        elif not needed and self.scroll.winfo_ismapped():
            self.scroll.pack_forget()

    def _on_wheel(self, event):
        widget = self.winfo_containing(event.x_root, event.y_root)
        path, me = str(widget) if widget else "", str(self.canvas)
        if not (path == me or path.startswith(me + ".")):
            return
        first, last = self.canvas.yview()
        if first <= 0.0 and last >= 1.0:
            return
        self.canvas.yview_scroll(int(-event.delta / 120) * 2, "units")

    def ensure_visible(self, widget: tk.Widget):
        self.update_idletasks()
        total = self.inner.winfo_height()
        if total <= 0:
            return
        top, bottom = widget.winfo_y(), widget.winfo_y() + widget.winfo_height()
        view_top = self.canvas.canvasy(0)
        view_bottom = view_top + self.canvas.winfo_height()
        if top < view_top:
            self.canvas.yview_moveto(top / total)
        elif bottom > view_bottom:
            self.canvas.yview_moveto((bottom - self.canvas.winfo_height()) / total)


class DownloadApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("LAT: Load Any Thing")
        self.scale = max(1.0, root.winfo_fpixels("1i") / 96)
        self._init_fonts()
        self._apply_theme()
        root.geometry(f"{self.px(1080)}x{self.px(660)}")
        root.minsize(self.px(780), self.px(500))
        self.icons = [make_icon(self.px(32)), make_icon(self.px(16))]
        root.iconphoto(True, *self.icons)
        self.executor = ThreadPoolExecutor(max_workers=MAX_ACTIVE)
        self.controls: dict[str, threading.Event] = {}
        self.active: set[str] = set()
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.progress: dict[str, tuple[int, int | None]] = {}
        self.speeds: dict[str, float] = {}
        self.samples: dict[str, tuple[float, int]] = {}
        self.ui_events: queue.Queue[tuple[str, str]] = queue.Queue()
        self._init_db()
        self.settings = load_settings()
        self.destination = tk.StringVar(value=self.settings["download_folder"])
        self.url = tk.StringVar()
        self.video_page = tk.BooleanVar(value=self.settings["video_default"] == "1")
        self.quality = tk.StringVar(value=quality_label(self.settings["quality"]))
        self.rows: dict[str, DownloadRow] = {}
        self.row_data: dict[str, sqlite3.Row] = {}
        self.row_order: list[str] = []
        self.selected_id: str | None = None

        self._build_ui()
        self._refresh()
        style_title_bar(root)
        self._tick()
        root.protocol("WM_DELETE_WINDOW", self.close)

    # ----- look and feel -------------------------------------------------

    def px(self, value: float) -> int:
        return int(round(value * self.scale))

    def _init_fonts(self):
        families = set(tkfont.families(self.root))
        text = "Segoe UI Variable Text" if "Segoe UI Variable Text" in families else "Segoe UI"
        display = "Segoe UI Variable Display" if "Segoe UI Variable Display" in families else "Segoe UI"
        self.f_body = tkfont.Font(self.root, family=text, size=10)
        self.f_input = tkfont.Font(self.root, family=text, size=11)
        self.f_small = tkfont.Font(self.root, family=text, size=9)
        self.f_link = tkfont.Font(self.root, family=text, size=9, weight="bold")
        self.f_link_hover = tkfont.Font(self.root, family=text, size=9, weight="bold", underline=True)
        self.f_bold = tkfont.Font(self.root, family=text, size=10, weight="bold")
        self.f_pill = tkfont.Font(self.root, family=text, size=8, weight="bold")
        self.f_badge = tkfont.Font(self.root, family=text, size=8, weight="bold")
        self.f_section = tkfont.Font(self.root, family=display, size=12, weight="bold")
        self.f_title = tkfont.Font(self.root, family=display, size=18, weight="bold")
        for icon_font in ("Segoe Fluent Icons", "Segoe MDL2 Assets"):
            if icon_font in families:
                self.f_icon = tkfont.Font(self.root, family=icon_font, size=18)
                self.icon_glyph = ""  # Download glyph
                break
        else:
            self.f_icon = tkfont.Font(self.root, family=text, size=18, weight="bold")
            self.icon_glyph = "↓"

    def _apply_theme(self):
        px = self.px
        self.root.configure(background=P["bg"])
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(".", background=P["bg"], foreground=P["text"], font=self.f_body,
                        borderwidth=0, focuscolor=P["bg"], troughcolor=P["bg"],
                        selectbackground=P["accent"], selectforeground="#ffffff")
        style.configure("TFrame", background=P["bg"])
        style.configure("Card.TFrame", background=P["surface"])
        style.configure("TLabel", background=P["bg"], foreground=P["text"])
        style.configure("Title.TLabel", font=self.f_title)
        style.configure("Subtitle.TLabel", foreground=P["muted"])
        style.configure("Stats.TLabel", foreground=P["muted"], font=self.f_body)
        style.configure("Section.TLabel", font=self.f_section)
        style.configure("Count.TLabel", foreground=P["muted"], background=P["field"],
                        font=self.f_pill, padding=(px(8), px(1)))
        style.configure("CardMuted.TLabel", background=P["surface"], foreground=P["muted"])
        style.configure("Hint.TLabel", foreground=P["subtle"], font=self.f_small)

        # Flat buttons without the dotted focus rectangle.
        button_layout = [("Button.border", {"sticky": "nswe", "border": "1", "children": [
            ("Button.padding", {"sticky": "nswe", "children": [("Button.label", {"sticky": "nswe"})]})]})]
        for name, bg, hover, pressed, disabled, fg in (
            ("TButton", P["field"], P["field_hover"], P["border"], P["field"], P["text"]),
            ("Accent.TButton", P["accent"], P["accent_hover"], P["accent_pressed"],
             blend(P["accent"], P["surface"], 0.35), "#ffffff"),
            ("Ghost.TButton", P["bg"], P["surface_hover"], P["field"], P["bg"], P["text"]),
        ):
            style.layout(name, button_layout)
            style.configure(name, background=bg, foreground=fg, bordercolor=bg, lightcolor=bg,
                            darkcolor=bg, padding=(px(14), px(7)), relief="flat", anchor="center")
            states = [("disabled", disabled), ("pressed", pressed), ("active", hover)]
            style.map(name, background=states, bordercolor=states, lightcolor=states, darkcolor=states,
                      foreground=[("disabled", P["subtle"])])
        style.configure("Accent.TButton", font=self.f_bold, padding=(px(22), px(9)))
        style.configure("Ghost.TButton", padding=(px(12), px(6)))

        for name, pad in (("TEntry", (px(10), px(6))), ("Big.TEntry", (px(12), px(9)))):
            style.configure(name, fieldbackground=P["field"], foreground=P["text"], insertcolor=P["text"],
                            bordercolor=P["border"], lightcolor=P["field"], darkcolor=P["field"],
                            padding=pad, selectbackground=P["accent"], selectforeground="#ffffff")
            style.map(name, bordercolor=[("focus", P["accent"])], lightcolor=[("focus", P["accent"])])

        style.configure("Card.TCheckbutton", background=P["surface"], foreground=P["text"],
                        indicatorbackground=P["field"], indicatorforeground="#ffffff",
                        upperbordercolor=P["border"], lowerbordercolor=P["border"],
                        indicatormargin=(0, 0, px(8), 0), focuscolor=P["surface"], padding=(0, px(2)))
        style.map("Card.TCheckbutton",
                  background=[("active", P["surface"])],
                  indicatorbackground=[("selected", P["accent"]), ("active", P["field_hover"])],
                  upperbordercolor=[("selected", P["accent"])],
                  lowerbordercolor=[("selected", P["accent"])])

        style.layout("Thin.Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
            ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
        style.configure("Thin.Vertical.TScrollbar", troughcolor=P["bg"], background=P["border"],
                        bordercolor=P["bg"], lightcolor=P["border"], darkcolor=P["border"],
                        arrowsize=px(8), gripcount=0)
        style.map("Thin.Vertical.TScrollbar",
                  background=[("active", P["subtle"])], lightcolor=[("active", P["subtle"])],
                  darkcolor=[("active", P["subtle"])])

        disabled_field = blend(P["field"], P["surface"], 0.4)
        style.configure("TCombobox", fieldbackground=P["field"], background=P["field"], foreground=P["text"],
                        arrowcolor=P["muted"], bordercolor=P["border"], lightcolor=P["field"],
                        darkcolor=P["field"], padding=(px(10), px(5)), arrowsize=px(13),
                        selectbackground=P["field"], selectforeground=P["text"], insertcolor=P["text"])
        style.map("TCombobox",
                  fieldbackground=[("disabled", disabled_field), ("readonly", P["field"])],
                  background=[("disabled", disabled_field), ("active", P["field_hover"]), ("readonly", P["field"])],
                  foreground=[("disabled", P["subtle"])],
                  arrowcolor=[("disabled", P["subtle"]), ("active", P["text"])],
                  bordercolor=[("focus", P["accent"])],
                  lightcolor=[("disabled", disabled_field)], darkcolor=[("disabled", disabled_field)],
                  selectbackground=[("readonly", P["field"])], selectforeground=[("readonly", P["text"])])
        for option, value in (("background", P["surface"]), ("foreground", P["text"]),
                              ("selectBackground", P["accent"]), ("selectForeground", "#ffffff"),
                              ("borderWidth", 0), ("font", self.f_body)):
            self.root.option_add(f"*TCombobox*Listbox.{option}", value)

        style.configure("Card.TLabel", background=P["surface"], foreground=P["text"], font=self.f_bold)
        style.configure("CardHint.TLabel", background=P["surface"], foreground=P["subtle"], font=self.f_small)

    # ----- layout --------------------------------------------------------

    def _init_db(self):
        with connect_db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS downloads (
                id TEXT PRIMARY KEY, url TEXT NOT NULL, filename TEXT NOT NULL,
                destination TEXT NOT NULL, status TEXT NOT NULL,
                downloaded INTEGER NOT NULL DEFAULT 0, total INTEGER,
                error TEXT, created REAL NOT NULL, mode TEXT NOT NULL DEFAULT 'file'
            )""")
            columns = {r[1] for r in db.execute("PRAGMA table_info(downloads)")}
            if "mode" not in columns:
                db.execute("ALTER TABLE downloads ADD COLUMN mode TEXT NOT NULL DEFAULT 'file'")
            if "quality" not in columns:
                # Maximum video height; 0 means the highest available.
                db.execute("ALTER TABLE downloads ADD COLUMN quality INTEGER NOT NULL DEFAULT 0")
            db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            # A process exit may interrupt a transfer; preserve its partial file.
            db.execute("UPDATE downloads SET status='paused' WHERE status IN ('running','queued')")

    def _build_ui(self):
        px = self.px
        outer = ttk.Frame(self.root, padding=(px(24), px(18), px(24), px(14)))
        outer.pack(fill="both", expand=True)

        header = ttk.Frame(outer)
        header.pack(fill="x")
        ttk.Label(header, text="LAT", style="Title.TLabel").pack(side="left")
        ttk.Label(header, text="Load Any Thing", style="Subtitle.TLabel").pack(
            side="left", padx=(px(12), 0), pady=(px(9), 0))
        ttk.Button(header, text="Settings", command=self.open_settings).pack(
            side="right", pady=(px(4), 0))
        self.stats_label = ttk.Label(header, style="Stats.TLabel")
        self.stats_label.pack(side="right", padx=(0, px(16)), pady=(px(9), 0))

        card = ttk.Frame(outer, style="Card.TFrame", padding=px(16))
        card.pack(fill="x", pady=(px(14), px(20)))
        url_entry = ttk.Entry(card, textvariable=self.url, style="Big.TEntry", font=self.f_input)
        url_entry.grid(row=0, column=0, sticky="ew")
        url_entry.bind("<Return>", lambda _event: self.add_download())
        self.url_entry = url_entry
        ttk.Button(card, text="Download", style="Accent.TButton", command=self.add_download).grid(
            row=0, column=1, sticky="ns", padx=(px(10), 0))
        placeholder = tk.Label(card, text="Paste a link to download…", font=self.f_input,
                               fg=P["subtle"], bg=P["field"], cursor="xterm")
        placeholder.bind("<Button-1>", lambda _e: url_entry.focus_set())

        def update_placeholder(*_args):
            if self.url.get():
                placeholder.place_forget()
            else:
                placeholder.place(in_=url_entry, x=px(13), rely=0.5, anchor="w")
        self.url.trace_add("write", update_placeholder)
        update_placeholder()

        options = ttk.Frame(card, style="Card.TFrame")
        options.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(px(12), 0))
        ttk.Label(options, text="Save to", style="CardMuted.TLabel").pack(side="left")
        ttk.Entry(options, textvariable=self.destination).pack(
            side="left", fill="x", expand=True, padx=(px(10), px(8)))
        ttk.Button(options, text="Browse…", command=self.choose_folder).pack(side="left")
        ttk.Checkbutton(options, text="Video page / stream", variable=self.video_page,
                        style="Card.TCheckbutton").pack(side="left", padx=(px(18), 0))
        quality_box = ttk.Combobox(options, textvariable=self.quality, state="readonly", width=16,
                                   values=[label for label, _height in QUALITY_CHOICES], font=self.f_body)
        quality_box.pack(side="left", padx=(px(10), 0))
        quality_box.bind("<<ComboboxSelected>>", lambda _e: quality_box.selection_clear())

        def update_quality_state(*_args):
            quality_box.configure(state="readonly" if self.video_page.get() else "disabled")
        self.video_page.trace_add("write", update_quality_state)
        update_quality_state()
        card.columnconfigure(0, weight=1)

        toolbar = ttk.Frame(outer)
        toolbar.pack(fill="x", pady=(0, px(10)))
        ttk.Label(toolbar, text="Downloads", style="Section.TLabel").pack(side="left")
        self.count_label = ttk.Label(toolbar, style="Count.TLabel")
        self.count_label.pack(side="left", padx=(px(10), 0))
        self.btn_clear = ttk.Button(toolbar, text="Clear history", style="Ghost.TButton", command=self.clear_history)
        self.btn_remove = ttk.Button(toolbar, text="Remove", style="Ghost.TButton", command=self.remove_selected)
        self.btn_folder = ttk.Button(toolbar, text="Open folder", style="Ghost.TButton",
                                     command=lambda: self.show_in_folder(self.selected_id))
        self.btn_open = ttk.Button(toolbar, text="Open file", style="Ghost.TButton",
                                   command=lambda: self.open_file(self.selected_id))
        self.btn_pause = ttk.Button(toolbar, text="Pause", style="Ghost.TButton", command=self.pause_selected)
        self.btn_resume = ttk.Button(toolbar, text="Resume", style="Ghost.TButton", command=self.resume_selected)
        self.btn_clear.pack(side="right")
        tk.Frame(toolbar, bg=P["border"], width=1, height=px(20)).pack(side="right", padx=px(8))
        for button in (self.btn_remove, self.btn_folder, self.btn_open):
            button.pack(side="right", padx=(px(2), 0))
        tk.Frame(toolbar, bg=P["border"], width=1, height=px(20)).pack(side="right", padx=px(8))
        for button in (self.btn_pause, self.btn_resume):
            button.pack(side="right", padx=(px(2), 0))

        self.list = ScrollList(outer, self)
        self.list.pack(fill="both", expand=True)

        ttk.Label(outer, style="Hint.TLabel",
                  text=f"Up to {MAX_ACTIVE} downloads at once  ·  Resume needs server range support  ·  "
                       "Double-click to open file location, right-click for more").pack(fill="x", pady=(px(10), 0))

        self.root.bind("<Delete>", self._on_key_delete)
        self.root.bind("<Up>", lambda e: self._move_selection(-1, e))
        self.root.bind("<Down>", lambda e: self._move_selection(1, e))
        self.root.bind("<Escape>", lambda _e: self.select(None))
        self.root.bind("<Control-l>", lambda _e: url_entry.focus_set())
        url_entry.focus_set()

    def _typing(self) -> bool:
        return isinstance(self.root.focus_get(), (ttk.Entry, tk.Entry))

    def _on_key_delete(self, _event):
        if not self._typing():
            self.remove_selected()

    def _move_selection(self, step: int, _event):
        if self._typing() or not self.row_order:
            return
        if self.selected_id in self.row_order:
            index = self.row_order.index(self.selected_id) + step
        else:
            index = 0 if step > 0 else len(self.row_order) - 1
        index = max(0, min(len(self.row_order) - 1, index))
        self.select(self.row_order[index])
        self.list.ensure_visible(self.rows[self.row_order[index]])

    def select(self, item_id: str | None):
        if item_id is not None and item_id not in self.rows:
            item_id = None
        if self.selected_id in self.rows:
            self.rows[self.selected_id].set_selected(False)
        self.selected_id = item_id
        if item_id:
            self.rows[item_id].set_selected(True)
            self.root.focus_set()
        self._update_actions()

    def _update_actions(self):
        row = self.row_data.get(self.selected_id) if self.selected_id else None
        status = row["status"] if row else None
        with self.lock:
            active = self.selected_id in self.active

        def enable(button, on):
            button.state(["!disabled"] if on else ["disabled"])
        enable(self.btn_resume, status in ("paused", "error", "queued"))
        enable(self.btn_pause, status in ("running", "queued"))
        enable(self.btn_remove, row is not None and not active)
        enable(self.btn_folder, row is not None)
        enable(self.btn_open, status == "complete")

    def show_context_menu(self, item_id: str, event):
        self.select(item_id)
        row = self.row_data.get(item_id)
        if not row:
            return
        status = row["status"]
        with self.lock:
            active = item_id in self.active
        menu = tk.Menu(self.root, tearoff=0, bg=P["surface"], fg=P["text"], activebackground=P["accent"],
                       activeforeground="#ffffff", disabledforeground=P["subtle"], bd=0, font=self.f_body)

        def add(label, command, enabled=True):
            menu.add_command(label=label, command=command, state="normal" if enabled else "disabled")
        add("Open file", lambda: self.open_file(item_id), status == "complete")
        add("Open file location", lambda: self.show_in_folder(item_id))
        add("Copy link", lambda: self.copy_link(item_id))
        menu.add_separator()
        add("Resume", self.resume_selected, status in ("paused", "error", "queued"))
        add("Pause", self.pause_selected, status in ("running", "queued"))
        add("Remove", self.remove_selected, not active)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    # ----- settings ------------------------------------------------------

    def open_settings(self):
        px = self.px
        win = tk.Toplevel(self.root)
        win.withdraw()
        win.title("Settings")
        win.configure(bg=P["bg"])
        win.transient(self.root)
        win.resizable(False, False)
        folder = tk.StringVar(value=self.settings["download_folder"])
        video = tk.BooleanVar(value=self.settings["video_default"] == "1")
        quality = tk.StringVar(value=quality_label(self.settings["quality"]))

        body = ttk.Frame(win, padding=(px(24), px(20), px(24), px(20)))
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="Settings", style="Section.TLabel").pack(anchor="w", pady=(0, px(14)))

        card = ttk.Frame(body, style="Card.TFrame", padding=px(18))
        card.pack(fill="x")
        ttk.Label(card, text="Default download location", style="Card.TLabel").grid(
            row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(card, text="New downloads are saved here unless you change “Save to” in the main window.",
                  style="CardHint.TLabel").grid(row=1, column=0, columnspan=2, sticky="w", pady=(px(2), px(8)))
        ttk.Entry(card, textvariable=folder, width=52).grid(row=2, column=0, sticky="ew")

        def browse():
            chosen = filedialog.askdirectory(parent=win, initialdir=folder.get() or str(Path.home()))
            if chosen:
                folder.set(str(Path(chosen)))
        ttk.Button(card, text="Browse…", command=browse).grid(row=2, column=1, padx=(px(8), 0))

        tk.Frame(card, bg=P["border"], height=1).grid(row=3, column=0, columnspan=2, sticky="ew", pady=px(16))

        ttk.Label(card, text="Video downloads", style="Card.TLabel").grid(row=4, column=0, columnspan=2, sticky="w")
        ttk.Checkbutton(card, text="Download as video by default (yt-dlp)", variable=video,
                        style="Card.TCheckbutton").grid(row=5, column=0, columnspan=2, sticky="w", pady=(px(8), 0))
        ttk.Label(card, text="Direct file links such as .zip, .exe or .pdf still download as normal files.",
                  style="CardHint.TLabel").grid(row=6, column=0, columnspan=2, sticky="w", pady=(px(2), px(12)))
        quality_row = ttk.Frame(card, style="Card.TFrame")
        quality_row.grid(row=7, column=0, columnspan=2, sticky="w")
        ttk.Label(quality_row, text="Default video quality", style="CardMuted.TLabel").pack(side="left")
        box = ttk.Combobox(quality_row, textvariable=quality, state="readonly", width=18,
                           values=[label for label, _height in QUALITY_CHOICES], font=self.f_body)
        box.pack(side="left", padx=(px(12), 0))
        box.bind("<<ComboboxSelected>>", lambda _e: box.selection_clear())
        card.columnconfigure(0, weight=1)

        def save():
            path = Path(folder.get().strip() or DEFAULT_SETTINGS["download_folder"]).expanduser()
            try:
                path.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                messagebox.showerror("Download location", f"This folder can't be used:\n{exc}", parent=win)
                return
            self.settings.update({
                "download_folder": str(path),
                "video_default": "1" if video.get() else "0",
                "quality": str(quality_height(quality.get())),
            })
            save_settings(self.settings)
            self.destination.set(str(path))
            self.video_page.set(video.get())
            self.quality.set(quality.get())
            close()

        def close():
            win.grab_release()
            win.destroy()

        buttons = ttk.Frame(body)
        buttons.pack(fill="x", pady=(px(18), 0))
        ttk.Button(buttons, text="Save", style="Accent.TButton", command=save).pack(side="right")
        ttk.Button(buttons, text="Cancel", command=close).pack(side="right", padx=(0, px(8)))
        win.bind("<Escape>", lambda _e: close())
        win.bind("<Return>", lambda _e: save())
        win.protocol("WM_DELETE_WINDOW", close)

        win.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - win.winfo_reqwidth()) // 2
        y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - win.winfo_reqheight()) // 3)
        win.geometry(f"+{x}+{y}")
        win.deiconify()
        style_title_bar(win)
        win.grab_set()
        win.focus_set()

    # ----- file actions --------------------------------------------------

    def _paths(self, item_id: str | None):
        row = self.row_data.get(item_id) if item_id else None
        if not row:
            return None, None
        folder = Path(row["destination"])
        return folder, folder / row["filename"]

    def open_file(self, item_id: str):
        _folder, path = self._paths(item_id)
        if path and path.is_file():
            os.startfile(path)
        else:
            messagebox.showinfo("File not found", "The downloaded file was moved or deleted.")

    def show_in_folder(self, item_id: str | None):
        folder, path = self._paths(item_id)
        if not folder:
            return
        part = path.with_name(path.name + ".part")
        target = path if path.exists() else part if part.exists() else None
        if target and sys.platform == "win32":
            subprocess.Popen(f'explorer /select,"{target}"')
        elif folder.is_dir():
            os.startfile(folder)
        else:
            messagebox.showinfo("Folder not found", f"The folder no longer exists:\n{folder}")

    def copy_link(self, item_id: str):
        row = self.row_data.get(item_id)
        if row:
            self.root.clipboard_clear()
            self.root.clipboard_append(row["url"])

    def choose_folder(self):
        chosen = filedialog.askdirectory(initialdir=self.destination.get() or str(Path.home()))
        if chosen:
            self.destination.set(chosen)

    # ----- queue ---------------------------------------------------------

    def add_download(self):
        raw = self.url.get().strip()
        parsed = urllib.parse.urlsplit(raw)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            messagebox.showerror("Invalid URL", "Enter a complete HTTP or HTTPS URL.")
            return
        extension = Path(urllib.parse.unquote(parsed.path)).suffix.lower().lstrip(".")
        video = self.video_page.get() and extension not in DIRECT_EXTS
        if video and importlib.util.find_spec("yt_dlp") is None:
            messagebox.showerror(
                "Video support needs yt-dlp",
                "Install it in the same Python environment used to run this app:\n\n"
                "python -m pip install -U yt-dlp\n\n"
                "Install FFmpeg too if the video site provides separate audio and video tracks.",
            )
            return
        folder = Path(self.destination.get()).expanduser()
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            messagebox.showerror("Destination error", str(exc))
            return
        name = safe_filename(Path(parsed.path).name or "download")
        item_id = uuid.uuid4().hex
        with connect_db() as db:
            mode = "video" if video else "file"
            height = quality_height(self.quality.get()) if video else 0
            db.execute("INSERT INTO downloads(id,url,filename,destination,status,created,mode,quality) "
                       "VALUES(?,?,?,?,?,?,?,?)",
                       (item_id, raw, name, str(folder), "queued", time.time(), mode, height))
        self.url.set("")
        self._refresh()
        self._start(item_id)

    def _start(self, item_id: str):
        with self.lock:
            if item_id in self.active:
                event = self.controls.get(item_id)
                if event:
                    event.set()
                    self.samples.pop(item_id, None)
                    self.speeds[item_id] = 0.0
                    with connect_db() as db:
                        db.execute("UPDATE downloads SET status='running', error=NULL WHERE id=?", (item_id,))
                    self.ui_events.put(("refresh", item_id))
                return
            if len(self.active) >= MAX_ACTIVE:
                # Wait for a free slot; _start_queued picks it up when one opens.
                with connect_db() as db:
                    db.execute("UPDATE downloads SET status='queued', error=NULL WHERE id=?", (item_id,))
                self.ui_events.put(("refresh", item_id))
                return
            event = self.controls.setdefault(item_id, threading.Event())
            event.set()
            self.samples.pop(item_id, None)
            self.speeds[item_id] = 0.0
            self.active.add(item_id)
        with connect_db() as db:
            db.execute("UPDATE downloads SET status='running', error=NULL WHERE id=?", (item_id,))
        self.executor.submit(self._download, item_id)
        self._refresh()

    def _start_queued(self):
        with self.lock:
            free = MAX_ACTIVE - len(self.active)
        if free <= 0 or self.stop_event.is_set():
            return
        with connect_db() as db:
            rows = db.execute("SELECT id FROM downloads WHERE status='queued' ORDER BY created").fetchall()
        for row in rows[:free]:
            self._start(row["id"])

    def _download(self, item_id: str):
        try:
            with connect_db() as db:
                row = db.execute("SELECT * FROM downloads WHERE id=?", (item_id,)).fetchone()
            if not row:
                return
            if row["mode"] == "video":
                self._download_video(item_id, row)
                return
            folder = Path(row["destination"])
            folder.mkdir(parents=True, exist_ok=True)
            final_path = folder / row["filename"]
            part_path = final_path.with_name(final_path.name + ".part")
            offset = part_path.stat().st_size if part_path.exists() else 0
            headers = {"User-Agent": "LAT/0.1", "Accept-Encoding": "identity"}
            if offset:
                headers["Range"] = f"bytes={offset}-"
            req = urllib.request.Request(row["url"], headers=headers)
            try:
                response = urllib.request.urlopen(req, timeout=30)
            except urllib.error.HTTPError as exc:
                raise RuntimeError(f"HTTP {exc.code}: {exc.reason}") from exc
            with response:
                status_code = getattr(response, "status", response.getcode())
                if offset and status_code != 206:
                    # Server ignored Range; restart safely instead of corrupting the file.
                    offset = 0
                content_length = response.headers.get("Content-Length")
                total = (offset + int(content_length)) if content_length and content_length.isdigit() else None
                filename = filename_from_response(row["url"], response.headers)
                if filename != row["filename"]:
                    final_path = folder / filename
                    part_path = final_path.with_name(final_path.name + ".part")
                with connect_db() as db:
                    db.execute("UPDATE downloads SET filename=?, downloaded=?, total=? WHERE id=?",
                               (filename, offset, total, item_id))
                mode = "ab" if offset and status_code == 206 else "wb"
                downloaded = offset
                with open(part_path, mode) as output:
                    while True:
                        event = self.controls.get(item_id)
                        while event is not None and not event.wait(timeout=0.2):
                            if self.stop_event.is_set():
                                raise InterruptedError("App is closing; partial file kept for resume.")
                        if self.stop_event.is_set():
                            raise InterruptedError("App is closing; partial file kept for resume.")
                        block = response.read(CHUNK_SIZE)
                        if not block:
                            break
                        output.write(block)
                        downloaded += len(block)
                        self._record_progress(item_id, downloaded, total)
                        self.ui_events.put(("progress", item_id))
                        if downloaded % (CHUNK_SIZE * 8) < CHUNK_SIZE:
                            with connect_db() as db:
                                db.execute("UPDATE downloads SET downloaded=?, total=? WHERE id=?",
                                           (downloaded, total, item_id))
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(part_path, final_path)
            with connect_db() as db:
                db.execute("UPDATE downloads SET status='complete', downloaded=?, total=?, error=NULL WHERE id=?",
                           (downloaded, total or downloaded, item_id))
        except Exception as exc:
            with connect_db() as db:
                if self.stop_event.is_set():
                    db.execute("UPDATE downloads SET status='paused', error=NULL WHERE id=?", (item_id,))
                else:
                    db.execute("UPDATE downloads SET status='error', error=? WHERE id=?", (str(exc)[:500], item_id))
        finally:
            with self.lock:
                self.active.discard(item_id)
            self.ui_events.put(("refresh", item_id))

    def _download_video(self, item_id: str, row):
        """Use yt-dlp's extractors for page URLs and HLS/DASH streams."""
        try:
            try:
                import yt_dlp
            except ImportError as exc:
                raise RuntimeError("Video page support needs yt-dlp. Install it with: python -m pip install -U yt-dlp") from exc

            folder = Path(row["destination"])
            folder.mkdir(parents=True, exist_ok=True)
            output_template = str(folder / "%(title).180B [%(id)s].%(ext)s")

            def progress_hook(data):
                if data.get("status") != "downloading":
                    return
                event = self.controls.get(item_id)
                while event is not None and not event.wait(timeout=0.2):
                    # Pause at yt-dlp's progress boundary; a resume continues the transfer.
                    pass
                got = int(data.get("downloaded_bytes") or 0)
                total = data.get("total_bytes") or data.get("total_bytes_estimate")
                total = int(total) if total else None
                name = Path(data.get("filename") or row["filename"]).name
                self._record_progress(item_id, got, total, data.get("_speed"))
                with connect_db() as db:
                    db.execute("UPDATE downloads SET filename=?, downloaded=?, total=? WHERE id=?",
                               (name, got, total, item_id))
                self.ui_events.put(("progress", item_id))

            # Best video + best audio, ranked by resolution first so the highest
            # resolution wins; a quality cap picks the largest size at or below it.
            height = int(row["quality"] or 0) if "quality" in row.keys() else 0
            options = {
                "format": "bv*+ba/b",
                "format_sort": [f"res:{height}" if height else "res", "fps"],
                "merge_output_format": "mp4",
                "outtmpl": output_template,
                "noplaylist": True,
                "continuedl": True,
                "overwrites": False,
                "quiet": True,
                "no_warnings": True,
                "progress_hooks": [progress_hook],
            }
            # Use the FFmpeg executable kept beside this app when available.
            app_dir = APP_DIR
            local_ffmpeg = app_dir / "ffmpeg.exe"
            if local_ffmpeg.is_file():
                options["ffmpeg_location"] = str(local_ffmpeg)
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(row["url"], download=True)
                output_path = Path(info.get("filepath") or ydl.prepare_filename(info))
                if not output_path.exists():
                    # Merging may change the extension after prepare_filename().
                    merged = output_path.with_suffix(".mp4")
                    if merged.exists():
                        output_path = merged
                    else:
                        matches = list(output_path.parent.glob(output_path.stem + ".*"))
                        if matches:
                            output_path = matches[0]
                if not output_path.exists():
                    raise RuntimeError("yt-dlp finished but the output file could not be located.")
                size = output_path.stat().st_size
            with connect_db() as db:
                db.execute("UPDATE downloads SET filename=?,status='complete',downloaded=?,total=?,error=NULL WHERE id=?",
                           (output_path.name, size, size, item_id))
            with self.lock:
                self.progress[item_id] = (size, size)
                self.speeds[item_id] = 0.0
        except Exception as exc:
            # yt-dlp may report only a summary when no bundled request handler works.
            details = getattr(exc, "unexpected_errors", None)
            error_text = str(exc)
            if details:
                error_text += ": " + "; ".join(
                    f"{type(detail).__name__}: {detail}; file={getattr(detail, 'filename', None)!r}"
                    for detail in details
                )
            with connect_db() as db:
                if self.stop_event.is_set():
                    db.execute("UPDATE downloads SET status='paused',error=NULL WHERE id=?", (item_id,))
                else:
                    db.execute("UPDATE downloads SET status='error',error=? WHERE id=?", (error_text[:500], item_id))
        finally:
            with self.lock:
                self.active.discard(item_id)
            self.ui_events.put(("refresh", item_id))

    def _selected_id(self):
        return self.selected_id

    def _record_progress(self, item_id: str, downloaded: int, total: int | None, reported_speed=None):
        now = time.monotonic()
        with self.lock:
            self.progress[item_id] = (downloaded, total)
            if reported_speed:
                self.speeds[item_id] = float(reported_speed)
                self.samples[item_id] = (now, downloaded)
            else:
                previous = self.samples.get(item_id)
                if previous:
                    then, old_bytes = previous
                    elapsed = now - then
                    if elapsed >= 0.5:
                        instant = max(0.0, (downloaded - old_bytes) / elapsed)
                        old_speed = self.speeds.get(item_id, 0.0)
                        self.speeds[item_id] = instant if old_speed <= 0 else old_speed * 0.65 + instant * 0.35
                        self.samples[item_id] = (now, downloaded)
                else:
                    self.samples[item_id] = (now, downloaded)

    def resume_selected(self):
        item_id = self._selected_id()
        if item_id:
            self._start(item_id)

    def pause_selected(self):
        item_id = self._selected_id()
        if not item_id:
            return
        event = self.controls.get(item_id)
        if event:
            event.clear()
            with self.lock:
                self.speeds[item_id] = 0.0
                current = self.progress.get(item_id, (0, None))[0]
                self.samples[item_id] = (time.monotonic(), current)
        row = self.row_data.get(item_id)
        if event or (row and row["status"] == "queued"):
            with connect_db() as db:
                db.execute("UPDATE downloads SET status='paused' WHERE id=?", (item_id,))
            self._refresh()

    def remove_selected(self):
        item_id = self._selected_id()
        if not item_id:
            return
        if item_id in self.active:
            messagebox.showinfo("Transfer active", "Pause the transfer before removing it.")
            return
        with connect_db() as db:
            row = db.execute("SELECT destination,filename FROM downloads WHERE id=?", (item_id,)).fetchone()
            db.execute("DELETE FROM downloads WHERE id=?", (item_id,))
        if row:
            part = Path(row["destination"]) / (row["filename"] + ".part")
            if part.exists():
                try:
                    part.unlink()
                except OSError:
                    pass
        self.controls.pop(item_id, None)
        self._refresh()

    def clear_history(self):
        """Remove finished queue records without touching downloaded files."""
        with self.lock:
            active_ids = set(self.active)
        with connect_db() as db:
            rows = db.execute(
                "SELECT id FROM downloads WHERE status IN ('complete', 'error')"
            ).fetchall()
        item_ids = [row["id"] for row in rows if row["id"] not in active_ids]
        if not item_ids:
            messagebox.showinfo(
                "Clear History",
                "There are no completed or failed downloads to clear.\n"
                "Active and paused downloads are kept.",
            )
            return
        if not messagebox.askyesno(
            "Clear History",
            f"Remove {len(item_ids)} completed or failed entr"
            f"{'y' if len(item_ids) == 1 else 'ies'} from the queue?\n\n"
            "Downloaded files will not be deleted. Active and paused downloads are kept.",
        ):
            return
        placeholders = ",".join("?" for _ in item_ids)
        with connect_db() as db:
            db.execute(
                f"DELETE FROM downloads WHERE id IN ({placeholders}) "
                "AND status IN ('complete', 'error')",
                item_ids,
            )
        with self.lock:
            for item_id in item_ids:
                self.progress.pop(item_id, None)
                self.speeds.pop(item_id, None)
                self.samples.pop(item_id, None)
        self._refresh()

    # ----- refresh -------------------------------------------------------

    def _refresh(self):
        with connect_db() as db:
            rows = db.execute("SELECT * FROM downloads ORDER BY created DESC").fetchall()
        ids = [row["id"] for row in rows]
        self.row_data = {row["id"]: row for row in rows}
        for item_id in [i for i in self.rows if i not in self.row_data]:
            self.rows.pop(item_id).destroy()

        running, total_speed = 0, 0.0
        for row in rows:
            item_id = row["id"]
            widget = self.rows.get(item_id)
            if widget is None:
                widget = self.rows[item_id] = DownloadRow(self, self.list.inner, item_id)
            with self.lock:
                downloaded, total = self.progress.get(item_id, (row["downloaded"], row["total"]))
                speed = self.speeds.get(item_id, 0.0) if row["status"] == "running" else 0.0
            if row["status"] == "running":
                running += 1
                total_speed += speed
            widget.update_from(row, downloaded, total, speed)

        if ids != self.row_order:
            for widget in self.rows.values():
                widget.pack_forget()
            for item_id in ids:
                self.rows[item_id].pack(fill="x", pady=(0, self.px(8)))
            self.row_order = ids

        self.list.set_empty(not rows)
        self.count_label.configure(text=str(len(rows)))
        if running:
            speed_text = f"   ·   {format_rate(total_speed)}" if total_speed > 1 else ""
            self.stats_label.configure(text=f"{running} active{speed_text}", foreground=P["accent"])
        else:
            done = sum(1 for row in rows if row["status"] == "complete")
            self.stats_label.configure(text=f"{done} completed" if rows else "", foreground=P["muted"])
        if self.selected_id not in self.rows:
            self.selected_id = None
        self._update_actions()

    def _tick(self):
        changed = False
        slot_freed = False
        while True:
            try:
                kind, _item_id = self.ui_events.get_nowait()
                changed = True
                slot_freed = slot_freed or kind == "refresh"
            except queue.Empty:
                break
        if slot_freed:
            self._start_queued()
        if changed:
            self._refresh()
        else:
            for widget in self.rows.values():
                if widget.bar.indeterminate:
                    widget.bar.draw()
        self.root.after(400, self._tick)

    def close(self):
        self.stop_event.set()
        with self.lock:
            for item_id in tuple(self.active):
                event = self.controls.get(item_id)
                if event:
                    event.set()
        self.executor.shutdown(wait=False, cancel_futures=True)
        self.root.destroy()


if __name__ == "__main__":
    enable_dpi_awareness()
    app_root = tk.Tk()
    DownloadApp(app_root)
    app_root.mainloop()
