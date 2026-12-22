"""musictidy.gui — Apple HIG 风格 Tkinter 图形界面。

与飞牛小管家（fnos-port-manager）的「音乐」页面保持同一套信息架构与交互语义：
  设置音乐目录 / OpenList → 扫描 → 联网识别（可重试未命中）→ 生成整理计划
  → 执行整理（写标签 / 移动归档 / 外置歌词 / 专辑封面 / 清理空目录）
  → 撤销上次整理；检测结果与整理计划可分段筛选、搜索、分页加载。

实际整理由 `python -m musictidy.cli` 子进程完成（状态文件驱动，本地与 OpenList
两种后端），界面只负责配置、展示、确认与进度。长任务可随时停止。
"""
from __future__ import annotations

import os
import queue
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from pathlib import Path
try:
    from tkinter import filedialog
except ImportError as e:  # pragma: no cover
    raise ImportError(
        "tkinter 不可用。官方 python.org 安装包自带 tkinter；\n"
        "  - Windows: 重新安装 Python 时勾选 tcl/tk 组件\n"
        "  - Debian/Ubuntu: sudo apt install python3-tk\n"
        "  - 或改用 CLI: python -m musictidy.cli --help"
    ) from e

from . import gui_engine as ge


def _asset_file(name: str) -> str:
    """定位随包图标资源（兼容源码运行与 PyInstaller 打包目录）。"""
    candidates = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "musictidy" / "assets" / name)
    candidates.append(Path(__file__).resolve().parent / "assets" / name)
    for path in candidates:
        if path.is_file():
            return str(path)
    return ""


# ================================================================== 主题
def _detect_dark() -> bool:
    """跟随系统浅色/深色外观（不提供应用内开关，符合 HIG）。"""
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            ) as key:
                value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
                return int(value) == 0
        except Exception:  # noqa: BLE001
            return False
    if sys.platform == "darwin":
        try:
            import subprocess

            out = subprocess.run(
                ["defaults", "read", "-g", "AppleInterfaceStyle"],
                capture_output=True,
                text=True,
                timeout=1.5,
            )
            return out.returncode == 0 and "dark" in (out.stdout or "").lower()
        except Exception:  # noqa: BLE001
            return False
    gtk = os.environ.get("GTK_THEME", "")
    return "dark" in gtk.lower()


LIGHT = {
    "bg": "#f2f2f7", "cell": "#ffffff", "field": "#e9e9ee", "fill": "#e3e3e8",
    "label": "#000000", "label2": "#5c5c63", "label3": "#8a8a91", "placeholder": "#6e6e76",
    "separator": "#d5d5da", "accent": "#007aff", "accent_fill": "#0071ec", "accent_hover": "#0067d8",
    "accent_text": "#0062ce", "accent_tint": "#e3f0ff", "accent_tint_hover": "#d2e5ff",
    "danger_fill": "#d70015", "danger_hover": "#bf0013", "danger_text": "#c90014",
    "danger_tint": "#fde7e6", "warn_text": "#8a3d00", "warn_tint": "#fcecd9",
    "success_text": "#146c2e", "success_tint": "#e2f4e7",
    "neutral_text": "#5c5c63", "neutral_tint": "#e9e9ee",
    "track": "#e1e1e6", "selected": "#ffffff", "log": "#f6f6f9", "white": "#ffffff",
}
DARK = {
    "bg": "#000000", "cell": "#1c1c1e", "field": "#2c2c2e", "fill": "#2c2c2e",
    "label": "#ffffff", "label2": "#a8a8af", "label3": "#787880", "placeholder": "#98989f",
    "separator": "#38383a", "accent": "#0a84ff", "accent_fill": "#0974df", "accent_hover": "#0b82f5",
    "accent_text": "#58a9ff", "accent_tint": "#12304f", "accent_tint_hover": "#1a3f66",
    "danger_fill": "#c90014", "danger_hover": "#e00016", "danger_text": "#ff6961",
    "danger_tint": "#3a1c1e", "warn_text": "#ffb340", "warn_tint": "#3a2a12",
    "success_text": "#4cd964", "success_tint": "#1c3826",
    "neutral_text": "#a8a8af", "neutral_tint": "#2c2c2e",
    "track": "#1c1c1e", "selected": "#636366", "log": "#2c2c2e", "white": "#ffffff",
}


def _round_rect(canvas: tk.Canvas, x1, y1, x2, y2, r, **kwargs):
    r = max(0, min(r, (x2 - x1) / 2, (y2 - y1) / 2))
    pts = [
        x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
        x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
        x1, y2, x1, y2 - r, x1, y1 + r, x1, y1,
    ]
    return canvas.create_polygon(pts, smooth=True, splinesteps=24, **kwargs)


# ================================================================== 自定义控件
class Btn(tk.Canvas):
    """圆角按钮：prominent / tinted / plain / destructive / danger-tinted。"""

    def __init__(self, master, theme, fonts, scale, text, command, kind="plain", bg=None):
        self._scale = scale
        self._theme = theme
        self._fonts = fonts
        self._text = text
        self._command = command
        self._kind = kind
        self._enabled = True
        self._hover = False
        self._focused = False
        self._bg = bg or master.cget("bg")
        super().__init__(
            master, height=self._s(32), width=self._s(80), bg=self._bg,
            highlightthickness=0, bd=0, takefocus=1,
        )
        self.bind("<Button-1>", self._click)
        self.bind("<Enter>", self._enter)
        self.bind("<Leave>", self._leave)
        self.bind("<Return>", self._key)
        self.bind("<space>", self._key)
        self.bind("<FocusIn>", self._focus_in)
        self.bind("<FocusOut>", self._focus_out)
        self._resize()
        self._draw()
        self._sync_cursor()

    def _s(self, n):
        return max(1, int(round(n * self._scale)))

    def _colors(self):
        t = self._theme
        k = self._kind
        if not self._enabled:
            return t["fill"], t["label3"], t["fill"]
        if k == "prominent":
            return (t["accent_hover"] if self._hover else t["accent_fill"]), t["white"], t["accent_fill"]
        if k == "tinted":
            return (t["accent_tint_hover"] if self._hover else t["accent_tint"]), t["accent_text"], t["accent_tint"]
        if k == "destructive":
            return (t["danger_hover"] if self._hover else t["danger_fill"]), t["white"], t["danger_fill"]
        if k == "danger-tinted":
            return t["danger_tint"], t["danger_text"], t["danger_tint"]
        return (t["fill"] if self._hover else self._bg), t["accent_text"], self._bg

    def _resize(self):
        f = self._fonts["btn"]
        width = max(self._s(44), f.measure(self._text) + self._s(28))
        self.configure(width=width, height=self._s(32))

    def _draw(self):
        self.delete("all")
        w = int(self.winfo_width() or int(self.cget("width")))
        h = int(self.winfo_height() or int(self.cget("height")))
        if w <= 1:
            w = int(self.cget("width"))
        if h <= 1:
            h = int(self.cget("height"))
        fill, fg, outline = self._colors()
        _round_rect(self, 1, 1, w - 1, h - 1, self._s(8), fill=fill, outline=outline)
        if self._focused and self._enabled:
            _round_rect(self, 0, 0, w, h, self._s(9), fill="", outline=self._theme["accent"], width=self._s(2))
        self.create_text(
            w / 2, h / 2, text=self._text, fill=fg, font=self._fonts["btn"], anchor="center",
        )

    def _sync_cursor(self):
        try:
            self.configure(cursor="hand2" if self._enabled else "")
        except tk.TclError:
            pass

    def _click(self, _evt=None):
        self.focus_set()
        if self._enabled and self._command:
            self._command()

    def _key(self, _evt=None):
        if self._enabled and self._command:
            self._command()
        return "break"

    def _enter(self, _evt=None):
        self._hover = True
        self._draw()

    def _leave(self, _evt=None):
        self._hover = False
        self._draw()

    def _focus_in(self, _evt=None):
        self._focused = True
        self._draw()

    def _focus_out(self, _evt=None):
        self._focused = False
        self._draw()

    def set_text(self, text):
        if text != self._text:
            self._text = text
            self._resize()
            self._draw()

    def set_kind(self, kind):
        if kind != self._kind:
            self._kind = kind
            self._draw()

    def set_enabled(self, enabled):
        enabled = bool(enabled)
        if enabled != self._enabled:
            self._enabled = enabled
            self._sync_cursor()
            self._draw()

    def set_bg(self, bg):
        self._bg = bg
        self.configure(bg=bg)
        self._draw()


class Pill(tk.Canvas):
    """胶囊状态标签：颜色 + 文字双重信号。"""

    def __init__(self, master, theme, fonts, scale, text, tone="neutral", bg=None):
        self._scale = scale
        self._theme = theme
        self._fonts = fonts
        tones = {
            "neutral": (theme["neutral_tint"], theme["neutral_text"]),
            "accent": (theme["accent_tint"], theme["accent_text"]),
            "success": (theme["success_tint"], theme["success_text"]),
            "warn": (theme["warn_tint"], theme["warn_text"]),
            "danger": (theme["danger_tint"], theme["danger_text"]),
        }
        fill, fg = tones.get(tone, tones["neutral"])
        f = fonts["caption"]
        w = f.measure(text) + self._s(16)
        h = self._s(22)
        super().__init__(
            master, width=w, height=h, bg=bg or master.cget("bg"),
            highlightthickness=0, bd=0,
        )
        _round_rect(self, 0, 0, w, h, h / 2, fill=fill, outline=fill)
        self.create_text(w / 2, h / 2, text=text, fill=fg, font=f, anchor="center")

    def _s(self, n):
        return max(1, int(round(n * self._scale)))


class Segmented(tk.Frame):
    """分段控件：单选，保留全部分组与选中态。"""

    def __init__(self, master, theme, fonts, scale, options, value, on_change, bg=None):
        self._scale = scale
        self._theme = theme
        self._fonts = fonts
        self._on_change = on_change
        self._buttons: dict[str, tk.Button] = {}
        self._value = value
        super().__init__(master, bg=theme["track"], padx=self._s(2), pady=self._s(2))
        for key, label in options:
            btn = tk.Button(
                self, text=label, command=lambda k=key: self._choose(k),
                relief="flat", bd=0, highlightthickness=0, cursor="hand2",
                font=fonts["footnote_bold"], padx=self._s(10), pady=self._s(5),
                takefocus=1,
            )
            btn.bind("<Return>", lambda _e, k=key: self._choose(k))
            btn.bind("<space>", lambda _e, k=key: self._choose(k))
            btn.pack(side="left")
            self._buttons[key] = btn
        self._paint()

    def _s(self, n):
        return max(1, int(round(n * self._scale)))

    def _paint(self):
        t = self._theme
        for key, btn in self._buttons.items():
            selected = key == self._value
            btn.configure(
                bg=t["selected"] if selected else t["track"],
                fg=t["label"] if selected else t["label2"],
                activebackground=t["selected"] if selected else t["fill"],
                activeforeground=t["label"],
                disabledforeground=t["label3"],
            )

    def _choose(self, key):
        if key == self._value:
            return
        self._value = key
        self._paint()
        if self._on_change:
            self._on_change(key)

    def set_value(self, value):
        self._value = value
        self._paint()

    def get(self):
        return self._value


class SearchField(tk.Frame):
    """带搜索图标、占位文字、清除按钮的搜索框。"""

    def __init__(self, master, theme, fonts, scale, placeholder, on_change, bg=None, chars=31):
        self._scale = scale
        self._theme = theme
        self._fonts = fonts
        self._placeholder = placeholder
        self._showing = False
        self._guard = False
        self._on_change = on_change
        self._debounce = None
        super().__init__(
            master, bg=theme["field"], highlightthickness=1,
            highlightbackground=theme["field"], highlightcolor=theme["accent"],
        )
        self._icon = tk.Canvas(self, width=self._s(18), height=self._s(18), bg=theme["field"], highlightthickness=0, bd=0)
        self._icon.pack(side="left", padx=(self._s(10), self._s(4)), pady=self._s(7))
        self._draw_icon()
        self.var = tk.StringVar()
        self.entry = tk.Entry(
            self, textvariable=self.var, relief="flat", bd=0, highlightthickness=0,
            bg=theme["field"], fg=theme["label"], insertbackground=theme["label"],
            font=fonts["body"], selectbackground=theme["accent"], selectforeground=theme["white"],
            width=max(chars, int(fonts["body"].measure(placeholder) / max(1, fonts["body"].measure("0"))) + 4),
        )
        self.entry.pack(side="left", fill="x", expand=True, pady=self._s(7))
        self._clear = tk.Label(
            self, text="✕", bg=theme["field"], fg=theme["label2"], font=fonts["caption"],
            cursor="hand2", padx=self._s(8),
        )
        self._clear.bind("<Button-1>", lambda _e: self.clear())
        self.var.trace_add("write", self._on_var)
        self.entry.bind("<FocusIn>", self._focus_in)
        self.entry.bind("<FocusOut>", self._focus_out)
        self.entry.bind("<Escape>", lambda _e: self.clear())
        self._icon.bind("<Button-1>", lambda _e: self.entry.focus_set())
        self._set_placeholder()

    def _s(self, n):
        return max(1, int(round(n * self._scale)))

    def _draw_icon(self):
        t = self._theme
        s = self._scale
        self._icon.delete("all")
        self._icon.create_oval(3 * s, 3 * s, 12 * s, 12 * s, outline=t["label2"], width=max(1, int(1.6 * s)))
        self._icon.create_line(11 * s, 11 * s, 15 * s, 15 * s, fill=t["label2"], width=max(1, int(1.6 * s)), capstyle="round")

    def _set_placeholder(self):
        self._guard = True
        self.var.set(self._placeholder)
        self._guard = False
        self._showing = True
        self.entry.configure(fg=self._theme["placeholder"])
        self._clear.pack_forget()

    def _focus_in(self, _evt=None):
        if self._showing:
            self._guard = True
            self.var.set("")
            self._guard = False
            self._showing = False
            self.entry.configure(fg=self._theme["label"])

    def _focus_out(self, _evt=None):
        if not self.var.get().strip():
            self._set_placeholder()

    def _on_var(self, *_args):
        if self._guard:
            return
        self._showing = False
        if self.var.get():
            if not self._clear.winfo_ismapped():
                self._clear.pack(side="right")
        else:
            self._clear.pack_forget()
        self._schedule_change()

    def _schedule_change(self):
        if self._debounce:
            try:
                self.after_cancel(self._debounce)
            except tk.TclError:
                pass
        self._debounce = self.after(160, self._emit_change)

    def _emit_change(self):
        self._debounce = None
        if self._on_change:
            self._on_change(self.get())

    def get(self) -> str:
        return "" if self._showing else self.var.get().strip()

    def set(self, text: str, notify: bool = False):
        text = str(text or "")
        if text:
            self._guard = True
            self._showing = False
            self.var.set(text)
            self._guard = False
            self.entry.configure(fg=self._theme["label"], bg=self._theme["field"])
            self._clear.pack(side="right")
        else:
            if self.focus_get() == self.entry:
                self._guard = True
                self._showing = False
                self.var.set("")
                self._guard = False
                self.entry.configure(fg=self._theme["label"])
            else:
                self._set_placeholder()
        if notify and self._on_change:
            self._on_change(self.get())

    def clear(self):
        self.set("", notify=True)
        self.entry.focus_set()

    def set_placeholder(self, placeholder: str):
        self._placeholder = placeholder
        if self._showing:
            self._set_placeholder()


class ProgressBar(tk.Canvas):
    def __init__(self, master, theme, scale, height=6):
        self._scale = scale
        self._theme = theme
        self._h = self._s(height)
        super().__init__(master, height=self._h, bg=theme["cell"], highlightthickness=0, bd=0)
        self._fraction = None
        self._anim = False
        self._offset = 0
        self._anim_id = None
        self.bind("<Configure>", lambda _e: self._draw())

    def _s(self, n):
        return max(1, int(round(n * self._scale)))

    def set_progress(self, done, total):
        self._anim = False
        if self._anim_id:
            self.after_cancel(self._anim_id)
            self._anim_id = None
        try:
            self._fraction = max(0.0, min(1.0, float(done) / float(total))) if total else None
        except (TypeError, ValueError):
            self._fraction = None
        self._draw()

    def set_indeterminate(self, active=True):
        if active == self._anim:
            return
        self._anim = active
        self._fraction = None
        if active:
            self._tick()
        else:
            if self._anim_id:
                self.after_cancel(self._anim_id)
                self._anim_id = None
            self._draw()

    def _tick(self):
        if not self._anim:
            return
        self._offset = (self._offset + 8) % 100
        self._draw()
        self._anim_id = self.after(80, self._tick)

    def _draw(self):
        self.delete("all")
        w = max(1, self.winfo_width())
        h = self._h
        t = self._theme
        _round_rect(self, 0, 1, w, h, (h - 2) / 2, fill=t["fill"], outline=t["fill"])
        if self._anim:
            seg = max(30, int(w * 0.28))
            x = int((w + seg) * (self._offset / 100.0)) - seg
            x1, x2 = max(0, x), min(w, x + seg)
            if x2 > x1:
                _round_rect(self, x1, 1, x2, h, (h - 2) / 2, fill=t["accent"], outline=t["accent"])
        elif self._fraction is not None and self._fraction > 0:
            x2 = max(h, int(w * self._fraction))
            _round_rect(self, 0, 1, min(w, x2), h, (h - 2) / 2, fill=t["accent"], outline=t["accent"])


class CheckRow(tk.Frame):
    def __init__(self, master, theme, fonts, scale, title, desc, checked=True, enabled=True, on_change=None):
        self._scale = scale
        self._theme = theme
        self._fonts = fonts
        self._checked = bool(checked)
        self._enabled = bool(enabled)
        self._on_change = on_change
        super().__init__(master, bg=theme["cell"], cursor="hand2" if enabled else "")
        self._box = tk.Canvas(self, width=self._s(20), height=self._s(20), bg=theme["cell"], highlightthickness=0, bd=0, takefocus=1 if enabled else 0)
        self._box.pack(side="left", anchor="n", padx=(0, self._s(10)), pady=(self._s(2), 0))
        text_wrap = self
        self._text = tk.Frame(text_wrap, bg=theme["cell"])
        self._text.pack(side="left", fill="x", expand=True)
        self._title = tk.Label(
            self._text, text=title, bg=theme["cell"],
            fg=theme["label"] if enabled else theme["label3"],
            font=fonts["body_bold"], anchor="w", justify="left",
        )
        self._title.pack(fill="x", anchor="w")
        self._desc = tk.Label(
            self._text, text=desc, bg=theme["cell"],
            fg=theme["label2"] if enabled else theme["label3"],
            font=fonts["footnote"], anchor="w", justify="left",
            wraplength=self._s(410),
        )
        self._desc.pack(fill="x", anchor="w", pady=(self._s(2), 0))
        for w in (self, self._box, self._title, self._desc, self._text):
            w.bind("<Button-1>", self._toggle)
        self._box.bind("<space>", self._key)
        self._box.bind("<Return>", self._key)
        self.bind("<Configure>", self._on_resize)
        self._draw()

    def _s(self, n):
        return max(1, int(round(n * self._scale)))

    def _on_resize(self, evt):
        wrap = max(self._s(220), int(evt.width) - self._s(36))
        if self._desc.cget("wraplength") != wrap:
            self._desc.configure(wraplength=wrap)

    def _draw(self):
        t = self._theme
        self._box.delete("all")
        s = self._scale
        if self._checked and self._enabled:
            _round_rect(self._box, 2 * s, 2 * s, 18 * s, 18 * s, 5 * s, fill=t["accent_fill"], outline=t["accent_fill"])
            self._box.create_line(6 * s, 10 * s, 9 * s, 13 * s, 14.5 * s, 6.5 * s, fill=t["white"], width=max(2, int(2 * s)), capstyle="round", joinstyle="round")
        else:
            fill = t["field"] if self._enabled else t["cell"]
            outline = t["separator"] if self._enabled else t["separator"]
            _round_rect(self._box, 2 * s, 2 * s, 18 * s, 18 * s, 5 * s, fill=fill, outline=outline, width=max(1, int(1.2 * s)))

    def _toggle(self, _evt=None):
        if not self._enabled:
            return
        self._checked = not self._checked
        self._draw()
        if self._on_change:
            self._on_change(self._checked)

    def _key(self, _evt=None):
        self._toggle()
        return "break"

    def get(self):
        return self._checked

    def set(self, value):
        self._checked = bool(value)
        self._draw()

    def set_enabled(self, enabled):
        self._enabled = bool(enabled)
        self.configure(cursor="hand2" if enabled else "")
        self._title.configure(fg=self._theme["label"] if enabled else self._theme["label3"])
        self._desc.configure(fg=self._theme["label2"] if enabled else self._theme["label3"])
        self._draw()


class ScrollList(tk.Frame):
    """Canvas + 内部 Frame 的纵向列表，支持滚轮与滚动条。"""

    def __init__(self, master, theme, scale):
        self._scale = scale
        self._theme = theme
        super().__init__(master, bg=theme["bg"])
        self.canvas = tk.Canvas(self, bg=theme["bg"], highlightthickness=0, bd=0)
        self._sb = tk.Canvas(self, width=self._s(10), bg=theme["bg"], highlightthickness=0, bd=0)
        self._sb.bind("<Configure>", lambda _e: self._draw_thumb())
        self._sb.bind("<Button-1>", self._sb_press)
        self._sb.bind("<B1-Motion>", self._sb_drag)
        self._sb.bind("<ButtonRelease-1>", lambda _e: setattr(self, "_sb_grab", 0))
        self._first = 0.0
        self._last = 1.0
        self._sb_grab = 0
        self.canvas.configure(yscrollcommand=self._on_scroll)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.inner = tk.Frame(self.canvas, bg=theme["bg"])
        self._win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", self._on_inner)
        self.canvas.bind("<Configure>", self._on_canvas)
        self.canvas.bind("<Enter>", self._bind_wheel)
        self.canvas.bind("<Leave>", self._unbind_wheel)
        self.inner.bind("<Enter>", self._bind_wheel)
        self._wrap_labels: list[tuple[tk.Label, int]] = []
        self._sb_visible = False

    def _s(self, n):
        return max(1, int(round(n * self._scale)))

    def _on_inner(self, _evt=None):
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_canvas(self, evt):
        self.canvas.itemconfigure(self._win, width=evt.width)
        inner_w = max(1, evt.width - self._s(18))
        for label, inset in self._wrap_labels:
            try:
                label.configure(wraplength=max(self._s(120), inner_w - self._s(inset)))
            except tk.TclError:
                pass

    def _draw_thumb(self):
        self._sb.delete("all")
        if self._last - self._first >= 0.999:
            return
        h = max(1, self._sb.winfo_height())
        self._thumb_h = max(self._s(28), int((self._last - self._first) * h))
        y1 = int(self._first * max(0, h - self._thumb_h))
        self._thumb_y = y1
        w = max(1, self._sb.winfo_width())
        pad = max(1, int(1.5 * self._scale))
        _round_rect(self._sb, pad, y1, w - pad, y1 + self._thumb_h, (w - 2 * pad) / 2,
                    fill=self._theme["label3"] if self._sb_grab else self._theme["separator"], outline="")

    def _sb_press(self, evt):
        h = max(1, self._sb.winfo_height())
        y = self._thumb_y if self._last - self._first < 0.999 else 0
        th = getattr(self, "_thumb_h", self._s(28))
        if y <= evt.y <= y + th:
            self._sb_grab = evt.y - y
        else:
            self._sb_grab = th / 2
            self._sb_grab_moved = True
            self.canvas.yview_moveto(max(0.0, min(1.0, (evt.y - th / 2) / max(1, h - th))))
        self._draw_thumb()

    def _sb_drag(self, evt):
        h = max(1, self._sb.winfo_height())
        th = getattr(self, "_thumb_h", self._s(28))
        top = evt.y - self._sb_grab
        self.canvas.yview_moveto(max(0.0, min(1.0, top / max(1, h - th))))
        self._draw_thumb()

    def _on_scroll(self, first, last):
        self._first = float(first)
        self._last = float(last)
        self._draw_thumb()
        try:
            need = float(first) > 0.0 or float(last) < 1.0
        except ValueError:
            need = False
        if need and not self._sb_visible:
            self._sb.pack(side="right", fill="y", padx=(self._s(4), 0))
            self._sb_visible = True
        elif not need and self._sb_visible:
            self._sb.pack_forget()
            self._sb_visible = False

    def _bind_wheel(self, _evt=None):
        self.canvas.bind_all("<MouseWheel>", self._wheel)
        self.canvas.bind_all("<Button-4>", lambda _e: self.canvas.yview_scroll(-3, "units"))
        self.canvas.bind_all("<Button-5>", lambda _e: self.canvas.yview_scroll(3, "units"))

    def _unbind_wheel(self, _evt=None):
        self.canvas.unbind_all("<MouseWheel>")
        self.canvas.unbind_all("<Button-4>")
        self.canvas.unbind_all("<Button-5>")

    def _wheel(self, evt):
        step = -1 if evt.delta > 0 else 1
        if evt.delta == 0:
            return
        self.canvas.yview_scroll(step * max(1, abs(evt.delta) // 120) * 3, "units")

    def clear(self):
        for child in self.inner.winfo_children():
            child.destroy()
        self._wrap_labels = []

    def add_wrap(self, label, inset=44):
        self._wrap_labels.append((label, inset))

    def reset_scroll(self):
        self.canvas.yview_moveto(0)

    def apply_wrap(self):
        width = max(1, self.canvas.winfo_width() - self._s(18))
        for label, inset in self._wrap_labels:
            try:
                label.configure(wraplength=max(self._s(120), width - self._s(inset)))
            except tk.TclError:
                pass


# ================================================================== 弹窗
class Sheet(tk.Toplevel):
    """模态 sheet：一次只处理一个短任务，Esc / 取消 关闭。"""

    def __init__(self, app: "App", title: str, width: int = 520):
        super().__init__(app)
        self.app = app
        self._s = app.px
        self.title(title)
        self.configure(bg=app.theme["cell"])
        self.transient(app)
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", self.cancel)
        self.bind("<Escape>", lambda _e: self.cancel())
        self.body = tk.Frame(self, bg=app.theme["cell"], padx=self._s(24), pady=self._s(20))
        self.body.pack(fill="both", expand=True)
        self._width = self._s(width)
        self.withdraw()

    def show(self):
        self.update_idletasks()
        w = max(self._width, self.winfo_reqwidth())
        h = self.winfo_reqheight()
        app = self.app
        x = app.winfo_rootx() + max(0, (app.winfo_width() - w) // 2)
        y = app.winfo_rooty() + max(0, (app.winfo_height() - h) // 2 - self._s(40))
        self.geometry(f"+{x}+{y}")
        self.deiconify()
        app._modal = self
        try:
            self.grab_set()
        except tk.TclError:
            pass
        self.focus_set()

    def close(self):
        try:
            self.grab_release()
        except tk.TclError:
            pass
        if self.app._modal is self:
            self.app._modal = None
        self.destroy()

    def cancel(self):
        self.close()


class ConfirmSheet(Sheet):
    def __init__(self, app, title, message, confirm_label, on_confirm, destructive=True):
        super().__init__(app, title, width=460)
        t = app.theme
        f = app.fonts
        tk.Label(self.body, text=title, bg=t["cell"], fg=t["label"], font=f["headline"], anchor="w").pack(fill="x")
        tk.Label(
            self.body, text=message, bg=t["cell"], fg=t["label2"], font=f["body"],
            anchor="w", justify="left", wraplength=self._s(400),
        ).pack(fill="x", pady=(self._s(10), self._s(18)))
        row = tk.Frame(self.body, bg=t["cell"])
        row.pack(fill="x")
        Btn(row, t, f, app.scale, confirm_label, self._ok, kind="destructive" if destructive else "prominent").pack(side="left", padx=(0, self._s(8)))
        Btn(row, t, f, app.scale, "取消", self.close, kind="plain").pack(side="left")
        self._on_confirm = on_confirm
        self.show()
        self.focus_set()
        self.bind("<Return>", lambda _e: self._ok())

    def _ok(self):
        cb = self._on_confirm
        self.close()
        if cb:
            cb()


class ApplySheet(Sheet):
    OPTIONS = [
        ("tags", "写入音乐标签", "曲名、歌手、专辑、年份、曲序，并嵌入封面与歌词"),
        ("move", "移动并归档", "整理为「歌手 / 年份 - 专辑 / 曲序 曲名」"),
        ("lyric", "外置歌词", "在歌曲旁写入同名 .lrc 文件"),
        ("cover", "专辑封面", "保存 cover.jpg 与 folder.jpg"),
        ("cleanEmpty", "清理空目录", "删除整理后留下的空文件夹"),
        ("matchedOnly", "仅处理已匹配", "跳过「需人工确认」的曲目"),
    ]

    def __init__(self, app, plan_summary, backend, can_write_tags, on_submit):
        super().__init__(app, "执行音乐整理", width=560)
        t = app.theme
        f = app.fonts
        self._s = app.px
        counts = plan_summary["counts"]
        head = tk.Frame(self.body, bg=t["cell"])
        head.pack(fill="x")
        left = tk.Frame(head, bg=t["cell"])
        left.pack(side="left", fill="x", expand=True)
        tk.Label(left, text="执行音乐整理", bg=t["cell"], fg=t["label"], font=f["title3"], anchor="w").pack(fill="x")
        summary = (
            f"整理计划共 {ge.fmt_count(plan_summary['total'])} 条：移动改名 {ge.fmt_count(counts['move'])}、"
            f"写入标签 {ge.fmt_count(counts['tags'])}、外置歌词 {ge.fmt_count(counts['lyric'])}、"
            f"专辑封面 {ge.fmt_count(counts['cover'])}、跳过 {ge.fmt_count(counts['skip'])}。"
        )
        tk.Label(left, text=summary, bg=t["cell"], fg=t["label2"], font=f["footnote"], anchor="w", justify="left", wraplength=self._s(460)).pack(fill="x", pady=(self._s(3), 0))
        self._rows: dict[str, CheckRow] = {}
        opts_frame = tk.Frame(self.body, bg=t["cell"])
        opts_frame.pack(fill="x", pady=(self._s(14), self._s(6)))
        for i, (key, title, desc) in enumerate(self.OPTIONS):
            if key == "tags" and backend == "openlist" and can_write_tags:
                desc = "曲名、歌手、专辑、年份、曲序（云端会下载音频再回传，耗流量）"
            checked = key != "matchedOnly" and not (key == "tags" and not can_write_tags)
            row = CheckRow(opts_frame, t, f, app.scale, title, desc, checked=checked, enabled=not (key == "tags" and not can_write_tags))
            row.pack(fill="x", pady=(self._s(8), 0) if i else 0)
            self._rows[key] = row
        note_text = (
            "远程音乐走 OpenList：移动、歌词与封面在服务端完成；取消勾选「写入音乐标签」可避免下载音频再回传。"
            if backend == "openlist"
            else "执行后会直接修改音乐文件与目录。移动、歌词、封面与标签可在完成后用「撤销上次整理」恢复；请先确认整理计划再执行。"
        )
        note = tk.Frame(self.body, bg=t["fill"])
        note.pack(fill="x", pady=(self._s(10), self._s(14)))
        tk.Label(note, text=note_text, bg=t["fill"], fg=t["label2"], font=f["footnote"], anchor="w", justify="left", wraplength=self._s(440)).pack(fill="x", padx=self._s(12), pady=self._s(10))
        self._error = tk.Label(self.body, text="", bg=t["cell"], fg=t["danger_text"], font=f["footnote"], anchor="w", justify="left", wraplength=self._s(480))
        self._error.pack(fill="x")
        actions = tk.Frame(self.body, bg=t["cell"])
        actions.pack(fill="x", pady=(self._s(8), 0))
        self._submit_btn = Btn(actions, t, f, app.scale, "开始整理", self._submit, kind="prominent")
        self._submit_btn.pack(side="left", padx=(0, self._s(8)))
        Btn(actions, t, f, app.scale, "取消", self.close, kind="plain").pack(side="left")
        self._on_submit = on_submit
        self.show()
        self.bind("<Return>", lambda _e: self._submit())

    def _submit(self):
        opts = {key: row.get() for key, row in self._rows.items()}
        if not (opts["tags"] or opts["move"] or opts["lyric"] or opts["cover"]):
            self._error.configure(text="至少选择一项整理动作（写入标签、移动归档、外置歌词或专辑封面）。")
            return
        self._error.configure(text="")
        cb = self._on_submit
        self.close()
        if cb:
            cb(opts)


# ================================================================== 主窗口
class App(tk.Tk):
    def __init__(self, paths: ge.GuiPaths | None = None):
        super().__init__()
        self.title("音乐库整理")
        self._apply_window_icon()
        self.paths = paths or ge.GuiPaths()
        self.paths.ensure()
        try:
            fp = float(self.winfo_fpixels("1i"))
        except tk.TclError:
            fp = 96.0
        self.scale = max(1.0, min(2.5, fp / 96.0))

        family = self._pick_family([
            "SF Pro Text", "Segoe UI Variable Text", "Segoe UI", "PingFang SC",
            "Microsoft YaHei UI", "Helvetica Neue", "Noto Sans CJK SC", "DejaVu Sans",
        ])
        mono = self._pick_family([
            "SF Mono", "Cascadia Mono", "Consolas", "Menlo", "DejaVu Sans Mono",
        ])
        self.fonts = self._make_fonts(family, mono)

        self.dark = _detect_dark()
        self.theme = dict(DARK if self.dark else LIGHT)

        self.config_data = ge.load_config(self.paths)
        self.state_data = None
        self.plan_ops = None
        self.last_log = None
        self._reload_data()
        self.job: ge.CliJob | None = None
        self.job_log_visible = False

        self.ui = {
            "mode": "records",
            "status": "all",
            "plan_filter": "all",
            "query": "",
            "plan_query": "",
            "page": ge.PAGE_SIZE,
            "plan_page": ge.PAGE_SIZE,
            "config_open": not bool(self.config_data.get("root")),
            "setup_source": self.config_data.get("backend", "local"),
        }
        self._modal: Sheet | None = None
        self._toast_label: tk.Label | None = None
        self._toast_id = None
        self._queue: queue.Queue = queue.Queue()
        self._worker: threading.Thread | None = None
        self._theme_watch_id = None
        self._after_ids: list[str] = []

        self.geometry("1180x820")
        self.minsize(self.px(920), self.px(640))
        self._build()
        self.after(100, self._poll)
        self._schedule_theme_watch()

    def _reload_data(self):
        raw = ge.read_state(self.paths)
        self.state_data = ge.augment_state(raw)
        ops = ge.read_plan(self.paths)
        backend = raw.get("backend", "local") if raw else self.config_data.get("backend", "local")
        root = raw.get("root", "") if raw else self.config_data.get("root", "")
        self.plan_ops = (
            [ge.normalize_plan_op(op, backend, root) for op in ops] if ops is not None else None
        )
        self.last_log = ge.latest_log(self.paths)

    # ------------------------------------------------------------ 缩放/字体
    def px(self, n) -> int:
        return max(1, int(round(n * self.scale)))

    def _apply_window_icon(self):
        """使用红色音符窗口图标（iconfont SVG 资源）。"""
        try:
            png = _asset_file("logo.png")
            if png:
                self._icon_photo = tk.PhotoImage(file=png)
                self.iconphoto(True, self._icon_photo)
            if sys.platform == "win32":
                ico = _asset_file("logo.ico")
                if ico:
                    self.iconbitmap(default=ico)
        except tk.TclError:
            pass

    def _pick_family(self, candidates) -> str:
        try:
            families = set(tkfont.families(self))
        except tk.TclError:
            families = set()
        for name in candidates:
            if name in families:
                return name
        return candidates[-1]

    def _make_fonts(self, family, mono):
        def F(px_size, weight="normal", fam=None):
            return tkfont.Font(family=fam or family, size=-max(1, int(round(px_size * self.scale))), weight=weight)

        return {
            "title": F(26, "bold"),
            "title3": F(20, "bold"),
            "headline": F(16, "bold"),
            "section": F(15, "bold"),
            "body": F(13),
            "body_bold": F(13, "bold"),
            "btn": F(13, "bold"),
            "footnote": F(12),
            "footnote_bold": F(12, "bold"),
            "caption": F(11),
            "caption_bold": F(11, "bold"),
            "stat": F(24, "bold"),
            "mono": F(11, "normal", mono),
        }

    # ------------------------------------------------------------ 构建界面
    def _build(self):
        t = self.theme
        f = self.fonts
        p = self.px
        for child in self.winfo_children():
            if isinstance(child, tk.Toplevel):
                continue
            child.destroy()
        self.configure(bg=t["bg"])
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)

        outer = tk.Frame(self, bg=t["bg"], padx=p(24), pady=p(16))
        outer.grid(row=0, column=0, sticky="nsew")
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(2, weight=1)

        # ---- 标题 ----
        header = tk.Frame(outer, bg=t["bg"])
        header.grid(row=0, column=0, sticky="ew", pady=(0, p(12)))
        tk.Label(header, text="音乐库整理", bg=t["bg"], fg=t["label"], font=f["title"], anchor="w").pack(fill="x")
        tk.Label(
            header, text="扫描音乐目录、联网识别曲目信息，再写标签、按歌手与专辑归档、补齐歌词与封面。",
            bg=t["bg"], fg=t["label2"], font=f["footnote"], anchor="w",
        ).pack(fill="x", pady=(p(2), 0))

        # ---- 设置卡片 ----
        self.setup_holder = tk.Frame(outer, bg=t["bg"])
        self.setup_holder.grid(row=1, column=0, sticky="ew", pady=(0, p(12)))
        self.setup_holder.grid_remove()
        self._build_setup()

        # ---- 主内容 ----
        self.content = tk.Frame(outer, bg=t["bg"])
        self.content.grid(row=2, column=0, sticky="nsew")
        self.content.columnconfigure(0, weight=1)
        self.content.rowconfigure(5, weight=1)

        self._build_actions()
        self._build_job()
        self.stats_holder = tk.Frame(self.content, bg=t["bg"])
        self.stats_holder.grid(row=2, column=0, sticky="ew", pady=(0, p(12)))
        self._build_controls()
        self.note_label = tk.Label(self.content, text="", bg=t["bg"], fg=t["label2"], font=f["footnote"], anchor="w")
        self.note_label.grid(row=4, column=0, sticky="ew", padx=p(4), pady=(0, p(6)))
        self.list_view = ScrollList(self.content, t, self.scale)
        self.list_view.grid(row=5, column=0, sticky="nsew")
        self.more_holder = tk.Frame(self.content, bg=t["bg"])
        self.more_holder.grid(row=6, column=0, sticky="ew", pady=(p(8), 0))
        self.more_btn = Btn(self.more_holder, t, f, self.scale, "加载更多", self._on_more, kind="tinted")
        self.more_btn.pack()

        self._fill_setup_form()
        self._refresh(rebuild_list=True)

    def _build_setup(self):
        t = self.theme
        f = self.fonts
        p = self.px
        card = tk.Frame(
            self.setup_holder, bg=t["cell"], padx=p(20), pady=p(18),
            highlightbackground=t["separator"], highlightthickness=1,
        )
        card.pack(fill="x")
        self.setup_title = tk.Label(card, text="设置音乐目录", bg=t["cell"], fg=t["label"], font=f["headline"], anchor="w")
        self.setup_title.pack(fill="x")
        desc = (
            "选择本地音乐目录，或通过 OpenList 整理云盘（如夸克网盘）里的音乐。"
            "图形界面与命令行共用同一套状态文件流水线，识别后先生成计划、确认再执行。"
        )
        tk.Label(card, text=desc, bg=t["cell"], fg=t["label2"], font=f["footnote"], anchor="w", justify="left", wraplength=p(920)).pack(fill="x", pady=(p(4), p(12)))

        src_row = tk.Frame(card, bg=t["cell"])
        src_row.pack(fill="x", pady=(0, p(12)))
        tk.Label(src_row, text="数据源", bg=t["cell"], fg=t["label2"], font=f["footnote"]).pack(side="left", padx=(0, p(10)))
        self.setup_source_seg = Segmented(
            src_row, t, f, self.scale,
            [("local", "本地目录"), ("openlist", "OpenList 云盘")],
            self.ui["setup_source"], self._on_setup_source,
        )
        self.setup_source_seg.pack(side="left")

        self.setup_vars = {
            "root": tk.StringVar(),
            "openlist": tk.StringVar(),
            "token_file": tk.StringVar(),
            "token": tk.StringVar(),
            "proxy": tk.StringVar(),
        }

        root_field = tk.Frame(card, bg=t["cell"])
        root_field.pack(fill="x", pady=(0, p(10)))
        self.setup_root_field = root_field
        self.setup_root_label = tk.Label(root_field, text="音乐目录", bg=t["cell"], fg=t["label2"], font=f["footnote"], anchor="w")
        self.setup_root_label.pack(fill="x", pady=(0, p(4)))
        root_row = tk.Frame(root_field, bg=t["cell"])
        root_row.pack(fill="x")
        self.root_entry = tk.Entry(
            root_row, textvariable=self.setup_vars["root"], relief="flat", bd=0, highlightthickness=1,
            highlightbackground=t["separator"], highlightcolor=t["accent"], bg=t["field"], fg=t["label"],
            insertbackground=t["label"], font=f["body"],
        )
        self.root_entry.pack(side="left", fill="x", expand=True, ipady=p(7), padx=(0, p(8)))
        self.browse_btn = Btn(root_row, t, f, self.scale, "浏览目录", self._browse_local, kind="tinted")
        self.browse_btn.pack(side="left")
        self.root_hint = tk.Label(root_field, text="", bg=t["cell"], fg=t["label2"], font=f["caption"], anchor="w")
        self.root_hint.pack(fill="x", pady=(p(4), 0))

        self.openlist_box = tk.Frame(card, bg=t["cell"])
        self.openlist_box.pack(fill="x")
        self.openlist_box.columnconfigure(0, weight=1)
        self.openlist_box.columnconfigure(1, weight=1)
        self._setup_field(self.openlist_box, 0, 0, "OpenList 地址", self.setup_vars["openlist"], "如 http://127.0.0.1:15244", span=2)
        self._setup_field(self.openlist_box, 1, 0, "令牌文件（可选）", self.setup_vars["token_file"], "保存 OpenList 令牌的本地文件路径")
        self._setup_field(self.openlist_box, 1, 1, "API 令牌（可选）", self.setup_vars["token"], "也可留空使用令牌文件或环境变量", show="•")

        proxy_box = tk.Frame(card, bg=t["cell"])
        proxy_box.pack(fill="x", pady=(p(10), 0))
        self.setup_proxy_box = proxy_box
        proxy_row = tk.Frame(proxy_box, bg=t["cell"])
        proxy_row.pack(fill="x")
        tk.Label(proxy_row, text="HTTP 代理（可选）", bg=t["cell"], fg=t["label2"], font=f["footnote"], anchor="w").pack(fill="x", pady=(0, p(4)))
        self.proxy_entry = tk.Entry(
            proxy_row, textvariable=self.setup_vars["proxy"], relief="flat", bd=0, highlightthickness=1,
            highlightbackground=t["separator"], highlightcolor=t["accent"], bg=t["field"], fg=t["label"],
            insertbackground=t["label"], font=f["body"],
        )
        self.proxy_entry.pack(fill="x", ipady=p(7))
        tk.Label(proxy_box, text="访问 QQ 音乐 / 酷狗 / 网易云音源时使用，留空则直连。", bg=t["cell"], fg=t["label2"], font=f["caption"], anchor="w").pack(fill="x", pady=(p(4), 0))

        self.setup_error = tk.Label(card, text="", bg=t["cell"], fg=t["danger_text"], font=f["footnote"], anchor="w", justify="left", wraplength=p(900))
        self.setup_error.pack(fill="x", pady=(p(6), 0))

        actions = tk.Frame(card, bg=t["cell"])
        actions.pack(fill="x", pady=(p(10), 0))
        Btn(actions, t, f, self.scale, "保存设置", self._save_setup, kind="prominent").pack(side="left", padx=(0, p(8)))
        self.setup_cancel_btn = Btn(actions, t, f, self.scale, "取消", self._cancel_setup, kind="plain")
        self.setup_cancel_btn.pack(side="left")
        # 首次创建后显式刷新输入框底色，避免 Windows 首帧按系统白底绘制。
        self.root_entry.configure(bg=t["field"])
        self.proxy_entry.configure(bg=t["field"])
        for box in self.openlist_box.winfo_children():
            for child in box.winfo_children():
                if isinstance(child, tk.Entry):
                    child.configure(bg=t["field"])

    def _setup_field(self, parent, row, col, label, var, placeholder, span=1, show=None):
        t = self.theme
        f = self.fonts
        p = self.px
        box = tk.Frame(parent, bg=t["cell"])
        box.grid(row=row, column=col, columnspan=span, sticky="ew", padx=(0, p(10)) if not span or col == 0 else (0, 0), pady=(p(10), 0))
        tk.Label(box, text=label, bg=t["cell"], fg=t["label2"], font=f["footnote"], anchor="w").pack(fill="x", pady=(0, p(4)))
        entry = tk.Entry(
            box, textvariable=var, relief="flat", bd=0, highlightthickness=1,
            highlightbackground=t["separator"], highlightcolor=t["accent"], bg=t["field"], fg=t["label"],
            insertbackground=t["label"], font=f["body"], show=show,
        )
        entry.pack(fill="x", ipady=p(7))
        if placeholder:
            tk.Label(box, text=placeholder, bg=t["cell"], fg=t["label2"], font=f["caption"], anchor="w").pack(fill="x", pady=(p(4), 0))

    def _build_actions(self):
        t = self.theme
        f = self.fonts
        p = self.px
        bar = tk.Frame(self.content, bg=t["bg"])
        bar.grid(row=0, column=0, sticky="ew", pady=(0, p(12)))
        self.actions_bar = bar
        self.act: dict[str, Btn] = {}
        specs = [
            ("scan", "开始扫描", self._on_scan, "prominent"),
            ("identify", "开始识别", lambda: self._start_job("identify", "识别元数据"), "tinted"),
            ("retry", "重试未命中", lambda: self._start_job("identify", "重试未命中", {"retry": True}), "plain"),
            ("plan", "生成整理计划", lambda: self._start_job("plan", "生成整理计划"), "tinted"),
            ("apply", "执行整理", self._open_apply, "prominent"),
            ("undo", "撤销上次整理", self._on_undo, "plain"),
            ("settings", "设置", self._toggle_setup, "plain"),
        ]
        for key, text, cmd, kind in specs:
            self.act[key] = Btn(bar, t, f, self.scale, text, cmd, kind=kind)
        self.root_label = tk.Label(bar, text="", bg=t["bg"], fg=t["label2"], font=f["mono"], anchor="e")

    def _build_job(self):
        t = self.theme
        f = self.fonts
        p = self.px
        card = tk.Frame(self.content, bg=t["cell"], padx=p(18), pady=p(14), highlightbackground=t["separator"], highlightthickness=1)
        card.grid(row=1, column=0, sticky="ew", pady=(0, p(12)))
        card.grid_remove()
        self.job_card = card
        head = tk.Frame(card, bg=t["cell"])
        head.pack(fill="x")
        left = tk.Frame(head, bg=t["cell"])
        left.pack(side="left", fill="x", expand=True)
        self.job_title = tk.Label(left, text="", bg=t["cell"], fg=t["label"], font=f["headline"], anchor="w")
        self.job_title.pack(fill="x")
        self.job_sub = tk.Label(left, text="", bg=t["cell"], fg=t["label2"], font=f["caption"], anchor="w")
        self.job_sub.pack(fill="x", pady=(p(2), 0))
        self.cancel_btn = Btn(head, t, f, self.scale, "停止", self._on_cancel, kind="danger-tinted")
        self.cancel_btn.pack(side="right")
        self.progress = ProgressBar(card, t, self.scale)
        self.progress.pack(fill="x", pady=(p(10), p(6)))
        self.job_line = tk.Label(card, text="", bg=t["cell"], fg=t["label2"], font=f["footnote"], anchor="w", justify="left")
        self.job_line.pack(fill="x")
        self.job_log_toggle = tk.Label(card, text="任务日志 ▸", bg=t["cell"], fg=t["label2"], font=f["footnote"], cursor="hand2", anchor="w")
        self.job_log_toggle.pack(fill="x", pady=(p(6), 0))
        self.job_log_toggle.bind("<Button-1>", lambda _e: self._toggle_job_log())
        self.job_log_wrap = tk.Frame(card, bg=t["fill"])
        self.job_log_text = tk.Text(
            self.job_log_wrap, height=9, wrap="word", relief="flat", bd=0, highlightthickness=0,
            bg=t["log"], fg=t["label"], font=f["mono"], padx=p(10), pady=p(8),
            insertbackground=t["label"], state="disabled",
        )
        self.job_log_text.pack(fill="both", expand=True)

    def _build_controls(self):
        t = self.theme
        f = self.fonts
        p = self.px
        wrap = tk.Frame(self.content, bg=t["bg"])
        wrap.grid(row=3, column=0, sticky="ew", pady=(0, p(10)))
        wrap.columnconfigure(0, weight=1)
        self.controls_wrap = wrap

        row1 = tk.Frame(wrap, bg=t["bg"])
        row1.grid(row=0, column=0, sticky="ew", pady=(0, p(8)))
        row1.columnconfigure(0, weight=1)
        self.mode_seg = Segmented(
            row1, t, f, self.scale,
            [("records", "检测结果"), ("plan", "整理计划")],
            self.ui["mode"], self._on_mode_change,
        )
        self.mode_seg.grid(row=0, column=0, sticky="w")
        self.search_records = SearchField(
            row1, t, f, self.scale, "搜索曲名、歌手、专辑、路径或状态",
            self._on_search_records, chars=29,
        )
        self.search_records.grid(row=0, column=1, sticky="e")
        self.search_plan = SearchField(
            row1, t, f, self.scale, "搜索原路径、目标路径或说明",
            self._on_search_plan, chars=29,
        )
        self.search_plan.grid(row=0, column=1, sticky="e")
        self.search_plan.grid_remove()

        row2 = tk.Frame(wrap, bg=t["bg"])
        row2.grid(row=1, column=0, sticky="ew")
        self.status_seg = Segmented(
            row2, t, f, self.scale,
            [("all", "全部"), ("matched", "已匹配"), ("review", "需人工确认"),
             ("unmatched", "无匹配"), ("pending", "待识别"), ("error", "识别出错")],
            self.ui["status"], self._on_status_change,
        )
        self.status_seg.pack(side="left")
        self.plan_seg = Segmented(
            row2, t, f, self.scale,
            [("all", "全部动作"), ("move", "移动改名"), ("tags", "写入标签"),
             ("lyric", "外置歌词"), ("cover", "专辑封面"), ("skip", "跳过")],
            self.ui["plan_filter"], self._on_plan_filter_change,
        )
        self.plan_seg.pack(side="left")
        self.plan_seg.pack_forget()

    # ------------------------------------------------------------ 启动/主题
    def _schedule_theme_watch(self):
        try:
            self._theme_watch_id = self.after(4000, self._watch_theme)
        except tk.TclError:
            pass

    def _watch_theme(self):
        self._theme_watch_id = None
        try:
            if self._modal is None:
                dark = _detect_dark()
                if dark != self.dark:
                    self.dark = dark
                    self.theme = dict(DARK if dark else LIGHT)
                    self._rebuild_for_theme()
        finally:
            self._schedule_theme_watch()

    def _rebuild_for_theme(self):
        job = self.job
        log_visible = self.job_log_visible
        self._build()
        if self.ui.get("config_open"):
            self.after(30, self._repaint_setup_entries)
        if job:
            for line in job.lines:
                self._append_job_log(line)
            self._sync_job_view()
            if log_visible:
                self._toggle_job_log()

    # ------------------------------------------------------------ 设置表单
    def _fill_setup_form(self):
        cfg = self.config_data
        for key, var in self.setup_vars.items():
            cfg_key = {"token_file": "openlist_token_file"}.get(key, key)
            value = cfg.get(cfg_key, "") if key != "token" else cfg.get("openlist_token", "")
            var.set(str(value or ""))
        self.ui["setup_source"] = cfg.get("backend", "local")
        self.setup_source_seg.set_value(self.ui["setup_source"])
        self._apply_setup_source_ui()
        self.setup_error.configure(text="")

    def _apply_setup_source_ui(self):
        source = self.ui["setup_source"]
        t = self.theme
        if source == "openlist":
            self.openlist_box.pack(fill="x", before=self.setup_proxy_box)
            self.browse_btn.pack_forget()
            self.setup_root_label.configure(text="云盘目录（OpenList 路径）")
            self.root_hint.configure(text="如 /夸克网盘/音乐，或 WebDAV 盘符路径 Q:\\夸克网盘\\音乐；不要当本地目录读取。")
        else:
            self.openlist_box.pack_forget()
            if not self.browse_btn.winfo_ismapped():
                self.browse_btn.pack(side="left")
            self.setup_root_label.configure(text="音乐目录")
            self.root_hint.configure(text="本地目录或映射盘路径，例如 M:\\ 或 D:\\Music。")
        self.setup_title.configure(text="音乐设置" if self.config_data.get("root") else "设置音乐目录")
        self.setup_cancel_btn.pack_forget() if not self.config_data.get("root") else self.setup_cancel_btn.pack(side="left")
        self._sync_setup_visibility()

    def _on_setup_source(self, value):
        self.ui["setup_source"] = value
        self._apply_setup_source_ui()
        self.after(10, self._repaint_setup_entries)

    def _sync_setup_visibility(self):
        has_root = bool(self.config_data.get("root"))
        show = (not has_root) or self.ui["config_open"]
        if show:
            self.setup_holder.grid()
        else:
            self.setup_holder.grid_remove()
        if has_root:
            self.content.grid()
        else:
            self.content.grid_remove()

    def _browse_local(self):
        current = self.setup_vars["root"].get().strip()
        initial = current if current and os.path.isdir(current) else None
        chosen = filedialog.askdirectory(parent=self, title="选择音乐目录", initialdir=initial)
        if chosen:
            self.setup_vars["root"].set(os.path.normpath(chosen))

    def _save_setup(self):
        source = self.ui["setup_source"]
        payload = {
            "backend": source,
            "root": self.setup_vars["root"].get().strip(),
            "openlist": self.setup_vars["openlist"].get().strip(),
            "openlist_token_file": self.setup_vars["token_file"].get().strip(),
            "openlist_token": self.setup_vars["token"].get().strip(),
            "proxy": self.setup_vars["proxy"].get().strip(),
        }
        try:
            self.config_data = ge.save_config(self.paths, payload)
        except ValueError as exc:
            self.setup_error.configure(text=str(exc))
            return
        except OSError as exc:
            self.setup_error.configure(text=f"保存失败：{exc}")
            return
        self.ui["config_open"] = False
        self.setup_error.configure(text="")
        self._reload_data()
        self._refresh(rebuild_list=True)
        self._toast("音乐设置已保存")

    def _cancel_setup(self):
        if not self.config_data.get("root"):
            return
        self.ui["config_open"] = False
        self._fill_setup_form()
        self._refresh(rebuild_list=False)

    def _toggle_setup(self):
        self.ui["config_open"] = not self.ui["config_open"]
        if self.ui["config_open"]:
            self._fill_setup_form()
        self._refresh(rebuild_list=False)
        if self.ui["config_open"]:
            self.after(30, self._repaint_setup_entries)

    def _repaint_setup_entries(self):
        """窗口映射后重新应用输入框配色，规避 Windows 首帧白底问题。"""
        if not getattr(self, "setup_holder", None):
            return
        t = self.theme
        stack = list(self.setup_holder.winfo_children())
        while stack:
            w = stack.pop()
            stack.extend(w.winfo_children())
            if isinstance(w, tk.Entry):
                try:
                    w.configure(bg=t["field"], fg=t["label"], insertbackground=t["label"])
                except tk.TclError:
                    pass

    # ------------------------------------------------------------ 刷新界面
    def _refresh(self, rebuild_list=False):
        self._sync_setup_visibility()
        self._refresh_actions()
        self._refresh_stats()
        self._refresh_controls()
        self._sync_job_view()
        if rebuild_list:
            self._refresh_list(reset_scroll=True)

    def _plan_summary(self):
        if self.plan_ops is None:
            return None
        return ge.summarize_plan(self.plan_ops)

    def _refresh_actions(self):
        st = self.state_data
        plan_sum = self._plan_summary()
        running = bool(self.job and self.job.status == "running")
        counts = st.get("counts", {}) if st else {}
        pending = int(counts.get("pending", 0))
        retryable = int(counts.get("unmatched", 0)) + int(counts.get("review", 0)) + int(counts.get("error", 0))
        has_root = bool(self.config_data.get("root"))

        self.act["scan"].set_text("重新扫描" if st else "开始扫描")
        self.act["scan"].set_kind("tinted" if st else "prominent")

        identify = self.act["identify"]
        identify.set_text("已识别全部" if (st and pending == 0) else "开始识别")
        identify.set_kind("prominent" if (st and pending > 0) else "tinted")

        retry = self.act["retry"]
        retry.set_text(f"重试未命中（{ge.fmt_count(retryable)}）")

        plan_btn = self.act["plan"]
        plan_btn.set_text("重新生成计划" if plan_sum is not None else "生成整理计划")
        plan_btn.set_kind("prominent" if (st and pending == 0 and plan_sum is None) else "tinted")

        apply_btn = self.act["apply"]
        apply_btn.set_kind("prominent")

        visibility = {
            "scan": has_root,
            "identify": has_root and bool(st),
            "retry": has_root and bool(st) and retryable > 0 and pending == 0,
            "plan": has_root and bool(st),
            "apply": has_root and bool(plan_sum and plan_sum["executable"] > 0),
            "undo": has_root and bool(self.last_log),
            "settings": has_root,
        }
        enabled = {
            "scan": not running,
            "identify": not running and bool(st) and pending > 0,
            "retry": not running,
            "plan": not running and bool(st),
            "apply": not running,
            "undo": not running,
            "settings": not self.ui["config_open"] or not has_root,
        }
        # 重新按固定顺序布局，避免 pack_forget 后顺序漂移
        self.root_label.pack_forget()
        for btn in self.act.values():
            btn.pack_forget()
        if has_root:
            self.root_label.configure(text=str(self.config_data.get("root") or ""))
            self.root_label.pack(side="right")
        for key in ("scan", "identify", "retry", "plan", "apply", "undo", "settings"):
            btn = self.act[key]
            btn.set_enabled(enabled[key])
            if visibility[key]:
                btn.pack(side="left", padx=(0, self.px(8)))

    def _refresh_stats(self):
        t = self.theme
        f = self.fonts
        p = self.px
        for child in self.stats_holder.winfo_children():
            child.destroy()
        st = self.state_data
        if not st:
            self.stats_holder.grid_remove()
            return
        self.stats_holder.grid()
        counts = st.get("counts", {})
        cards = [
            (ge.fmt_count(st.get("total", 0)), f"音频文件 · {ge.fmt_bytes(st.get('size_bytes', 0))}", "label"),
            (ge.fmt_count(counts.get("matched", 0)), "已匹配", "success" if counts.get("matched") else "label"),
            (ge.fmt_count(counts.get("review", 0)), "需人工确认", "warn" if counts.get("review") else "label"),
            (ge.fmt_count(counts.get("unmatched", 0)), "无匹配", "danger" if counts.get("unmatched") else "label"),
            (ge.fmt_count(counts.get("pending", 0)), "待识别", "warn" if counts.get("pending") else "label"),
        ]
        if counts.get("error", 0) > 0:
            cards.append((ge.fmt_count(counts.get("error", 0)), "识别出错", "danger"))
        for col in range(6):
            self.stats_holder.columnconfigure(col, weight=1 if col < len(cards) else 0)
        for i, (value, label, tone) in enumerate(cards):
            card = tk.Frame(self.stats_holder, bg=t["cell"], padx=p(14), pady=p(12), highlightbackground=t["separator"], highlightthickness=1)
            card.grid(row=0, column=i, sticky="nsew", padx=(0, p(8)) if i < len(cards) - 1 else (0, 0))
            color = {
                "success": t["success_text"], "warn": t["warn_text"],
                "danger": t["danger_text"], "label": t["label"],
            }.get(tone, t["label"])
            tk.Label(card, text=value, bg=t["cell"], fg=color, font=f["stat"], anchor="w").pack(fill="x")
            tk.Label(card, text=label, bg=t["cell"], fg=t["label2"], font=f["footnote"], anchor="w").pack(fill="x", pady=(p(1), 0))

    def _refresh_controls(self):
        st = self.state_data
        has_root = bool(self.config_data.get("root"))
        plan_sum = self._plan_summary()
        mode = self.ui["mode"] if plan_sum is not None else "records"
        self.ui["mode"] = mode
        self.mode_seg.set_value(mode)
        self.status_seg.set_value(self.ui["status"])
        self.plan_seg.set_value(self.ui["plan_filter"])

        if has_root and st:
            self.controls_wrap.grid()
            self.mode_seg.grid()
        else:
            self.controls_wrap.grid_remove()
            return
        is_plan = mode == "plan"
        if is_plan:
            self.search_records.grid_remove()
            self.search_plan.grid()
        else:
            self.search_plan.grid_remove()
            self.search_records.grid()
        if is_plan and plan_sum is not None:
            self.status_seg.pack_forget()
            if not self.plan_seg.winfo_ismapped():
                self.plan_seg.pack(side="left")
        else:
            self.plan_seg.pack_forget()
            if not self.status_seg.winfo_ismapped():
                self.status_seg.pack(side="left")
        # 计划不存在时退回筛选控件但显示空态；恢复状态筛选
        if is_plan and plan_sum is None:
            self.plan_seg.pack_forget()
            if not self.status_seg.winfo_ismapped():
                self.status_seg.pack(side="left")

    # ------------------------------------------------------------ 列表渲染
    def _refresh_list(self, reset_scroll=False):
        t = self.theme
        f = self.fonts
        p = self.px
        lv = self.list_view
        lv.clear()
        has_root = bool(self.config_data.get("root"))
        st = self.state_data
        plan_sum = self._plan_summary()
        mode = self.ui["mode"] if plan_sum is not None else "records"

        more_visible = False
        if not has_root:
            self.note_label.configure(text="")
            self.more_holder.grid_remove()
            return
        if not st:
            self.note_label.configure(text="")
            self.more_holder.grid_remove()
            self._add_empty("还没有扫描结果", "点击「开始扫描」枚举音乐目录里的音频文件；之后执行识别，再生成整理计划。")
        elif mode == "plan":
            if plan_sum is None:
                self.note_label.configure(text="")
                self.more_holder.grid_remove()
                self._add_empty("还没有整理计划", "完成识别后点击「生成整理计划」，预览会移动、改名、写标签、歌词与封面的条目。")
            else:
                filtered = ge.filter_plan(self.plan_ops or [], self.ui["plan_filter"], self.ui["plan_query"])
                shown = filtered[: self.ui["plan_page"]]
                note = (
                    f"计划共 {ge.fmt_count(plan_sum['total'])} 条 · 可执行 {ge.fmt_count(plan_sum['executable'])} 条 · "
                    f"跳过 {ge.fmt_count(plan_sum['counts']['skip'])} 条"
                )
                if len(filtered) != plan_sum["total"]:
                    note += f" · 当前筛选 {ge.fmt_count(len(filtered))} 条"
                self.note_label.configure(text=note)
                if not filtered:
                    self._add_empty("没有符合条件的计划条目", "换一个动作筛选或调整关键字再试试。")
                for op in shown:
                    self._add_plan_row(op)
                more_visible = len(filtered) > len(shown)
                self.more_btn.set_text(
                    f"加载更多（已显示 {ge.fmt_count(len(shown))} / {ge.fmt_count(len(filtered))}）"
                )
        else:
            backend = st.get("backend", "local")
            root = st.get("root", "")
            records = [ge.normalize_record(r, backend, root) for r in st.get("records", [])]
            filtered = ge.filter_records(records, self.ui["status"], self.ui["query"])
            shown = filtered[: self.ui["page"]]
            note = f"共 {ge.fmt_count(len(filtered))} 条"
            if len(filtered) != len(records):
                note += f"（全部 {ge.fmt_count(len(records))} 条）"
            note += f"，已显示 {ge.fmt_count(len(shown))} 条"
            self.note_label.configure(text=note)
            if not shown:
                self._add_empty("没有符合条件的曲目", "换一个状态筛选或调整关键字再试试。")
            for rec in shown:
                self._add_record_row(rec)
            more_visible = len(filtered) > len(shown)
            self.more_btn.set_text(
                f"加载更多（已显示 {ge.fmt_count(len(shown))} / {ge.fmt_count(len(filtered))}）"
            )
        if more_visible:
            self.more_holder.grid()
        else:
            self.more_holder.grid_remove()
        lv.inner.update_idletasks()
        lv.apply_wrap()
        if reset_scroll:
            lv.reset_scroll()

    def _add_empty(self, title, hint):
        t = self.theme
        f = self.fonts
        p = self.px
        box = tk.Frame(self.list_view.inner, bg=t["bg"], pady=p(36))
        box.pack(fill="both", expand=True)
        tk.Label(box, text=title, bg=t["bg"], fg=t["label"], font=f["headline"], anchor="center").pack(fill="x")
        tk.Label(box, text=hint, bg=t["bg"], fg=t["label2"], font=f["footnote"], anchor="center", justify="center", wraplength=p(560)).pack(fill="x", pady=(p(6), 0))

    def _card(self):
        t = self.theme
        p = self.px
        card = tk.Frame(self.list_view.inner, bg=t["cell"], padx=p(14), pady=p(10), highlightbackground=t["separator"], highlightthickness=1)
        card.pack(fill="x", pady=(0, p(8)))
        return card

    def _badge(self, parent, text, tone, bg):
        pill = Pill(parent, self.theme, self.fonts, self.scale, text, tone=tone, bg=bg)
        pill.pack(side="left", padx=(0, self.px(6)))
        return pill

    def _add_record_row(self, r: dict):
        t = self.theme
        f = self.fonts
        p = self.px
        card = self._card()
        title_row = tk.Frame(card, bg=t["cell"])
        title_row.pack(fill="x")
        title = r.get("title") or r.get("name")
        title_lbl = tk.Label(title_row, text=title, bg=t["cell"], fg=t["label"], font=f["body_bold"], anchor="w", justify="left")
        title_lbl.pack(side="left", padx=(0, p(8)))
        self.list_view.add_wrap(title_lbl, 150)
        bucket = r.get("bucket") or "pending"
        tones = {"pending": "neutral", "matched": "success", "review": "warn", "unmatched": "danger", "error": "danger"}
        label = ge.BUCKET_LABEL.get(bucket, r.get("status") or "待识别")
        if bucket == "error":
            label = (r.get("status") or "识别出错")[:14]
        self._badge(title_row, label, tones.get(bucket, "neutral"), t["cell"])
        if r.get("conflict"):
            self._badge(title_row, "曲序冲突", "warn", t["cell"])
        if r.get("has_cover"):
            self._badge(title_row, "有封面", "neutral", t["cell"])

        bits = []
        if r.get("artist"):
            bits.append(r["artist"])
        if r.get("album"):
            bits.append(r["album"])
        if r.get("year"):
            bits.append(r["year"])
        if r.get("track_num"):
            bits.append(f"第 {r['track_num']} 首")
        elif r.get("track"):
            bits.append(f"曲序 {r['track']}")
        if r.get("duration"):
            bits.append(ge.fmt_duration(r["duration"]))
        if r.get("source"):
            bits.append(ge.source_label(r["source"]))
        if r.get("size"):
            bits.append(ge.fmt_bytes(r["size"]))
        meta = tk.Label(card, text=" · ".join(bits) or "尚未识别", bg=t["cell"], fg=t["label2"], font=f["footnote"], anchor="w", justify="left")
        meta.pack(fill="x", pady=(p(4), 0))
        self.list_view.add_wrap(meta, 32)
        path_text = r.get("rel") or r.get("name")
        path_lbl = tk.Label(card, text=path_text, bg=t["cell"], fg=t["label2"], font=f["mono"], anchor="w", justify="left")
        path_lbl.pack(fill="x", pady=(p(2), 0))
        self.list_view.add_wrap(path_lbl, 32)
        if r.get("note"):
            self._extra_line(card, f"备注：{r['note']}", t["label2"])
        if r.get("suggest"):
            self._extra_line(card, f"候选建议：{r['suggest']}", t["label2"])
        if r.get("err"):
            self._extra_line(card, f"错误：{r['err']}", t["danger_text"])
        if r.get("target") and r.get("target") != r.get("path"):
            self._extra_line(card, f"目标：{r.get('target_rel') or r.get('target')}", t["label2"])

    def _extra_line(self, card, text, color):
        lbl = tk.Label(card, text=text, bg=self.theme["cell"], fg=color, font=self.fonts["footnote"], anchor="w", justify="left")
        lbl.pack(fill="x", pady=(self.px(3), 0))
        self.list_view.add_wrap(lbl, 32)

    def _add_plan_row(self, op: dict):
        t = self.theme
        f = self.fonts
        p = self.px
        card = self._card()
        title_row = tk.Frame(card, bg=t["cell"])
        title_row.pack(fill="x")
        title = ge.basename_any(op.get("dst_rel") or op.get("src_rel") or op.get("src"))
        title_lbl = tk.Label(title_row, text=title, bg=t["cell"], fg=t["label"], font=f["body_bold"], anchor="w", justify="left")
        title_lbl.pack(side="left", padx=(0, p(8)))
        self.list_view.add_wrap(title_lbl, 150)
        tones = {"move": "accent", "tags": "accent", "lyric": "neutral", "cover": "neutral", "skip": "neutral", "other": "neutral"}
        self._badge(title_row, op.get("label") or ge.PLAN_CAT.get(op.get("category"), "其他"), tones.get(op.get("category"), "neutral"), t["cell"])
        if op.get("dst_rel"):
            lbl = tk.Label(card, text=f"新：{op['dst_rel']}", bg=t["cell"], fg=t["label2"], font=f["mono"], anchor="w", justify="left")
            lbl.pack(fill="x", pady=(p(4), 0))
            self.list_view.add_wrap(lbl, 32)
        src_lbl = tk.Label(card, text=f"原：{op.get('src_rel') or op.get('src')}", bg=t["cell"], fg=t["label2"], font=f["mono"], anchor="w", justify="left")
        src_lbl.pack(fill="x", pady=(p(2), 0))
        self.list_view.add_wrap(src_lbl, 32)
        if op.get("note") and op.get("category") != "move":
            self._extra_line(card, op["note"], t["label2"])

    # ------------------------------------------------------------ 任务面板
    def _sync_job_view(self):
        job = self.job
        t = self.theme
        if not job:
            self.job_card.grid_remove()
            return
        self.job_card.grid()
        status = ge.job_status_text(job)
        self.job_title.configure(text=f"{job.label} {status}")
        parts = [f"开始 {ge.fmt_clock(job.started_at)}"]
        if job.ended_at:
            parts.append(f"结束 {ge.fmt_clock(job.ended_at)}")
        if job.status not in ("running", "success", "cancelled") and job.exit_code is not None:
            parts.append(f"退出码 {job.exit_code}")
        self.job_sub.configure(text=" · ".join(parts))
        running = job.status == "running"
        if running:
            self.cancel_btn.pack(side="right")
        else:
            self.cancel_btn.pack_forget()
        prog = job.progress or {}
        if "done" in prog and prog.get("total"):
            self.progress.pack(fill="x", pady=(self.px(10), self.px(6)))
            self.progress.set_progress(prog["done"], prog["total"])
        elif running:
            self.progress.pack(fill="x", pady=(self.px(10), self.px(6)))
            self.progress.set_indeterminate(True)
        else:
            self.progress.set_indeterminate(False)
            self.progress.pack_forget()
        if job.error:
            line = f"错误：{job.error}"
            color = t["danger_text"]
        elif job.lines:
            line = job.lines[-1]
            color = t["label2"]
        elif running:
            line = "等待输出…"
            color = t["label2"]
        else:
            line = ""
            color = t["label2"]
        self.job_line.configure(text=line, fg=color)
        self.job_log_toggle.configure(text="任务日志 ▾" if self.job_log_visible else "任务日志 ▸")

    def _toggle_job_log(self):
        self.job_log_visible = not self.job_log_visible
        if self.job_log_visible:
            self.job_log_wrap.pack(fill="x", pady=(self.px(6), 0))
        else:
            self.job_log_wrap.pack_forget()
        self.job_log_toggle.configure(text="任务日志 ▾" if self.job_log_visible else "任务日志 ▸")

    def _append_job_log(self, line):
        txt = self.job_log_text
        txt.configure(state="normal")
        txt.insert("end", line + "\n")
        if int(txt.index("end-1c").split(".")[0]) > ge.JOB_LINE_LIMIT + 50:
            txt.delete("1.0", "200.0")
        txt.see("end")
        txt.configure(state="disabled")

    # ------------------------------------------------------------ 任务控制
    def _start_job(self, action, label, options=None):
        if self.job and self.job.status == "running":
            self._toast("有任务正在运行，请稍候", error=True)
            return
        if action != "scan" and not self.state_data:
            self._toast("请先扫描音乐目录", error=True)
            return
        args = ge.build_cli_args(action, self.paths, self.config_data, options or {})
        cmd = ge.build_cli_prefix() + args
        env = ge.build_cli_env(self.config_data)
        cwd = str(Path(__file__).resolve().parent.parent) if not getattr(sys, "frozen", False) else None
        job = ge.CliJob(action, label, cmd, env, cwd=cwd)
        self.job = job
        self.job_log_visible = False
        self.job_log_wrap.pack_forget()
        self.job_log_text.configure(state="normal")
        self.job_log_text.delete("1.0", "end")
        self.job_log_text.configure(state="disabled")
        self._sync_job_view()
        self._refresh_actions()
        self._worker = threading.Thread(target=job.run, args=(self._emit_job,), daemon=True)
        self._worker.start()

    def _emit_job(self, kind, payload):
        self._queue.put(("job", kind, payload))

    def _poll(self):
        try:
            while True:
                item = self._queue.get_nowait()
                if item[0] == "job":
                    _, kind, payload = item
                    self._handle_job_event(kind, payload)
        except queue.Empty:
            pass
        try:
            self.after(100, self._poll)
        except tk.TclError:
            pass

    def _handle_job_event(self, kind, payload):
        job = self.job
        if not job:
            return
        if kind == "line":
            self._append_job_log(payload)
        elif kind == "done":
            self._on_job_done(job)
        self._sync_job_view()
        self._refresh_actions()

    def _on_job_done(self, job):
        ok = job.status == "success"
        if ok:
            if job.action == "scan":
                try:
                    if self.paths.plan.exists():
                        self.paths.plan.unlink()
                except OSError:
                    pass
            elif job.action in ("apply", "undo"):
                try:
                    if self.paths.plan.exists():
                        self.paths.plan.unlink()
                except OSError:
                    pass
            self._reload_data()
            if job.action == "scan":
                self.ui["mode"] = "records"
                self.ui["status"] = "all"
                self.ui["page"] = ge.PAGE_SIZE
            if job.action in ("plan", "apply", "undo"):
                self.ui["mode"] = "plan" if self.plan_ops is not None else "records"
                if job.action == "apply":
                    self.ui["mode"] = "records"
                self.ui["plan_page"] = ge.PAGE_SIZE
            self._refresh(rebuild_list=True)
            self._toast(f"{job.label}完成")
        elif job.status == "cancelled":
            self._reload_data()
            self._refresh(rebuild_list=True)
            self._toast("已停止任务")
        else:
            self._toast(f"{job.label}失败：{job.error or '未知错误'}", error=True)

    def _on_cancel(self):
        if self.job and self.job.status == "running":
            self.job.cancel()
            self._toast("已发送停止信号")

    # ------------------------------------------------------------ 事件
    def _on_scan(self):
        def go():
            self._start_job("scan", "扫描音乐目录")
        if self.state_data:
            ConfirmSheet(
                self, "重新扫描音乐目录？",
                "重新扫描会更新检测结果，并清空当前尚未执行的整理计划（已有识别结果会被重置为待识别）。",
                "重新扫描", go, destructive=False,
            )
        else:
            go()

    def _open_apply(self):
        plan_sum = self._plan_summary()
        if not plan_sum:
            return
        st = self.state_data or {}
        backend = st.get("backend", "local")
        can_write_tags = backend != "openlist" or self._has_mutagen()
        def submit(opts):
            if backend == "openlist" and opts.get("tags"):
                opts = dict(opts)
                opts["writeTags"] = True
            self._start_job("apply", "执行整理", opts)
        sheet = ApplySheet(self, plan_sum, backend, can_write_tags, submit)
        self._modal = sheet

    def _has_mutagen(self) -> bool:
        try:
            import mutagen  # noqa: F401
            return True
        except Exception:  # noqa: BLE001
            return False

    def _on_undo(self):
        if not self.last_log:
            return
        def go():
            self._start_job("undo", "撤销上次整理")
        sheet = ConfirmSheet(
            self, "撤销上次整理？",
            "将按最近一份执行日志，把成功移动的歌曲移回原位、删除本次写入的外置歌词与封面，并还原本地的标签六项。\n"
            "只撤销最近一次有成功操作的整理，请确认之后没有再手动改动这些文件。",
            "撤销整理", go, destructive=True,
        )
        self._modal = sheet

    def _on_mode_change(self, value):
        self.ui["mode"] = value
        self.ui["page"] = ge.PAGE_SIZE
        self.ui["plan_page"] = ge.PAGE_SIZE
        self._refresh(rebuild_list=True)

    def _on_status_change(self, value):
        self.ui["status"] = value
        self.ui["page"] = ge.PAGE_SIZE
        self._refresh_list(reset_scroll=True)

    def _on_plan_filter_change(self, value):
        self.ui["plan_filter"] = value
        self.ui["plan_page"] = ge.PAGE_SIZE
        self._refresh_list(reset_scroll=True)

    def _on_search_records(self, text):
        self.ui["query"] = text
        self.ui["page"] = ge.PAGE_SIZE
        self._refresh_list(reset_scroll=True)

    def _on_search_plan(self, text):
        self.ui["plan_query"] = text
        self.ui["plan_page"] = ge.PAGE_SIZE
        self._refresh_list(reset_scroll=True)

    def _on_more(self):
        if self.ui["mode"] == "plan":
            self.ui["plan_page"] += ge.PAGE_SIZE
        else:
            self.ui["page"] += ge.PAGE_SIZE
        self._refresh_list(reset_scroll=False)

    def _toast(self, message, error=False):
        t = self.theme
        if self._toast_label is not None:
            try:
                self._toast_label.destroy()
            except tk.TclError:
                pass
        if self._toast_id:
            try:
                self.after_cancel(self._toast_id)
            except tk.TclError:
                pass
        lbl = tk.Label(
            self, text=message, bg=t["danger_fill"] if error else t["cell"],
            fg=t["white"] if error else t["label"], font=self.fonts["footnote"],
            padx=self.px(16), pady=self.px(9),
            highlightbackground=t["separator"], highlightthickness=0 if error else 1,
        )
        lbl.place(relx=0.5, rely=1.0, y=-self.px(24), anchor="s")
        lbl.lift()
        self._toast_label = lbl
        self._toast_id = self.after(3200, lambda: self._hide_toast(lbl))

    def _hide_toast(self, lbl):
        self._toast_id = None
        try:
            lbl.destroy()
        except tk.TclError:
            pass
        if self._toast_label is lbl:
            self._toast_label = None

    def destroy(self):
        try:
            if self._theme_watch_id:
                self.after_cancel(self._theme_watch_id)
        except tk.TclError:
            pass
        if self.job and self.job.status == "running":
            self.job.cancel()
        super().destroy()


def main():
    app = App()
    app.mainloop()


if __name__ == "__main__":
    main()