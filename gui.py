import math
import os
import queue
import re
import sys
import threading
import tkinter as tk
from tkinter import filedialog, font as tkfont, scrolledtext, ttk

import access_control
import config
try:
    import self_heal
except ImportError:
    self_heal = None
import settings_store
import tools_files
import tools_spotify

_EMOJI_REPLACEMENTS = (
    ("🎤", "[MIC]"),
    ("🎙️", "[PTT]"),
    ("🎙", "[PTT]"),
    ("🔇", "[MUTED]"),
    ("🗣️", "[SPEAKING]"),
    ("🗣", "[SPEAKING]"),
    ("🔊", "[AI]"),
    ("⏳", "[...]"),
    ("⚠️", "[!]"),
    ("⚠", "[!]"),
    ("🔔", "[REMINDER]"),
    ("⚙️ ", ""),
    ("⚙ ", ""),
    ("⚙️", "[OPT]"),
    ("⚙", "[OPT]"),
    ("🔒", "[LOCK]"),
    ("🛡️", "[SHIELD]"),
    ("🛡", "[SHIELD]"),
    ("🔑", "[KEY]"),
    ("🤖", "[AI]"),
    ("✅", "[OK]"),
    ("❌", "[X]"),
)


def select_mono_font_family(root=None, platform_name=None):
    """Select an available monospace font family with OS-appropriate fallbacks."""
    plat = platform_name or sys.platform
    if plat == "win32":
        candidates = ("Consolas", "Cascadia Mono", "Courier New")
    elif plat == "darwin":
        candidates = ("Menlo", "Monaco", "Courier")
    else:
        candidates = ("DejaVu Sans Mono", "Liberation Mono", "Ubuntu Mono", "Noto Sans Mono")

    available = set()
    if root is not None:
        try:
            available = set(tkfont.families(root))
        except tk.TclError:
            available = set()

    for family in candidates:
        if family in available:
            return family

    if root is not None:
        try:
            return tkfont.nametofont("TkFixedFont").actual("family")
        except tk.TclError:
            pass
    return "TkFixedFont"


def sanitize_display_text(text, allow_emoji=None):
    """Normalize display strings so Linux/X11 Tkinter won't choke on color emojis.

    When allow_emoji is False (default on non-Windows platforms), known status
    icons are converted into clean ASCII tags and remaining non-BMP characters
    (> U+FFFF) and variation selectors are removed.
    """
    if text is None:
        return ""
    value = str(text)
    if allow_emoji is None:
        allow_emoji = sys.platform == "win32"
    if allow_emoji:
        return value

    for icon, replacement in _EMOJI_REPLACEMENTS:
        value = value.replace(icon, replacement)

    return "".join(
        ch for ch in value
        if ord(ch) <= 0xFFFF and ch not in ("\ufe0e", "\ufe0f", "\u200d")
    )


def _format_device_options(devices):
    """Convert raw device tuples/dicts into display labels and lookup maps."""
    mapping = {}
    id_to_display = {}
    options = []
    has_default = False
    for item in devices or []:
        if isinstance(item, dict):
            dev_id = item.get("id", item.get("index"))
            dev_name = str(item.get("name", f"Device {dev_id}"))
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            dev_id, dev_name = item[0], str(item[1])
        else:
            dev_id, dev_name = None, str(item)

        if dev_id is None:
            has_default = True
            label = dev_name
        else:
            label = f"{dev_id}: {dev_name}"
        if label in mapping:
            label = f"{label} (#{dev_id})"
        mapping[label] = dev_id
        id_to_display[str(dev_id) if dev_id is not None else ""] = label
        options.append(label)

    if not has_default:
        options.insert(0, "System Default")
        mapping["System Default"] = None
        id_to_display[""] = "System Default"

    return options, mapping, id_to_display


def _hex_to_rgb(color_hex):
    h = str(color_hex or "#000000").lstrip("#")
    if len(h) != 6:
        return (0, 0, 0)
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _lerp_color(c1_hex, c2_hex, t):
    """Linearly interpolate between two #RRGGBB colors (safe on Windows & Linux)."""
    t = max(0.0, min(1.0, float(t)))
    r1, g1, b1 = _hex_to_rgb(c1_hex)
    r2, g2, b2 = _hex_to_rgb(c2_hex)
    r = int(round(r1 + (r2 - r1) * t))
    g = int(round(g1 + (g2 - g1) * t))
    b = int(round(b1 + (b2 - b1) * t))
    return f"#{r:02x}{g:02x}{b:02x}"


def _clamp_level(value):
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0.0
    if math.isnan(num) or math.isinf(num):
        return 0.0
    return max(0.0, min(1.0, num))


_MODIFIER_KEYSYMS = frozenset({
    "Shift_L",
    "Shift_R",
    "Control_L",
    "Control_R",
    "Alt_L",
    "Alt_R",
    "Meta_L",
    "Meta_R",
    "Super_L",
    "Super_R",
    "Caps_Lock",
    "Num_Lock",
    "Scroll_Lock",
})
_FUNCTION_KEY_RE = re.compile(r"^f([1-9]|1[0-2])$", re.IGNORECASE)
_SAFE_UNMODIFIED_PTT_KEYS = frozenset({"pause", "insert", "break"})
_SPECIAL_KEY_DISPLAY = {
    "space": "Space",
    "pause": "Pause",
    "insert": "Insert",
    "break": "Break",
    "tab": "Tab",
    "return": "Return",
    "backspace": "BackSpace",
    "delete": "Delete",
    "home": "Home",
    "end": "End",
    "prior": "Prior",
    "next": "Next",
}


def normalize_ptt_shortcut(shortcut) -> str:
    """Normalize a Push-to-Talk shortcut string (e.g. 'F8', 'Control+Space', 'Alt+t')."""
    if shortcut is None or isinstance(shortcut, bool):
        return ""
    raw = str(shortcut).strip()
    if not raw or raw.lower() in ("none", "off", "disabled", "clear"):
        return ""

    parts = [p.strip() for p in raw.split("+") if p.strip()]
    if not parts:
        return ""

    mods = set()
    key_token = ""
    for idx, part in enumerate(parts):
        low = part.lower()
        if idx < len(parts) - 1:
            if low in ("ctrl", "control"):
                mods.add("Control")
            elif low in ("alt", "option", "meta"):
                mods.add("Alt")
            elif low == "shift":
                mods.add("Shift")
            else:
                key_token = part
        else:
            if low in ("ctrl", "control", "alt", "option", "meta", "shift"):
                return ""
            key_token = part

    if not key_token:
        return ""

    low_key = key_token.lower()
    if _FUNCTION_KEY_RE.match(low_key):
        norm_key = low_key.upper()
    elif low_key in _SPECIAL_KEY_DISPLAY:
        norm_key = _SPECIAL_KEY_DISPLAY[low_key]
    elif len(key_token) == 1:
        norm_key = key_token.lower()
    else:
        norm_key = key_token

    ordered_mods = [m for m in ("Control", "Alt", "Shift") if m in mods]
    return "+".join([*ordered_mods, norm_key])


def parse_ptt_shortcut(shortcut):
    """Return (frozenset_of_modifiers, lowercase_keysym) or None if disabled/invalid."""
    norm = normalize_ptt_shortcut(shortcut)
    if not norm:
        return None
    parts = norm.split("+")
    return frozenset(parts[:-1]), parts[-1].lower()


def _event_modifiers(event) -> frozenset:
    state = int(getattr(event, "state", 0) or 0)
    mods = set()
    if state & 0x0004:
        mods.add("Control")
    if state & (0x0008 | 0x20000):
        mods.add("Alt")
    if state & 0x0001:
        mods.add("Shift")
    return frozenset(mods)


def format_ptt_shortcut_event(event):
    """Convert a Tkinter KeyPress event into a normalized PTT shortcut string, or None."""
    keysym = str(getattr(event, "keysym", "") or "").strip()
    if not keysym or keysym in _MODIFIER_KEYSYMS:
        return None
    mods = _event_modifiers(event)
    ordered = [m for m in ("Control", "Alt", "Shift") if m in mods]
    return normalize_ptt_shortcut("+".join([*ordered, keysym]))


def is_text_input_widget(widget) -> bool:
    """Return True if widget accepts typed text (Entry, Text, Combobox, Spinbox)."""
    if widget is None:
        return False
    if isinstance(widget, (tk.Entry, tk.Text, ttk.Entry, ttk.Combobox)):
        return True
    cls_fn = getattr(widget, "winfo_class", None)
    if callable(cls_fn):
        try:
            cls_name = str(cls_fn())
            if cls_name in ("Entry", "TEntry", "Text", "TCombobox", "Spinbox", "TSpinbox"):
                return True
        except tk.TclError:
            pass
    return False


def _is_ptt_shortcut_allowed_for_widget(widget, parsed_shortcut) -> bool:
    """Avoid hijacking typing inside Entry/Text unless shortcut uses F-key/Pause/Insert/Ctrl/Alt."""
    if not parsed_shortcut:
        return False
    if not is_text_input_widget(widget):
        return True
    mods, key_lower = parsed_shortcut
    if "Control" in mods or "Alt" in mods:
        return True
    if _FUNCTION_KEY_RE.match(key_lower) or key_lower in _SAFE_UNMODIFIED_PTT_KEYS:
        return True
    return False


class SpeakingVisualizer(tk.Canvas):
    """Real-time animated audio & state visualizer rendered smoothly on a tk.Canvas."""

    VALID_STATES = ("speaking", "user_speaking", "thinking", "listening", "muted", "setup")

    _STATE_LABELS = {
        "speaking": "VOICE OUTPUT",
        "user_speaking": "MIC INPUT",
        "thinking": "THINKING",
        "listening": "LISTENING",
        "muted": "MUTED",
        "setup": "SETUP REQUIRED",
    }

    def __init__(
        self,
        parent,
        bg="#06090D",
        border_color="#1E2B3A",
        mono_family="TkFixedFont",
        palette=None,
        height=88,
        **kwargs,
    ):
        super().__init__(
            parent,
            bg=bg,
            height=height,
            highlightthickness=1,
            highlightbackground=border_color,
            borderwidth=0,
            **kwargs,
        )
        self._bg_color = bg
        self._border_color = border_color
        self._mono_family = mono_family or "TkFixedFont"
        self._palette = {
            "speaking": "#2DF58B",
            "user_speaking": "#00E5FF",
            "thinking": "#A78BFA",
            "listening": "#1C9B63",
            "muted": "#FF5C6C",
            "setup": "#FFC857",
        }
        if isinstance(palette, dict):
            self._palette.update(palette)

        self.visual_state = "listening"
        self.input_level = 0.0
        self.output_level = 0.0
        self._smooth_in = 0.0
        self._smooth_out = 0.0
        self._phase = 0.0
        self._num_bars = 28
        self._bar_heights = [0.0] * self._num_bars

        self.bind("<Configure>", lambda _e: self._render())
        self._render()

    def update_levels(self, input_level=0.0, output_level=0.0, visual_state="listening"):
        """Update smoothed audio levels and state, advance animation phase, and redraw."""
        self.input_level = _clamp_level(input_level)
        self.output_level = _clamp_level(output_level)

        state = str(visual_state or "listening").strip().lower()
        if state not in self.VALID_STATES:
            state = "listening"
        self.visual_state = state

        in_alpha = 0.50 if self.input_level > self._smooth_in else 0.22
        out_alpha = 0.50 if self.output_level > self._smooth_out else 0.22
        self._smooth_in += (self.input_level - self._smooth_in) * in_alpha
        self._smooth_out += (self.output_level - self._smooth_out) * out_alpha

        phase_step = {
            "speaking": 0.22,
            "user_speaking": 0.20,
            "thinking": 0.16,
            "listening": 0.09,
            "muted": 0.04,
            "setup": 0.05,
        }.get(state, 0.10)
        self._phase = (self._phase + phase_step) % (2.0 * math.pi * 100.0)
        self._render()

    def _canvas_size(self):
        try:
            w = int(self.winfo_width())
            h = int(self.winfo_height())
        except tk.TclError:
            return 560, 88
        if w <= 2:
            try:
                cfg_w = int(float(self.cget("width")))
            except (TypeError, ValueError, tk.TclError):
                cfg_w = 560
            w = max(cfg_w, 320)
        if h <= 2:
            try:
                cfg_h = int(float(self.cget("height")))
            except (TypeError, ValueError, tk.TclError):
                cfg_h = 88
            h = max(cfg_h, 72)
        return w, h

    def _render(self):
        try:
            if not self.winfo_exists():
                return
        except tk.TclError:
            return

        w, h = self._canvas_size()
        cx = w / 2.0
        cy = h / 2.0
        state = self.visual_state
        accent = self._palette.get(state, "#1C9B63")
        bg = self._bg_color

        try:
            self.delete("all")
            border_tint = _lerp_color(self._border_color, accent, 0.35 if state in ("speaking", "user_speaking", "thinking") else 0.12)
            self.configure(highlightbackground=border_tint)

            # Subtle baseline
            self.create_line(14, cy, w - 14, cy, fill=_lerp_color(bg, accent, 0.16), width=1)

            if state == "speaking":
                self._draw_ai_speaking(w, h, cx, cy, accent, bg)
            elif state == "user_speaking":
                self._draw_user_speaking(w, h, cx, cy, accent, bg)
            elif state == "thinking":
                self._draw_thinking(w, h, cx, cy, accent, bg)
            elif state == "listening":
                self._draw_listening(w, h, cx, cy, accent, bg)
            else:
                self._draw_idle_baseline(w, h, cx, cy, accent, bg)

            # Crisp state badge in top-left of canvas
            badge_text = self._STATE_LABELS.get(state, state.upper())
            self.create_text(
                12,
                11,
                text=badge_text,
                anchor="w",
                font=(self._mono_family, 8, "bold"),
                fill=_lerp_color(bg, accent, 0.78),
            )
        except tk.TclError:
            pass

    def _draw_ai_speaking(self, w, h, cx, cy, accent, bg):
        lvl = self._smooth_out
        pulse = 0.5 + 0.5 * math.sin(self._phase * 1.4)
        effective = max(lvl, 0.10 + 0.05 * pulse)
        max_bar_half = max(10.0, (h - 22) * 0.46)

        # Flanking responsive equalizer bars (left & right wings leaving halo around orb)
        halo_half = 30.0 + 10.0 * effective
        wing_span = max(24.0, (w / 2.0) - 18.0 - halo_half)
        bars_per_side = self._num_bars // 2
        slot_w = wing_span / max(1, bars_per_side)
        bar_w = max(3.0, min(8.0, slot_w * 0.58))

        for side_idx in range(bars_per_side):
            norm_dist = side_idx / max(1, bars_per_side - 1)
            envelope = 1.0 - 0.52 * norm_dist
            wave1 = 0.5 + 0.5 * math.sin(self._phase * 2.2 - side_idx * 0.55)
            wave2 = 0.5 + 0.5 * math.cos(self._phase * 1.5 + side_idx * 0.85)
            organic = 0.38 + 0.62 * (0.65 * wave1 + 0.35 * wave2)
            target = min(1.0, effective * envelope * organic * 1.35)

            left_i = bars_per_side - 1 - side_idx
            right_i = bars_per_side + side_idx
            self._bar_heights[left_i] = self._bar_heights[left_i] * 0.42 + target * 0.58
            self._bar_heights[right_i] = self._bar_heights[right_i] * 0.42 + target * 0.58

            amp_l = self._bar_heights[left_i]
            amp_r = self._bar_heights[right_i]
            half_h_l = max(2.0, amp_l * max_bar_half)
            half_h_r = max(2.0, amp_r * max_bar_half)

            offset = halo_half + (side_idx + 0.5) * slot_w
            lx = cx - offset
            rx = cx + offset

            col_l = _lerp_color(bg, accent, 0.35 + 0.65 * min(1.0, amp_l * 1.15))
            col_r = _lerp_color(bg, accent, 0.35 + 0.65 * min(1.0, amp_r * 1.15))

            self.create_rectangle(
                lx - bar_w / 2.0, cy - half_h_l, lx + bar_w / 2.0, cy + half_h_l,
                fill=col_l, outline=""
            )
            self.create_rectangle(
                rx - bar_w / 2.0, cy - half_h_r, rx + bar_w / 2.0, cy + half_h_r,
                fill=col_r, outline=""
            )

        # Glowing central orb + concentric pulse rings
        outer_r = 17.0 + 16.0 * lvl + 2.2 * pulse
        mid_r = 11.5 + 10.0 * lvl + 1.2 * pulse
        core_r = 6.0 + 5.5 * lvl

        self.create_oval(
            cx - outer_r, cy - outer_r, cx + outer_r, cy + outer_r,
            outline=_lerp_color(bg, accent, 0.25 + 0.45 * effective), width=2
        )
        self.create_oval(
            cx - mid_r, cy - mid_r, cx + mid_r, cy + mid_r,
            outline=_lerp_color(bg, accent, 0.48 + 0.42 * effective), width=2
        )
        self.create_oval(
            cx - core_r, cy - core_r, cx + core_r, cy + core_r,
            fill=_lerp_color(bg, accent, 0.72 + 0.28 * effective), outline=""
        )

    def _draw_user_speaking(self, w, h, cx, cy, accent, bg):
        lvl = self._smooth_in
        effective = max(lvl, 0.10)
        max_bar_half = max(10.0, (h - 22) * 0.46)
        usable_w = max(40.0, w - 44.0)
        slot_w = usable_w / self._num_bars
        bar_w = max(3.0, min(9.0, slot_w * 0.56))
        start_x = (w - usable_w) / 2.0

        for i in range(self._num_bars):
            norm_center = 1.0 - abs((i - (self._num_bars - 1) / 2.0) / (self._num_bars / 2.0))
            envelope = 0.45 + 0.55 * norm_center
            wave = 0.5 + 0.5 * math.sin(self._phase * 2.4 + i * 0.52)
            target = min(1.0, effective * envelope * (0.35 + 0.65 * wave) * 1.4)
            self._bar_heights[i] = self._bar_heights[i] * 0.40 + target * 0.60

            amp = self._bar_heights[i]
            half_h = max(2.0, amp * max_bar_half)
            x = start_x + (i + 0.5) * slot_w
            col = _lerp_color(bg, accent, 0.32 + 0.68 * min(1.0, amp * 1.15))
            self.create_rectangle(
                x - bar_w / 2.0, cy - half_h, x + bar_w / 2.0, cy + half_h,
                fill=col, outline=""
            )

        # Subtle center mic pulse ring
        ring_r = 9.0 + 9.0 * lvl
        self.create_oval(
            cx - ring_r, cy - ring_r, cx + ring_r, cy + ring_r,
            outline=_lerp_color(bg, accent, 0.55 + 0.40 * lvl), width=2
        )

    def _draw_thinking(self, w, h, cx, cy, accent, bg):
        usable_w = max(40.0, w - 56.0)
        start_x = (w - usable_w) / 2.0
        scan_pos = 0.5 + 0.5 * math.sin(self._phase * 1.15)
        scan_x = start_x + scan_pos * usable_w

        slot_w = usable_w / self._num_bars
        bar_w = max(3.0, min(7.0, slot_w * 0.5))
        max_bar_half = max(8.0, (h - 28) * 0.36)

        for i in range(self._num_bars):
            x = start_x + (i + 0.5) * slot_w
            dist = abs(x - scan_x) / max(36.0, usable_w * 0.16)
            glow = math.exp(-(dist * dist))
            self._bar_heights[i] = self._bar_heights[i] * 0.45 + glow * 0.55
            amp = self._bar_heights[i]
            half_h = max(2.0, (0.10 + 0.90 * amp) * max_bar_half)
            col = _lerp_color(bg, accent, 0.18 + 0.78 * amp)
            self.create_rectangle(
                x - bar_w / 2.0, cy - half_h, x + bar_w / 2.0, cy + half_h,
                fill=col, outline=""
            )

        # Orbiting scanner orb + halo
        orb_y = cy + math.sin(self._phase * 2.3) * 4.0
        self.create_oval(
            scan_x - 10, orb_y - 10, scan_x + 10, orb_y + 10,
            outline=_lerp_color(bg, accent, 0.55), width=2
        )
        self.create_oval(
            scan_x - 5, orb_y - 5, scan_x + 5, orb_y + 5,
            fill=accent, outline=""
        )

    def _draw_listening(self, w, h, cx, cy, accent, bg):
        usable_w = max(40.0, w - 44.0)
        start_x = (w - usable_w) / 2.0
        slot_w = usable_w / self._num_bars
        bar_w = max(2.5, min(7.0, slot_w * 0.48))
        max_bar_half = max(6.0, (h - 32) * 0.28)
        breath = 0.5 + 0.5 * math.sin(self._phase * 0.8)

        for i in range(self._num_bars):
            wave = 0.5 + 0.5 * math.sin(self._phase * 0.95 + i * 0.34)
            target = 0.12 + 0.24 * wave * (0.65 + 0.35 * breath)
            self._bar_heights[i] = self._bar_heights[i] * 0.65 + target * 0.35
            amp = self._bar_heights[i]
            half_h = max(2.0, amp * max_bar_half)
            x = start_x + (i + 0.5) * slot_w
            col = _lerp_color(bg, accent, 0.24 + 0.40 * wave)
            self.create_rectangle(
                x - bar_w / 2.0, cy - half_h, x + bar_w / 2.0, cy + half_h,
                fill=col, outline=""
            )

        dot_r = 4.0 + 2.0 * breath
        self.create_oval(
            cx - dot_r * 2.0, cy - dot_r * 2.0, cx + dot_r * 2.0, cy + dot_r * 2.0,
            outline=_lerp_color(bg, accent, 0.30 + 0.25 * breath), width=1
        )
        self.create_oval(
            cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r,
            fill=_lerp_color(bg, accent, 0.55 + 0.30 * breath), outline=""
        )

    def _draw_idle_baseline(self, w, h, cx, cy, accent, bg):
        usable_w = max(40.0, w - 44.0)
        start_x = (w - usable_w) / 2.0
        slot_w = usable_w / self._num_bars
        bar_w = max(2.5, min(6.0, slot_w * 0.44))

        for i in range(self._num_bars):
            self._bar_heights[i] *= 0.65
            half_h = max(1.5, self._bar_heights[i] * 10.0)
            x = start_x + (i + 0.5) * slot_w
            self.create_rectangle(
                x - bar_w / 2.0, cy - half_h, x + bar_w / 2.0, cy + half_h,
                fill=_lerp_color(bg, accent, 0.22), outline=""
            )

        pulse = 0.5 + 0.5 * math.sin(self._phase * 0.7)
        ring_r = 6.5
        self.create_oval(
            cx - ring_r, cy - ring_r, cx + ring_r, cy + ring_r,
            outline=_lerp_color(bg, accent, 0.40 + 0.25 * pulse), width=2
        )


class OptionsDialog(tk.Toplevel):
    """Dark-themed system options dialog for zero-IDE configuration of Mave."""

    TAB_KEYS = ("audio", "models", "access", "api")

    def __init__(
        self,
        gui,
        initial_settings=None,
        devices=None,
        on_save=None,
        on_refresh_devices=None,
        initial_tab=None,
    ):
        super().__init__(gui.root)
        self.gui = gui
        self._on_save = on_save
        self._on_refresh_devices = on_refresh_devices
        self._closed = False
        self._tab_frames = {}
        self._device_display_to_id = {}
        self._device_id_to_display = {}

        self.BG = gui.BG
        self.SURFACE_BG = gui.SURFACE_BG
        self.ELEVATED_BG = getattr(gui, "ELEVATED_BG", gui.SURFACE_BG)
        self.BORDER_FG = getattr(gui, "BORDER_FG", gui.DIM_FG)
        self.FG = gui.FG
        self.DIM_FG = gui.DIM_FG
        self.MUTED_FG = getattr(gui, "MUTED_FG", gui.DIM_FG)
        self.TEXT_FG = getattr(gui, "TEXT_FG", gui.FG)
        self.USER_FG = gui.USER_FG
        self.WARN_FG = gui.WARN_FG
        self.ALERT_FG = gui.ALERT_FG
        self._mono_family = gui._mono_family
        self.MONO_FONT = gui.MONO_FONT
        self.SMALL_FONT = gui.SMALL_FONT
        self.HEADER_FONT = (self._mono_family, 11, "bold")

        self.title(self.gui._fmt("Mave System Options"))
        self.geometry("660x580")
        self.minsize(540, 460)
        self.configure(bg=self.BG)
        try:
            self.transient(gui.root)
        except tk.TclError:
            pass

        settings = dict(initial_settings or settings_store.load_settings(apply_to_config=False))

        # Voice maps
        self._voice_display_to_name = dict(gui._voice_display_to_name)
        self._voice_name_to_display = dict(gui._voice_name_to_display)

        raw_voice = str(settings.get("MAVE_VOICE_NAME") or config.GEMINI_VOICE_NAME)
        voice_display = self._voice_name_to_display.get(raw_voice, raw_voice)
        self.voice_var = tk.StringVar(value=voice_display)

        self.device_var = tk.StringVar(value="System Default")
        self.ptt_var = tk.BooleanVar(value=bool(settings.get("MAVE_PTT_MODE", False)))
        raw_ptt_shortcut = (
            settings.get("MAVE_PTT_SHORTCUT")
            if "MAVE_PTT_SHORTCUT" in settings
            else getattr(config, "PTT_SHORTCUT", "F8")
        )
        self.ptt_shortcut_var = tk.StringVar(
            value=normalize_ptt_shortcut(raw_ptt_shortcut)
        )
        self.barge_in_var = tk.BooleanVar(value=bool(settings.get("MAVE_BARGE_IN", False)))
        self.reminder_audio_var = tk.BooleanVar(
            value=bool(settings.get("MAVE_REMINDER_AUDIO", True))
        )

        self.live_model_var = tk.StringVar(
            value=str(settings.get("MAVE_LIVE_MODEL") or config.GEMINI_LIVE_MODEL)
        )

        raw_mode = str(settings.get("MAVE_ACCESS_MODE") or access_control.get_access_mode())
        try:
            norm_mode = access_control.normalize_access_mode(raw_mode)
        except ValueError:
            norm_mode = "with_permission"
        self.access_mode_var = tk.StringVar(value=norm_mode)

        self.gemini_key_var = tk.StringVar(value=str(settings.get("GEMINI_API_KEY") or ""))
        self.spotify_id_var = tk.StringVar(value=str(settings.get("SPOTIFY_CLIENT_ID") or ""))
        self.spotify_secret_var = tk.StringVar(
            value=str(settings.get("SPOTIFY_CLIENT_SECRET") or "")
        )
        self.spotify_redirect_var = tk.StringVar(
            value=str(
                settings.get("SPOTIFY_REDIRECT_URI") or config.SPOTIFY_REDIRECT_URI
            )
        )
        self.debug_var = tk.BooleanVar(value=bool(settings.get("MAVE_DEBUG", False)))

        self._show_gemini_key = False
        self._show_spotify_secret = False
        self._recording_ptt_key = False
        self._ptt_record_bind_id = None

        self._build_dialog()
        self.set_devices(devices if devices is not None else gui._input_devices, settings.get("MAVE_INPUT_DEVICE"))

        if initial_tab:
            self.select_tab(initial_tab)

        self.protocol("WM_DELETE_WINDOW", self._on_cancel)
        self.bind("<Escape>", self._on_escape_key)

    def _fmt(self, text):
        return self.gui._fmt(text)

    def _make_label(self, parent, text, font=None, fg=None, **kwargs):
        return tk.Label(
            parent,
            text=self._fmt(text),
            font=font or self.SMALL_FONT,
            bg=kwargs.pop("bg", self.BG),
            fg=fg or self.FG,
            **kwargs,
        )

    def _make_entry(self, parent, textvariable, show=None):
        kwargs = {
            "textvariable": textvariable,
            "font": self.MONO_FONT,
            "bg": self.SURFACE_BG,
            "fg": self.TEXT_FG,
            "insertbackground": self.FG,
            "borderwidth": 0,
            "highlightthickness": 1,
            "highlightbackground": self.BORDER_FG,
            "highlightcolor": self.DIM_FG,
        }
        if show is not None:
            kwargs["show"] = show
        return tk.Entry(parent, **kwargs)

    def _make_checkbutton(self, parent, text, variable):
        return tk.Checkbutton(
            parent,
            text=self._fmt(text),
            variable=variable,
            font=self.SMALL_FONT,
            bg=self.BG,
            fg=self.TEXT_FG,
            activebackground=self.BG,
            activeforeground=self.FG,
            selectcolor=self.SURFACE_BG,
            highlightthickness=0,
            anchor="w",
        )

    def _bind_mousewheel_recursive(self, widget, handler):
        if isinstance(widget, ttk.Combobox):
            return
        try:
            widget.bind("<MouseWheel>", handler, add="+")
            widget.bind("<Button-4>", handler, add="+")
            widget.bind("<Button-5>", handler, add="+")
        except tk.TclError:
            return
        for child in widget.winfo_children():
            self._bind_mousewheel_recursive(child, handler)

    def _make_scrollable_tab(self, title):
        outer = tk.Frame(self.notebook, bg=self.BG)
        self.notebook.add(outer, text=self._fmt(title))

        canvas = tk.Canvas(outer, bg=self.BG, highlightthickness=0, borderwidth=0)
        scrollbar = ttk.Scrollbar(
            outer, orient="vertical", command=canvas.yview, style="Mave.Vertical.TScrollbar"
        )
        inner = tk.Frame(canvas, bg=self.BG, padx=16, pady=14)

        inner_id = canvas.create_window((0, 0), window=inner, anchor="nw")

        def _on_inner_configure(_event):
            try:
                if canvas.winfo_exists():
                    canvas.configure(scrollregion=canvas.bbox("all"))
            except tk.TclError:
                pass

        def _on_canvas_configure(event):
            try:
                if canvas.winfo_exists():
                    canvas.itemconfigure(inner_id, width=event.width)
            except tk.TclError:
                pass

        def _on_mousewheel(event):
            try:
                if self._closed or not canvas.winfo_exists():
                    return
                bbox = canvas.bbox("all")
                if not bbox or (bbox[3] - bbox[1]) <= max(1, canvas.winfo_height()):
                    return
                num = getattr(event, "num", None)
                delta = getattr(event, "delta", 0)
                if num == 4:
                    canvas.yview_scroll(-1, "units")
                elif num == 5:
                    canvas.yview_scroll(1, "units")
                elif delta:
                    step = (
                        -int(delta / 120)
                        if abs(delta) >= 120
                        else (-1 if delta > 0 else 1)
                    )
                    if step:
                        canvas.yview_scroll(step, "units")
            except tk.TclError:
                pass

        inner.bind("<Configure>", _on_inner_configure)
        canvas.bind("<Configure>", _on_canvas_configure)
        canvas.configure(yscrollcommand=scrollbar.set)

        for target in (outer, canvas, inner):
            target.bind("<MouseWheel>", _on_mousewheel, add="+")
            target.bind("<Button-4>", _on_mousewheel, add="+")
            target.bind("<Button-5>", _on_mousewheel, add="+")

        canvas._mave_wheel_handler = _on_mousewheel
        inner._mave_wheel_handler = _on_mousewheel

        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        return outer, inner

    def _build_dialog(self):
        header = self._make_label(
            self,
            "System Options & Credentials",
            font=(self._mono_family, 13, "bold"),
            fg=self.FG,
        )
        header.pack(anchor="w", padx=16, pady=(14, 8))

        self.notebook = ttk.Notebook(self, style="Mave.TNotebook")
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=14, pady=(0, 8))

        audio_outer, audio_tab = self._make_scrollable_tab("Audio & Voice")
        models_outer, models_tab = self._make_scrollable_tab("AI Models")
        access_outer, access_tab = self._make_scrollable_tab("Access Control")
        api_outer, api_tab = self._make_scrollable_tab("API Keys")

        self._tab_frames = {
            "audio": audio_outer,
            "models": models_outer,
            "access": access_outer,
            "api": api_outer,
        }
        self._tab_canvases = []
        for outer in (audio_outer, models_outer, access_outer, api_outer):
            for child in outer.winfo_children():
                if isinstance(child, tk.Canvas):
                    self._tab_canvases.append(child)

        self._build_audio_tab(audio_tab)
        self._build_models_tab(models_tab)
        self._build_access_tab(access_tab)
        self._build_api_tab(api_tab)

        for tab_inner in (audio_tab, models_tab, access_tab, api_tab):
            handler = getattr(tab_inner, "_mave_wheel_handler", None)
            if handler is not None:
                self._bind_mousewheel_recursive(tab_inner, handler)

        # Feedback + Footer Buttons
        self.feedback_label = self._make_label(
            self, "", font=self.SMALL_FONT, fg=self.WARN_FG, anchor="w"
        )
        self.feedback_label.pack(fill=tk.X, padx=14, pady=(0, 6))

        footer = tk.Frame(self, bg=self.BG)
        footer.pack(fill=tk.X, padx=14, pady=(0, 12))

        self.cancel_button = self.gui._make_button(
            footer, "Cancel", command=self._on_cancel
        )
        self.cancel_button.pack(side=tk.RIGHT)

        self.save_button = self.gui._make_button(
            footer, "Save & Apply", command=self.save_and_apply
        )
        self.save_button.pack(side=tk.RIGHT, padx=(0, 8))

    def _build_audio_tab(self, parent):
        self._make_label(parent, "Gemini Voice (30 Voices)", font=self.HEADER_FONT).pack(
            anchor="w", pady=(0, 4)
        )
        voice_options = list(self._voice_display_to_name.keys())
        self.voice_combo = ttk.Combobox(
            parent,
            textvariable=self.voice_var,
            values=voice_options,
            state="readonly",
            style="Mave.TCombobox",
            font=self.MONO_FONT,
        )
        self.voice_combo.pack(fill=tk.X, pady=(0, 14))

        self._make_label(parent, "Microphone Input Device", font=self.HEADER_FONT).pack(
            anchor="w", pady=(0, 4)
        )
        mic_row = tk.Frame(parent, bg=self.BG)
        mic_row.pack(fill=tk.X, pady=(0, 14))

        self.device_combo = ttk.Combobox(
            mic_row,
            textvariable=self.device_var,
            values=["System Default"],
            state="readonly",
            style="Mave.TCombobox",
            font=self.MONO_FONT,
        )
        self.device_combo.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))

        self.refresh_devices_button = self.gui._make_button(
            mic_row, "Refresh", command=self._refresh_devices
        )
        self.refresh_devices_button.pack(side=tk.RIGHT)

        self._make_label(parent, "Voice Behavior", font=self.HEADER_FONT).pack(
            anchor="w", pady=(0, 4)
        )
        self.ptt_check = self._make_checkbutton(
            parent,
            "Push-to-Talk Mode (hold button or shortcut key to speak instead of auto VAD)",
            self.ptt_var,
        )
        self.ptt_check.pack(anchor="w", fill=tk.X, pady=(0, 6))

        self._make_label(
            parent, "Push-to-Talk Shortcut Key", font=self.SMALL_FONT, fg=self.MUTED_FG
        ).pack(anchor="w", pady=(2, 3))
        ptt_key_row = tk.Frame(parent, bg=self.BG)
        ptt_key_row.pack(fill=tk.X, pady=(0, 10))

        self.ptt_shortcut_entry = self._make_entry(ptt_key_row, self.ptt_shortcut_var)
        self.ptt_shortcut_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=4, padx=(0, 8))

        self.ptt_record_button = self.gui._make_button(
            ptt_key_row, "Record Key...", command=self._start_ptt_key_record
        )
        self.ptt_record_button.pack(side=tk.LEFT, padx=(0, 6))

        self.ptt_clear_button = self.gui._make_button(
            ptt_key_row, "Clear", command=self._clear_ptt_shortcut
        )
        self.ptt_clear_button.pack(side=tk.LEFT)

        self.barge_in_check = self._make_checkbutton(
            parent,
            "Hands-free Barge-in (interrupt Mave by speaking over playback)",
            self.barge_in_var,
        )
        self.barge_in_check.pack(anchor="w", fill=tk.X, pady=(0, 6))

        self.reminder_audio_check = self._make_checkbutton(
            parent,
            "Reminder Audio Chime (play gentle chime when a reminder is due)",
            self.reminder_audio_var,
        )
        self.reminder_audio_check.pack(anchor="w", fill=tk.X)

    def _build_models_tab(self, parent):
        self._make_label(
            parent, "Voice Model (Gemini Live API)", font=self.HEADER_FONT
        ).pack(anchor="w", pady=(0, 4))
        live_values = list(dict.fromkeys([*config.LIVE_MODELS, self.live_model_var.get()]))
        self.live_model_combo = ttk.Combobox(
            parent,
            textvariable=self.live_model_var,
            values=live_values,
            state="normal",
            style="Mave.TCombobox",
            font=self.MONO_FONT,
        )
        self.live_model_combo.pack(fill=tk.X, pady=(0, 4))
        self._make_label(
            parent,
            "Supports custom model IDs. Changing this reconnects the live voice session.",
            fg=self.DIM_FG,
        ).pack(anchor="w", pady=(0, 12))

        refresh_row = tk.Frame(parent, bg=self.BG)
        refresh_row.pack(fill=tk.X, pady=(0, 14))
        self.refresh_models_button = self.gui._make_button(
            refresh_row, "Refresh Models from Gemini Key", command=self._refresh_models
        )
        self.refresh_models_button.pack(side=tk.LEFT)

        self._make_label(
            parent,
            "Coding Model, Effort Level, and Project Folders are managed directly inside Developer Mode.",
            fg=self.MUTED_FG,
            wraplength=540,
            justify=tk.LEFT,
        ).pack(anchor="w")

    def _build_access_tab(self, parent):
        self._make_label(
            parent, "Machine Access Control Level", font=self.HEADER_FONT
        ).pack(anchor="w", pady=(0, 4))
        self._make_label(
            parent,
            "Controls what file writes and system actions Mave or the coding model may perform.",
            fg=self.DIM_FG,
            wraplength=540,
            justify=tk.LEFT,
        ).pack(anchor="w", pady=(0, 10))

        self.access_radios = {}
        for mode_key in access_control.ACCESS_MODES:
            label = access_control.ACCESS_MODE_LABELS.get(mode_key, mode_key)
            desc = access_control.ACCESS_MODE_DESCRIPTIONS.get(mode_key, "")

            card = tk.Frame(
                parent,
                bg=self.SURFACE_BG,
                highlightthickness=1,
                highlightbackground=self.BORDER_FG,
                padx=12,
                pady=9,
            )
            card.pack(fill=tk.X, pady=(0, 10))

            rb = tk.Radiobutton(
                card,
                text=self._fmt(label),
                variable=self.access_mode_var,
                value=mode_key,
                font=self.HEADER_FONT,
                bg=self.SURFACE_BG,
                fg=self.FG,
                activebackground=self.SURFACE_BG,
                activeforeground=self.FG,
                selectcolor=self.BG,
                highlightthickness=0,
                anchor="w",
            )
            rb.pack(anchor="w")
            self.access_radios[mode_key] = rb

            tk.Label(
                card,
                text=self._fmt(desc),
                font=self.SMALL_FONT,
                bg=self.SURFACE_BG,
                fg=self.MUTED_FG,
                wraplength=520,
                justify=tk.LEFT,
                anchor="w",
            ).pack(anchor="w", padx=(22, 0), pady=(2, 0))

    def _build_api_tab(self, parent):
        self._make_label(
            parent, "GEMINI_API_KEY (Required)", font=self.HEADER_FONT
        ).pack(anchor="w", pady=(0, 4))
        gem_row = tk.Frame(parent, bg=self.BG)
        gem_row.pack(fill=tk.X, pady=(0, 12))
        self.gemini_key_entry = self._make_entry(gem_row, self.gemini_key_var, show="*")
        self.gemini_key_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=4, padx=(0, 8))
        self.gemini_toggle_btn = self.gui._make_button(
            gem_row, "Show", command=self._toggle_gemini_visibility
        )
        self.gemini_toggle_btn.pack(side=tk.RIGHT)

        self._make_label(
            parent, "SPOTIFY_CLIENT_ID (Optional)", font=self.HEADER_FONT
        ).pack(anchor="w", pady=(0, 4))
        self.spotify_id_entry = self._make_entry(parent, self.spotify_id_var)
        self.spotify_id_entry.pack(fill=tk.X, ipady=4, pady=(0, 10))

        self._make_label(
            parent, "SPOTIFY_CLIENT_SECRET (Optional)", font=self.HEADER_FONT
        ).pack(anchor="w", pady=(0, 4))
        sp_row = tk.Frame(parent, bg=self.BG)
        sp_row.pack(fill=tk.X, pady=(0, 10))
        self.spotify_secret_entry = self._make_entry(
            sp_row, self.spotify_secret_var, show="*"
        )
        self.spotify_secret_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=4, padx=(0, 8))
        self.spotify_toggle_btn = self.gui._make_button(
            sp_row, "Show", command=self._toggle_spotify_visibility
        )
        self.spotify_toggle_btn.pack(side=tk.RIGHT)

        self._make_label(
            parent, "SPOTIFY_REDIRECT_URI", font=self.HEADER_FONT
        ).pack(anchor="w", pady=(0, 4))
        self.spotify_redirect_entry = self._make_entry(parent, self.spotify_redirect_var)
        self.spotify_redirect_entry.pack(fill=tk.X, ipady=4, pady=(0, 10))

        sp_auth_row = tk.Frame(parent, bg=self.BG)
        sp_auth_row.pack(fill=tk.X, pady=(0, 14))
        self.spotify_auth_button = self.gui._make_button(
            sp_auth_row, "Run Spotify Auth", command=self._run_spotify_auth
        )
        self.spotify_auth_button.pack(side=tk.LEFT)
        self._make_label(
            sp_auth_row,
            "Opens browser OAuth without freezing Mave.",
            fg=self.DIM_FG,
        ).pack(side=tk.LEFT, padx=(10, 0))

        self.debug_check = self._make_checkbutton(
            parent,
            "MAVE_DEBUG (Enable verbose debug logs in console)",
            self.debug_var,
        )
        self.debug_check.pack(anchor="w", fill=tk.X)

    def select_tab(self, tab_key):
        frame = self._tab_frames.get(tab_key)
        if frame is not None:
            try:
                self.notebook.select(frame)
            except tk.TclError:
                pass

    def _set_feedback(self, message, color=None):
        try:
            if self._closed or not self.winfo_exists():
                return
            self.feedback_label.config(
                text=self._fmt(message),
                fg=color or self.WARN_FG,
            )
        except tk.TclError:
            pass

    def _toggle_gemini_visibility(self):
        self._show_gemini_key = not self._show_gemini_key
        self.gemini_key_entry.config(show="" if self._show_gemini_key else "*")
        self.gemini_toggle_btn.config(text="Hide" if self._show_gemini_key else "Show")

    def _toggle_spotify_visibility(self):
        self._show_spotify_secret = not self._show_spotify_secret
        self.spotify_secret_entry.config(show="" if self._show_spotify_secret else "*")
        self.spotify_toggle_btn.config(text="Hide" if self._show_spotify_secret else "Show")

    def set_devices(self, devices, selected_device=None):
        options, mapping, id_to_display = _format_device_options(devices)
        self._device_display_to_id = mapping
        self._device_id_to_display = id_to_display
        self.device_combo.config(values=options)

        target_key = ""
        if selected_device is not None and str(selected_device).strip():
            raw = str(selected_device).strip()
            if raw.lower() not in ("none", "default", "system default"):
                target_key = raw

        if target_key in id_to_display:
            self.device_var.set(id_to_display[target_key])
        elif target_key in mapping:
            self.device_var.set(target_key)
        else:
            # Match by substring/device name if saved as a name
            matched = None
            for label, dev_id in mapping.items():
                if target_key and (str(dev_id) == target_key or target_key in label):
                    matched = label
                    break
            self.device_var.set(matched or (options[0] if options else "System Default"))

    def _refresh_devices(self):
        self._set_feedback("Refreshing audio input devices...", self.DIM_FG)
        current_selected = self._device_display_to_id.get(self.device_var.get())
        try:
            devices = self.gui.refresh_input_devices()
            self.set_devices(devices, current_selected)
            self._set_feedback(f"Found {len(devices)} input device option(s).", self.FG)
        except Exception as exc:
            self._set_feedback(f"Device refresh failed: {exc}", self.ALERT_FG)

    def _dispatch_to_main(self, callback):
        """Safely marshal a UI callback from a worker thread onto the Tkinter main thread."""
        if self._closed or getattr(self.gui, "_closing", False):
            return
        gui_queue = getattr(self.gui, "gui_queue", None)
        if gui_queue is not None:
            gui_queue.put(("run_callback", callback))
            return
        try:
            self.after(0, callback)
        except (tk.TclError, RuntimeError):
            pass

    def _refresh_models(self):
        api_key = self.gemini_key_var.get().strip() or getattr(config, "GEMINI_API_KEY", "")
        if not api_key:
            self._set_feedback(
                "Enter GEMINI_API_KEY in the API Keys tab first to query models.",
                self.WARN_FG,
            )
            return

        self.refresh_models_button.config(state=tk.DISABLED)
        self._set_feedback("Fetching available Gemini models...", self.DIM_FG)

        def _worker():
            live_models, coding_models = settings_store.fetch_available_models(api_key)

            def _apply():
                if self._closed or not self.winfo_exists():
                    return
                self.refresh_models_button.config(state=tk.NORMAL)
                live_vals = list(
                    dict.fromkeys([*live_models, self.live_model_var.get().strip()])
                )
                self.live_model_combo.config(values=[v for v in live_vals if v])
                if hasattr(self.gui, "update_coding_model_choices"):
                    self.gui.update_coding_model_choices(coding_models)
                self._set_feedback(
                    f"Loaded {len(live_models)} Live and {len(coding_models)} Coding models.",
                    self.FG,
                )

            self._dispatch_to_main(_apply)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_escape_key(self, _event=None):
        if self._recording_ptt_key:
            self._stop_ptt_key_record(cancelled=True)
            return "break"
        self._on_cancel()
        return "break"

    def _start_ptt_key_record(self):
        if self._closed:
            return
        self._recording_ptt_key = True
        self.ptt_record_button.config(text=self._fmt("Press key..."), fg=self.WARN_FG)
        self._set_feedback(
            "Press a shortcut key or combo (e.g. F8, Control+Space, Alt+t). Esc cancels.",
            self.WARN_FG,
        )
        if self._ptt_record_bind_id is None:
            self._ptt_record_bind_id = self.bind("<KeyPress>", self._on_ptt_record_keypress, add="+")
        try:
            self.focus_set()
        except tk.TclError:
            pass

    def _stop_ptt_key_record(self, cancelled=False):
        self._recording_ptt_key = False
        if self._ptt_record_bind_id is not None:
            try:
                self.unbind("<KeyPress>", self._ptt_record_bind_id)
            except tk.TclError:
                pass
            self._ptt_record_bind_id = None
        try:
            if self.ptt_record_button.winfo_exists():
                self.ptt_record_button.config(text=self._fmt("Record Key..."), fg=self.FG)
        except tk.TclError:
            pass
        if cancelled:
            self._set_feedback("Shortcut recording cancelled.", self.DIM_FG)

    def _on_ptt_record_keypress(self, event=None):
        if not self._recording_ptt_key or event is None:
            return None
        keysym = str(getattr(event, "keysym", "") or "").strip()
        if keysym.lower() == "escape":
            self._stop_ptt_key_record(cancelled=True)
            return "break"
        formatted = format_ptt_shortcut_event(event)
        if not formatted:
            # Modifier-only press; wait for non-modifier key
            return "break"
        self.ptt_shortcut_var.set(formatted)
        self._stop_ptt_key_record(cancelled=False)
        self._set_feedback(f"Push-to-Talk shortcut set to: {formatted}", self.FG)
        return "break"

    def _clear_ptt_shortcut(self):
        if self._recording_ptt_key:
            self._stop_ptt_key_record(cancelled=False)
        self.ptt_shortcut_var.set("")
        self._set_feedback("Push-to-Talk shortcut cleared.", self.DIM_FG)

    def _run_spotify_auth(self):
        client_id = self.spotify_id_var.get().strip()
        client_secret = self.spotify_secret_var.get().strip()
        redirect_uri = (
            self.spotify_redirect_var.get().strip() or "http://127.0.0.1:8888/callback"
        )
        if not client_id or not client_secret:
            self._set_feedback(
                "Enter SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET first.",
                self.WARN_FG,
            )
            return

        self.spotify_auth_button.config(state=tk.DISABLED)
        self._set_feedback("Starting Spotify browser authorization...", self.DIM_FG)

        spotify_updates = {
            "SPOTIFY_CLIENT_ID": client_id,
            "SPOTIFY_CLIENT_SECRET": client_secret,
            "SPOTIFY_REDIRECT_URI": redirect_uri,
        }

        def _worker():
            try:
                settings_store.save_settings(spotify_updates)
                tools_spotify.reset_client()
                result = tools_spotify.current_track()
                is_err = bool(
                    result
                    and (
                        result.startswith("Couldn't connect")
                        or "isn't set up" in result
                    )
                )
                color = self.ALERT_FG if is_err else self.FG
                msg = f"Spotify: {result}" if result else "Spotify authorization completed."
            except Exception as exc:
                color = self.ALERT_FG
                msg = f"Spotify auth failed: {exc}"

            def _apply():
                if self._closed or not self.winfo_exists():
                    return
                self.spotify_auth_button.config(state=tk.NORMAL)
                self._set_feedback(msg, color)

            self._dispatch_to_main(_apply)

        threading.Thread(target=_worker, daemon=True).start()

    def collect_settings(self) -> dict:
        """Collect all options fields in settings_store.MANAGED_KEYS format."""
        voice_display = self.voice_var.get().strip()
        voice_name = self._voice_display_to_name.get(voice_display, voice_display)

        dev_display = self.device_var.get()
        dev_id = self._device_display_to_id.get(dev_display)
        dev_value = "" if dev_id is None else str(dev_id)

        return {
            "GEMINI_API_KEY": self.gemini_key_var.get().strip(),
            "SPOTIFY_CLIENT_ID": self.spotify_id_var.get().strip(),
            "SPOTIFY_CLIENT_SECRET": self.spotify_secret_var.get().strip(),
            "SPOTIFY_REDIRECT_URI": (
                self.spotify_redirect_var.get().strip() or "http://127.0.0.1:8888/callback"
            ),
            "MAVE_DEBUG": bool(self.debug_var.get()),
            "MAVE_VOICE_NAME": voice_name or config.GEMINI_VOICE_NAME,
            "MAVE_INPUT_DEVICE": dev_value,
            "MAVE_LIVE_MODEL": (
                self.live_model_var.get().strip() or config.DEFAULT_LIVE_MODEL
            ),
            "MAVE_ACCESS_MODE": self.access_mode_var.get() or "with_permission",
            "MAVE_PTT_MODE": bool(self.ptt_var.get()),
            "MAVE_PTT_SHORTCUT": normalize_ptt_shortcut(self.ptt_shortcut_var.get()),
            "MAVE_BARGE_IN": bool(self.barge_in_var.get()),
            "MAVE_REMINDER_AUDIO": bool(self.reminder_audio_var.get()),
        }

    def save_and_apply(self):
        updates = self.collect_settings()
        try:
            if self._on_save is not None:
                self._on_save(updates)
            else:
                saved = settings_store.save_settings(updates)
                access_control.set_access_mode(
                    saved.get("MAVE_ACCESS_MODE", config.ACCESS_MODE)
                )
                self.gui.update_settings_state(saved)
        except Exception as exc:
            self._set_feedback(f"Failed to save settings: {exc}", self.ALERT_FG)
            return
        self._close()

    def _on_cancel(self):
        self._close()

    def _close(self):
        if self._closed:
            return
        if getattr(self, "_recording_ptt_key", False):
            self._stop_ptt_key_record(cancelled=False)
        self._closed = True
        if getattr(self.gui, "_options_dialog", None) is self:
            self.gui._options_dialog = None
        try:
            self.destroy()
        except tk.TclError:
            pass


_UNSET = object()
_CODE_FENCE_RE = re.compile(r"```([^\n`]*)\n([\s\S]*?)```")


class VoiceAssistantGUI:
    BG = "#080C10"
    SURFACE_BG = "#101720"
    ELEVATED_BG = "#16202C"
    CANVAS_BG = "#06090D"
    CODE_BG = "#0D141C"
    CODE_FG = "#A5F3FC"
    BADGE_BG = "#122B24"
    BORDER_FG = "#1E2B3A"
    FG = "#2DF58B"
    DIM_FG = "#1C9B63"
    MUTED_FG = "#7E93AA"
    TEXT_FG = "#E6EDF3"
    USER_FG = "#00E5FF"
    WARN_FG = "#FFC857"
    ALERT_FG = "#FF5C6C"
    CODER_FG = "#5EEAD4"
    THINK_FG = "#A78BFA"

    EFFORT_LABELS = {
        "low": "Low",
        "medium": "Medium",
        "high": "High",
    }

    def __init__(self, root):
        self.root = root
        self.root.title("Mave - Gemini Voice AI")
        self.root.geometry("680x640")
        self.root.minsize(520, 480)
        self.root.configure(bg=self.BG)

        self._allow_emoji = sys.platform == "win32"
        self._mono_family = select_mono_font_family(self.root)
        self.FONT = (self._mono_family, 13, "bold")
        self.MONO_FONT = (self._mono_family, 11)
        self.SMALL_FONT = (self._mono_family, 9)

        self._closing = False
        self._after_id = None
        self._anim_after_id = None
        self._reminder_reset_id = None
        self._restart_after_id = None
        self._ptt_enabled = bool(getattr(config, "PTT_MODE", False))
        self._ptt_held = False
        self._ptt_key_pressed = False
        self._ptt_release_after_id = None
        self._ptt_release_delay_ms = 45
        raw_ptt_shortcut = getattr(config, "PTT_SHORTCUT", "F8")
        self._ptt_shortcut = normalize_ptt_shortcut(raw_ptt_shortcut)
        self._ptt_shortcut_parsed = parse_ptt_shortcut(self._ptt_shortcut)
        self._mic_muted = False
        self._last_visual_state = "listening"
        self._dev_phase = 0.0
        self._dev_smooth_in = 0.0
        self._dev_smooth_out = 0.0
        self._dev_meter_bars = [0.0] * 7
        self._discovered_coding_models = []

        # Callbacks bound by main.py
        self._on_mic_toggle = None
        self._on_send_text = None
        self._on_voice_change = None
        self._on_device_change = None
        self._on_ptt_mode = None
        self._on_ptt_active = None
        self._on_shutdown = None
        self._on_options_save = None
        self._on_device_refresh = None
        self._audio_level_provider = None
        self._on_settings_snapshot = None

        # Developer Mode callbacks
        self._on_mode_change = None
        self._on_dev_send = None
        self._on_dev_new_chat = None
        self._on_dev_select_chat = None
        self._on_dev_delete_chat = None
        self._on_dev_project_change = None
        self._on_dev_coding_model_change = None
        self._on_dev_effort_change = None
        self._on_dev_permission_change = None

        # Dropdown / options state
        self._voice_display_to_name = {}
        self._voice_name_to_display = {}
        for voice_name, style in config.VOICES:
            display = f"{voice_name} ({style})"
            self._voice_display_to_name[display] = voice_name
            self._voice_name_to_display[voice_name] = display

        self._input_devices = [(None, "System Default")]
        self._device_display_to_id = {"System Default": None}
        self._selected_voice = getattr(config, "GEMINI_VOICE_NAME", "Pulcherrima")
        self._selected_device = getattr(config, "INPUT_DEVICE", None)
        self._live_model = getattr(config, "GEMINI_LIVE_MODEL", "gemini-2.5-flash-native-audio-preview-12-2025")
        self._coding_model = getattr(config, "GEMINI_CODING_MODEL", "gemini-2.5-pro")
        self._coding_effort = self._normalize_effort(
            getattr(config, "CODING_EFFORT_LEVEL", "medium")
        )
        self._access_mode = access_control.get_access_mode()
        self._workspace_dir = getattr(config, "CODING_WORKSPACE_DIR", "")
        self._api_key_configured = bool(getattr(config, "GEMINI_API_KEY", ""))

        # Mode & Developer workspace state
        self._ui_mode = self._normalize_ui_mode(getattr(config, "UI_MODE", "assistant"))
        self._dev_busy = False
        self._dev_has_messages = False
        self._dev_projects = []
        self._dev_project_display_to_path = {}
        self._dev_active_project = self._workspace_dir or os.path.expanduser("~")
        self._dev_conversations = []
        self._dev_active_conv_id = None
        self._dev_conv_title = "New Conversation"
        self._dev_tree_paths = {}

        self._options_dialog = None
        self._permission_lock = threading.Lock()
        self._pending_permissions = []
        self._active_permission_dialogs = set()

        self._configure_ttk_style()
        self._build_ui()

        self.gui_queue = queue.Queue()
        self._after_id = self.root.after(100, self.process_gui_queue)
        self._anim_after_id = self.root.after(33, self._animate_visualizer)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.bind("<Control-comma>", lambda _e: self.open_options())
        self.root.bind_all("<KeyPress>", self._on_global_ptt_key_press, add="+")
        self.root.bind_all("<KeyRelease>", self._on_global_ptt_key_release, add="+")
        self.root.bind("<FocusOut>", self._handle_root_focus_out, add="+")

    def _fmt(self, text):
        return sanitize_display_text(text, allow_emoji=self._allow_emoji)

    @staticmethod
    def _normalize_ui_mode(mode) -> str:
        raw = str(mode or "assistant").strip().lower()
        return "developer" if raw in ("developer", "dev", "code", "coding") else "assistant"

    @staticmethod
    def _normalize_effort(effort) -> str:
        raw = str(effort or "medium").strip().lower()
        return raw if raw in ("low", "medium", "high") else "medium"

    def _effort_to_label(self, effort) -> str:
        return self.EFFORT_LABELS.get(self._normalize_effort(effort), "Medium")

    def _permission_to_label(self, mode_key) -> str:
        return access_control.ACCESS_MODE_LABELS.get(
            mode_key, access_control.ACCESS_MODE_LABELS.get("with_permission", "With Permission")
        )

    def _configure_ttk_style(self):
        try:
            style = ttk.Style(self.root)
            if "clam" in style.theme_names() and style.theme_use() != "clam":
                style.theme_use("clam")
            style.configure(
                "Mave.TCombobox",
                fieldbackground=self.SURFACE_BG,
                background=self.ELEVATED_BG,
                foreground=self.TEXT_FG,
                arrowcolor=self.FG,
                bordercolor=self.BORDER_FG,
                lightcolor=self.BORDER_FG,
                darkcolor=self.BORDER_FG,
                selectbackground=self.DIM_FG,
                selectforeground=self.BG,
            )
            style.map(
                "Mave.TCombobox",
                fieldbackground=[("readonly", self.SURFACE_BG)],
                foreground=[("readonly", self.TEXT_FG)],
                selectbackground=[("readonly", self.SURFACE_BG)],
                selectforeground=[("readonly", self.TEXT_FG)],
            )
            style.configure(
                "Mave.TNotebook",
                background=self.BG,
                bordercolor=self.BORDER_FG,
                tabmargins=[2, 4, 2, 0],
            )
            style.configure(
                "Mave.TNotebook.Tab",
                background=self.SURFACE_BG,
                foreground=self.MUTED_FG,
                padding=[12, 6],
                font=(self._mono_family, 9, "bold"),
            )
            style.map(
                "Mave.TNotebook.Tab",
                background=[("selected", self.ELEVATED_BG)],
                foreground=[("selected", self.FG)],
            )
            style.configure(
                "Mave.Vertical.TScrollbar",
                background=self.ELEVATED_BG,
                troughcolor=self.BG,
                bordercolor=self.BORDER_FG,
                arrowcolor=self.MUTED_FG,
            )
            style.configure(
                "Mave.Horizontal.TScrollbar",
                background=self.ELEVATED_BG,
                troughcolor=self.BG,
                bordercolor=self.BORDER_FG,
                arrowcolor=self.MUTED_FG,
            )
            style.configure(
                "Mave.Treeview",
                background=self.CANVAS_BG,
                fieldbackground=self.CANVAS_BG,
                foreground=self.TEXT_FG,
                bordercolor=self.BORDER_FG,
                borderwidth=0,
                font=self.SMALL_FONT,
                rowheight=22,
            )
            style.map(
                "Mave.Treeview",
                background=[("selected", self.ELEVATED_BG)],
                foreground=[("selected", self.FG)],
            )
            self.root.update_idletasks()
        except tk.TclError:
            pass

    def _make_button(self, parent, text, command=None, width=None, font=None, padx=12, pady=5):
        kwargs = {
            "text": self._fmt(text),
            "font": font or (self._mono_family, 10, "bold"),
            "bg": self.SURFACE_BG,
            "fg": self.FG,
            "activebackground": self.DIM_FG,
            "activeforeground": self.BG,
            "disabledforeground": "#3D5166",
            "highlightbackground": self.BORDER_FG,
            "highlightthickness": 1,
            "borderwidth": 0,
            "relief": tk.FLAT,
            "padx": padx,
            "pady": pady,
        }
        if command is not None:
            kwargs["command"] = command
        if width is not None:
            kwargs["width"] = width
        return tk.Button(parent, **kwargs)

    @staticmethod
    def _bind_mousewheel_widget(widget, on_scroll):
        if isinstance(widget, ttk.Combobox):
            return
        try:
            widget.bind("<MouseWheel>", on_scroll, add="+")
            widget.bind("<Button-4>", on_scroll, add="+")
            widget.bind("<Button-5>", on_scroll, add="+")
        except tk.TclError:
            return
        for child in widget.winfo_children():
            VoiceAssistantGUI._bind_mousewheel_widget(child, on_scroll)

    @staticmethod
    def _scroll_units_from_event(event) -> int:
        num = getattr(event, "num", None)
        delta = getattr(event, "delta", 0)
        if num == 4:
            return -1
        if num == 5:
            return 1
        if delta:
            return -int(delta / 120) if abs(delta) >= 120 else (-1 if delta > 0 else 1)
        return 0

    def _build_ui(self):
        self._build_mode_switcher()
        self.assistant_frame = tk.Frame(self.root, bg=self.BG)
        self.dev_frame = tk.Frame(self.root, bg=self.BG)

        self._build_assistant_ui(self.assistant_frame)
        self._build_dev_ui(self.dev_frame)

        self._apply_mode(
            self._ui_mode,
            notify=False,
            resize=(self._ui_mode == "developer"),
        )

    def _build_mode_switcher(self):
        self.mode_bar = tk.Frame(
            self.root,
            bg=self.SURFACE_BG,
            highlightthickness=1,
            highlightbackground=self.BORDER_FG,
            padx=12,
            pady=6,
        )
        self.mode_bar.pack(fill=tk.X, padx=12, pady=(10, 0))

        brand = tk.Label(
            self.mode_bar,
            text=self._fmt("MAVE"),
            font=(self._mono_family, 10, "bold"),
            bg=self.SURFACE_BG,
            fg=self.FG,
        )
        brand.pack(side=tk.LEFT)

        switcher_pill = tk.Frame(
            self.mode_bar,
            bg=self.CANVAS_BG,
            highlightthickness=1,
            highlightbackground=self.BORDER_FG,
            padx=3,
            pady=3,
        )
        switcher_pill.pack(side=tk.LEFT, padx=(14, 0))

        self.assistant_mode_button = self._make_button(
            switcher_pill,
            "Assistant Mode",
            command=lambda: self._handle_mode_click("assistant"),
            font=(self._mono_family, 9, "bold"),
            padx=10,
            pady=3,
        )
        self.assistant_mode_button.pack(side=tk.LEFT, padx=(0, 4))

        self.dev_mode_button = self._make_button(
            switcher_pill,
            "Developer Mode",
            command=lambda: self._handle_mode_click("developer"),
            font=(self._mono_family, 9, "bold"),
            padx=10,
            pady=3,
        )
        self.dev_mode_button.pack(side=tk.LEFT)

        self.mode_hint_label = tk.Label(
            self.mode_bar,
            text=self._fmt("Voice & Personal Assistant"),
            font=self.SMALL_FONT,
            bg=self.SURFACE_BG,
            fg=self.MUTED_FG,
        )
        self.mode_hint_label.pack(side=tk.RIGHT)

    def _build_assistant_ui(self, parent):
        # Top header card: status pill + live badge + real-time SpeakingVisualizer
        self.top_card = tk.Frame(
            parent,
            bg=self.SURFACE_BG,
            highlightthickness=1,
            highlightbackground=self.BORDER_FG,
            padx=12,
            pady=10,
        )
        self.top_card.pack(pady=(8, 8), padx=12, fill=tk.X)

        header_row = tk.Frame(self.top_card, bg=self.SURFACE_BG)
        header_row.pack(fill=tk.X)

        self.status_label = tk.Label(
            header_row,
            text=self._fmt("🎤 Listening"),
            font=(self._mono_family, 12, "bold"),
            bg=self.ELEVATED_BG,
            fg=self.FG,
            highlightthickness=1,
            highlightbackground=self.DIM_FG,
            padx=10,
            pady=4,
            anchor="w",
        )
        self.status_label.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self.state_pill = tk.Label(
            header_row,
            text="IDLE",
            font=(self._mono_family, 8, "bold"),
            bg=self.ELEVATED_BG,
            fg=self.DIM_FG,
            highlightthickness=1,
            highlightbackground=self.BORDER_FG,
            padx=8,
            pady=4,
        )
        self.state_pill.pack(side=tk.RIGHT, padx=(8, 0))

        self.visualizer = SpeakingVisualizer(
            self.top_card,
            bg=self.CANVAS_BG,
            border_color=self.BORDER_FG,
            mono_family=self._mono_family,
            palette={
                "speaking": self.FG,
                "user_speaking": self.USER_FG,
                "thinking": self.THINK_FG,
                "listening": self.DIM_FG,
                "muted": self.ALERT_FG,
                "setup": self.WARN_FG,
            },
            height=88,
        )
        self.visualizer.pack(fill=tk.X, pady=(8, 0))

        # Compact model / access summary pill
        self.summary_label = tk.Label(
            parent,
            text=self._build_summary_text(),
            font=self.SMALL_FONT,
            bg=self.SURFACE_BG,
            fg=self.MUTED_FG,
            highlightthickness=1,
            highlightbackground=self.BORDER_FG,
            padx=10,
            pady=4,
        )
        self.summary_label.pack(pady=(0, 8), padx=12, fill=tk.X)

        # First-launch / missing API key banner (hidden when configured)
        self.setup_banner = tk.Frame(
            parent,
            bg=self.SURFACE_BG,
            highlightthickness=1,
            highlightbackground=self.WARN_FG,
            padx=10,
            pady=6,
        )
        self.setup_banner_label = tk.Label(
            self.setup_banner,
            text=self._fmt("⚠️ GEMINI_API_KEY missing. Set it in Options -> API Keys."),
            font=self.SMALL_FONT,
            bg=self.SURFACE_BG,
            fg=self.WARN_FG,
            anchor="w",
        )
        self.setup_banner_label.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.setup_banner_button = self._make_button(
            self.setup_banner,
            "Open API Keys",
            command=lambda: self.open_options(initial_tab="api"),
        )
        self.setup_banner_button.pack(side=tk.RIGHT, padx=(8, 0))

        # Primary controls row (Mute, PTT Mode, Hold to Talk, Options)
        controls_frame = tk.Frame(parent, bg=self.BG)
        controls_frame.pack(pady=(0, 8), padx=12, fill=tk.X)

        btn_inner = tk.Frame(controls_frame, bg=self.BG)
        btn_inner.pack(anchor=tk.CENTER)

        self.mic_button = self._make_button(
            btn_inner, "🎤 Mute", command=self._handle_mic_toggle
        )
        self.mic_button.pack(side=tk.LEFT, padx=(0, 8))

        self.ptt_toggle_button = self._make_button(
            btn_inner, "PTT: OFF", command=self._handle_ptt_toggle
        )
        self.ptt_toggle_button.pack(side=tk.LEFT, padx=(0, 8))

        self.ptt_hold_button = self._make_button(
            btn_inner, self._ptt_hold_button_text()
        )
        self.ptt_hold_button.config(state=tk.DISABLED)
        self.ptt_hold_button.bind("<ButtonPress-1>", self._handle_ptt_press)
        self.ptt_hold_button.bind("<ButtonRelease-1>", self._handle_ptt_release)
        self.ptt_hold_button.bind("<FocusOut>", self._handle_ptt_release)
        self.ptt_hold_button.pack(side=tk.LEFT, padx=(0, 8))

        self.options_button = self._make_button(
            btn_inner, "⚙ Options", command=self.open_options
        )
        self.options_button.pack(side=tk.LEFT)

        # Transcript log
        self.transcript_area = scrolledtext.ScrolledText(
            parent,
            wrap=tk.WORD,
            state="disabled",
            height=14,
            bg=self.CANVAS_BG,
            fg=self.TEXT_FG,
            insertbackground=self.FG,
            font=self.MONO_FONT,
            borderwidth=0,
            highlightthickness=1,
            highlightbackground=self.BORDER_FG,
            highlightcolor=self.DIM_FG,
            padx=10,
            pady=8,
        )
        self.transcript_area.tag_configure("speaker_user", foreground=self.USER_FG)
        self.transcript_area.tag_configure("speaker_ai", foreground=self.FG)
        self.transcript_area.tag_configure("speaker_coder", foreground=self.CODER_FG)
        self.transcript_area.tag_configure("speaker_reminder", foreground=self.WARN_FG)
        self.transcript_area.pack(padx=12, pady=(2, 8), fill=tk.BOTH, expand=True)

        # Text input bar + Send button
        input_frame = tk.Frame(parent, bg=self.BG)
        input_frame.pack(padx=12, pady=(0, 12), fill=tk.X)

        self.text_input = tk.Entry(
            input_frame,
            font=self.MONO_FONT,
            bg=self.SURFACE_BG,
            fg=self.TEXT_FG,
            insertbackground=self.FG,
            borderwidth=0,
            highlightthickness=1,
            highlightbackground=self.BORDER_FG,
            highlightcolor=self.DIM_FG,
        )
        self.text_input.bind("<Return>", self._handle_send_event)
        self.text_input.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=6, padx=(0, 8))

        self.send_button = self._make_button(
            input_frame, "Send", command=self._submit_text
        )
        self.send_button.pack(side=tk.RIGHT)

        self._sync_setup_banner()

    def _build_dev_ui(self, parent):
        self.dev_paned = tk.PanedWindow(
            parent,
            orient=tk.HORIZONTAL,
            bg=self.BORDER_FG,
            sashwidth=4,
            sashrelief=tk.FLAT,
            borderwidth=0,
        )
        self.dev_paned.pack(fill=tk.BOTH, expand=True, padx=12, pady=(8, 12))

        self.dev_sidebar = tk.Frame(
            self.dev_paned,
            bg=self.SURFACE_BG,
            highlightthickness=1,
            highlightbackground=self.BORDER_FG,
            width=270,
        )
        self.dev_main = tk.Frame(self.dev_paned, bg=self.BG)

        self.dev_paned.add(self.dev_sidebar, minsize=220, width=270)
        self.dev_paned.add(self.dev_main, minsize=520, stretch="always")

        self._build_dev_sidebar(self.dev_sidebar)
        self._build_dev_main(self.dev_main)
        self._apply_ptt_mode_ui(self._ptt_enabled)

    def _build_dev_sidebar(self, sidebar):
        # --- Projects Section ---
        proj_section = tk.Frame(sidebar, bg=self.SURFACE_BG, padx=10, pady=10)
        proj_section.pack(fill=tk.BOTH, expand=True)

        proj_hdr = tk.Frame(proj_section, bg=self.SURFACE_BG)
        proj_hdr.pack(fill=tk.X, pady=(0, 6))

        tk.Label(
            proj_hdr,
            text=self._fmt("PROJECTS"),
            font=(self._mono_family, 9, "bold"),
            bg=self.SURFACE_BG,
            fg=self.MUTED_FG,
        ).pack(side=tk.LEFT)

        self.dev_open_folder_btn = self._make_button(
            proj_hdr,
            "Open Folder...",
            command=self._handle_dev_open_folder,
            font=(self._mono_family, 8, "bold"),
            padx=8,
            pady=2,
        )
        self.dev_open_folder_btn.pack(side=tk.RIGHT)

        self.dev_project_var = tk.StringVar(
            value=os.path.basename(self._dev_active_project.rstrip("\\/")) or self._dev_active_project
        )
        self.dev_project_combo = ttk.Combobox(
            proj_section,
            textvariable=self.dev_project_var,
            values=[self._dev_active_project] if self._dev_active_project else [],
            state="readonly",
            style="Mave.TCombobox",
            font=self.SMALL_FONT,
        )
        self.dev_project_combo.bind("<<ComboboxSelected>>", self._handle_dev_project_selected)
        self.dev_project_combo.pack(fill=tk.X, pady=(0, 4))

        self.dev_project_path_label = tk.Label(
            proj_section,
            text=self._fmt(self._dev_active_project),
            font=(self._mono_family, 8),
            bg=self.SURFACE_BG,
            fg=self.DIM_FG,
            anchor="w",
        )
        self.dev_project_path_label.pack(fill=tk.X, pady=(0, 8))

        files_hdr = tk.Frame(proj_section, bg=self.SURFACE_BG)
        files_hdr.pack(fill=tk.X, pady=(0, 4))
        tk.Label(
            files_hdr,
            text=self._fmt("PROJECT FILES"),
            font=(self._mono_family, 8, "bold"),
            bg=self.SURFACE_BG,
            fg=self.MUTED_FG,
        ).pack(side=tk.LEFT)
        self.dev_refresh_tree_btn = self._make_button(
            files_hdr,
            "Refresh",
            command=lambda: self._populate_dev_file_tree(self._dev_active_project),
            font=(self._mono_family, 8, "bold"),
            padx=6,
            pady=1,
        )
        self.dev_refresh_tree_btn.pack(side=tk.RIGHT)

        tree_wrap = tk.Frame(
            proj_section,
            bg=self.CANVAS_BG,
            highlightthickness=1,
            highlightbackground=self.BORDER_FG,
        )
        tree_wrap.pack(fill=tk.BOTH, expand=True)

        self.dev_file_tree = ttk.Treeview(
            tree_wrap,
            show="tree",
            selectmode="browse",
            style="Mave.Treeview",
        )
        tree_yscroll = ttk.Scrollbar(
            tree_wrap,
            orient="vertical",
            command=self.dev_file_tree.yview,
            style="Mave.Vertical.TScrollbar",
        )
        self.dev_file_tree.configure(yscrollcommand=tree_yscroll.set)
        self.dev_file_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        tree_yscroll.pack(side=tk.RIGHT, fill=tk.Y)

        self.dev_file_tree.bind("<Double-1>", self._handle_dev_file_double_click)

        def _on_tree_wheel(event):
            step = self._scroll_units_from_event(event)
            if step:
                try:
                    self.dev_file_tree.yview_scroll(step, "units")
                except tk.TclError:
                    pass
                return "break"
            return None

        self._bind_mousewheel_widget(self.dev_file_tree, _on_tree_wheel)

        # Divider
        tk.Frame(sidebar, bg=self.BORDER_FG, height=1).pack(fill=tk.X)

        # --- Conversations Section ---
        conv_section = tk.Frame(sidebar, bg=self.SURFACE_BG, padx=10, pady=10, height=230)
        conv_section.pack(fill=tk.BOTH, expand=False)
        conv_section.pack_propagate(False)

        conv_hdr = tk.Frame(conv_section, bg=self.SURFACE_BG)
        conv_hdr.pack(fill=tk.X, pady=(0, 6))

        tk.Label(
            conv_hdr,
            text=self._fmt("CONVERSATIONS"),
            font=(self._mono_family, 9, "bold"),
            bg=self.SURFACE_BG,
            fg=self.MUTED_FG,
        ).pack(side=tk.LEFT)

        self.dev_new_chat_btn = self._make_button(
            conv_hdr,
            "+ New Chat",
            command=self._handle_dev_new_chat,
            font=(self._mono_family, 8, "bold"),
            padx=8,
            pady=2,
        )
        self.dev_new_chat_btn.pack(side=tk.RIGHT)

        conv_wrap = tk.Frame(
            conv_section,
            bg=self.CANVAS_BG,
            highlightthickness=1,
            highlightbackground=self.BORDER_FG,
        )
        conv_wrap.pack(fill=tk.BOTH, expand=True)

        self.dev_conv_canvas = tk.Canvas(
            conv_wrap, bg=self.CANVAS_BG, highlightthickness=0, borderwidth=0
        )
        conv_scroll = ttk.Scrollbar(
            conv_wrap,
            orient="vertical",
            command=self.dev_conv_canvas.yview,
            style="Mave.Vertical.TScrollbar",
        )
        self.dev_conv_list_frame = tk.Frame(self.dev_conv_canvas, bg=self.CANVAS_BG, padx=4, pady=4)
        self._dev_conv_window_id = self.dev_conv_canvas.create_window(
            (0, 0), window=self.dev_conv_list_frame, anchor="nw"
        )
        self.dev_conv_canvas.configure(yscrollcommand=conv_scroll.set)

        self.dev_conv_list_frame.bind(
            "<Configure>",
            lambda _e: self.dev_conv_canvas.configure(
                scrollregion=self.dev_conv_canvas.bbox("all")
            ),
        )
        self.dev_conv_canvas.bind(
            "<Configure>",
            lambda e: self.dev_conv_canvas.itemconfigure(
                self._dev_conv_window_id, width=e.width
            ),
        )

        def _on_conv_wheel(event):
            try:
                if not self.dev_conv_canvas.winfo_exists():
                    return
                bbox = self.dev_conv_canvas.bbox("all")
                if not bbox or (bbox[3] - bbox[1]) <= max(1, self.dev_conv_canvas.winfo_height()):
                    return
                step = self._scroll_units_from_event(event)
                if step:
                    self.dev_conv_canvas.yview_scroll(step, "units")
            except tk.TclError:
                pass

        self._dev_conv_wheel_handler = _on_conv_wheel
        self._bind_mousewheel_widget(self.dev_conv_canvas, _on_conv_wheel)
        self._bind_mousewheel_widget(self.dev_conv_list_frame, _on_conv_wheel)

        self.dev_conv_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        conv_scroll.pack(side=tk.RIGHT, fill=tk.Y)

    def _build_dev_main(self, main):
        # --- Dev Toolbar ---
        self.dev_toolbar = tk.Frame(
            main,
            bg=self.SURFACE_BG,
            highlightthickness=1,
            highlightbackground=self.BORDER_FG,
            padx=10,
            pady=8,
        )
        self.dev_toolbar.pack(fill=tk.X, padx=(8, 0), pady=(0, 8))

        title_col = tk.Frame(self.dev_toolbar, bg=self.SURFACE_BG)
        title_col.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self.dev_conv_title_label = tk.Label(
            title_col,
            text=self._fmt(self._dev_conv_title),
            font=(self._mono_family, 11, "bold"),
            bg=self.SURFACE_BG,
            fg=self.TEXT_FG,
            anchor="w",
        )
        self.dev_conv_title_label.pack(fill=tk.X)

        voice_bar = tk.Frame(self.dev_toolbar, bg=self.SURFACE_BG)
        voice_bar.pack(side=tk.RIGHT)

        self.dev_voice_canvas = tk.Canvas(
            voice_bar,
            width=76,
            height=26,
            bg=self.CANVAS_BG,
            highlightthickness=1,
            highlightbackground=self.BORDER_FG,
            borderwidth=0,
        )
        self.dev_voice_canvas.pack(side=tk.LEFT, padx=(0, 6))

        self.dev_voice_badge = tk.Label(
            voice_bar,
            text="LISTENING",
            font=(self._mono_family, 8, "bold"),
            bg=self.ELEVATED_BG,
            fg=self.DIM_FG,
            highlightthickness=1,
            highlightbackground=self.BORDER_FG,
            padx=6,
            pady=3,
        )
        self.dev_voice_badge.pack(side=tk.LEFT, padx=(0, 6))

        self.dev_mic_button = self._make_button(
            voice_bar,
            "🎤 Mute",
            command=self._handle_mic_toggle,
            font=(self._mono_family, 8, "bold"),
            padx=7,
            pady=3,
        )
        self.dev_mic_button.pack(side=tk.LEFT, padx=(0, 4))

        self.dev_ptt_toggle_button = self._make_button(
            voice_bar,
            "PTT: OFF",
            command=self._handle_ptt_toggle,
            font=(self._mono_family, 8, "bold"),
            padx=7,
            pady=3,
        )
        self.dev_ptt_toggle_button.pack(side=tk.LEFT, padx=(0, 4))

        self.dev_ptt_hold_button = self._make_button(
            voice_bar,
            self._ptt_hold_button_text(),
            font=(self._mono_family, 8, "bold"),
            padx=7,
            pady=3,
        )
        self.dev_ptt_hold_button.config(state=tk.DISABLED)
        self.dev_ptt_hold_button.bind("<ButtonPress-1>", self._handle_ptt_press)
        self.dev_ptt_hold_button.bind("<ButtonRelease-1>", self._handle_ptt_release)
        self.dev_ptt_hold_button.bind("<FocusOut>", self._handle_ptt_release)
        self.dev_ptt_hold_button.pack(side=tk.LEFT, padx=(0, 4))

        self.dev_options_button = self._make_button(
            voice_bar,
            "⚙ Options",
            command=self.open_options,
            font=(self._mono_family, 8, "bold"),
            padx=7,
            pady=3,
        )
        self.dev_options_button.pack(side=tk.LEFT)

        # --- Chat Feed ---
        chat_wrap = tk.Frame(main, bg=self.BG)
        chat_wrap.pack(fill=tk.BOTH, expand=True, padx=(8, 0), pady=(0, 6))

        self.dev_chat_area = scrolledtext.ScrolledText(
            chat_wrap,
            wrap=tk.WORD,
            state="disabled",
            bg=self.CANVAS_BG,
            fg=self.TEXT_FG,
            insertbackground=self.FG,
            font=self.MONO_FONT,
            borderwidth=0,
            highlightthickness=1,
            highlightbackground=self.BORDER_FG,
            highlightcolor=self.DIM_FG,
            padx=12,
            pady=10,
        )
        self.dev_chat_area.tag_configure(
            "dev_role_user",
            foreground=self.USER_FG,
            font=(self._mono_family, 10, "bold"),
            spacing1=8,
            spacing3=2,
        )
        self.dev_chat_area.tag_configure(
            "dev_role_ai",
            foreground=self.FG,
            font=(self._mono_family, 10, "bold"),
            spacing1=8,
            spacing3=2,
        )
        self.dev_chat_area.tag_configure(
            "dev_role_system",
            foreground=self.WARN_FG,
            font=(self._mono_family, 10, "bold"),
            spacing1=6,
            spacing3=2,
        )
        self.dev_chat_area.tag_configure(
            "dev_meta",
            foreground=self.MUTED_FG,
            font=self.SMALL_FONT,
        )
        self.dev_chat_area.tag_configure(
            "dev_body",
            foreground=self.TEXT_FG,
            font=self.MONO_FONT,
            spacing3=4,
        )
        self.dev_chat_area.tag_configure(
            "dev_code_header",
            background=self.ELEVATED_BG,
            foreground=self.MUTED_FG,
            font=(self._mono_family, 8, "bold"),
            lmargin1=14,
            lmargin2=14,
            rmargin=14,
            spacing1=4,
        )
        self.dev_chat_area.tag_configure(
            "dev_code",
            background=self.CODE_BG,
            foreground=self.CODE_FG,
            font=(self._mono_family, 10),
            lmargin1=14,
            lmargin2=14,
            rmargin=14,
            spacing1=2,
            spacing3=4,
        )
        self.dev_chat_area.tag_configure(
            "dev_modified_badge",
            background=self.BADGE_BG,
            foreground=self.FG,
            font=(self._mono_family, 9, "bold"),
            lmargin1=8,
            lmargin2=8,
            spacing1=3,
            spacing3=4,
        )
        self.dev_chat_area.pack(fill=tk.BOTH, expand=True)

        # Live Dev Status Bar
        self.dev_status_bar = tk.Frame(
            main,
            bg=self.SURFACE_BG,
            highlightthickness=1,
            highlightbackground=self.BORDER_FG,
            padx=10,
            pady=4,
        )
        self.dev_status_bar.pack(fill=tk.X, padx=(8, 0), pady=(0, 6))

        self.dev_status_dot = tk.Label(
            self.dev_status_bar,
            text="*",
            font=(self._mono_family, 10, "bold"),
            bg=self.SURFACE_BG,
            fg=self.DIM_FG,
        )
        self.dev_status_dot.pack(side=tk.LEFT, padx=(0, 6))

        self.dev_status_label = tk.Label(
            self.dev_status_bar,
            text=self._fmt("Ready"),
            font=self.SMALL_FONT,
            bg=self.SURFACE_BG,
            fg=self.MUTED_FG,
            anchor="w",
        )
        self.dev_status_label.pack(side=tk.LEFT, fill=tk.X, expand=True)

        # --- Antigravity-style Composer ---
        self.dev_composer = tk.Frame(
            main,
            bg=self.SURFACE_BG,
            highlightthickness=1,
            highlightbackground=self.BORDER_FG,
            padx=10,
            pady=8,
        )
        self.dev_composer.pack(fill=tk.X, padx=(8, 0))

        composer_top = tk.Frame(self.dev_composer, bg=self.SURFACE_BG)
        composer_top.pack(fill=tk.X)

        self.dev_composer_input = tk.Text(
            composer_top,
            height=3,
            wrap=tk.WORD,
            bg=self.CANVAS_BG,
            fg=self.TEXT_FG,
            insertbackground=self.FG,
            font=self.MONO_FONT,
            borderwidth=0,
            highlightthickness=1,
            highlightbackground=self.BORDER_FG,
            highlightcolor=self.DIM_FG,
            padx=8,
            pady=6,
        )
        self.dev_composer_input.bind("<Return>", self._handle_dev_send_event)
        self.dev_composer_input.bind("<Shift-Return>", self._handle_dev_shift_return)
        self.dev_composer_input.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 8))

        self.dev_send_button = self._make_button(
            composer_top,
            "Send",
            command=self._submit_dev_text,
            padx=14,
            pady=8,
        )
        self.dev_send_button.pack(side=tk.RIGHT, anchor="s")

        # Inline Selector Row (Project | Model | Effort | Permission)
        self.dev_selector_row = tk.Frame(self.dev_composer, bg=self.SURFACE_BG)
        self.dev_selector_row.pack(fill=tk.X, pady=(8, 0))

        # 1. Project selector button
        tk.Label(
            self.dev_selector_row,
            text="Project:",
            font=(self._mono_family, 8, "bold"),
            bg=self.SURFACE_BG,
            fg=self.MUTED_FG,
        ).pack(side=tk.LEFT, padx=(0, 4))

        proj_name = os.path.basename(self._dev_active_project.rstrip("\\/")) or self._dev_active_project
        self.dev_composer_project_btn = self._make_button(
            self.dev_selector_row,
            proj_name,
            command=self._handle_dev_open_folder,
            font=(self._mono_family, 8, "bold"),
            padx=8,
            pady=2,
        )
        self.dev_composer_project_btn.pack(side=tk.LEFT, padx=(0, 10))

        # 2. Coding Model dropdown
        tk.Label(
            self.dev_selector_row,
            text="Model:",
            font=(self._mono_family, 8, "bold"),
            bg=self.SURFACE_BG,
            fg=self.MUTED_FG,
        ).pack(side=tk.LEFT, padx=(0, 4))

        self.dev_model_var = tk.StringVar(value=self._coding_model)
        coding_vals = list(dict.fromkeys([*config.CODING_MODELS, self._coding_model]))
        self.dev_model_combo = ttk.Combobox(
            self.dev_selector_row,
            textvariable=self.dev_model_var,
            values=coding_vals,
            state="normal",
            width=22,
            style="Mave.TCombobox",
            font=(self._mono_family, 8),
        )
        self.dev_model_combo.bind("<<ComboboxSelected>>", self._handle_dev_model_selected)
        self.dev_model_combo.bind("<Return>", self._handle_dev_model_selected)
        self.dev_model_combo.bind("<FocusOut>", self._handle_dev_model_selected)
        self.dev_model_combo.pack(side=tk.LEFT, padx=(0, 10))

        # 3. Effort selector
        tk.Label(
            self.dev_selector_row,
            text="Effort:",
            font=(self._mono_family, 8, "bold"),
            bg=self.SURFACE_BG,
            fg=self.MUTED_FG,
        ).pack(side=tk.LEFT, padx=(0, 4))

        self.dev_effort_var = tk.StringVar(value=self._effort_to_label(self._coding_effort))
        self.dev_effort_combo = ttk.Combobox(
            self.dev_selector_row,
            textvariable=self.dev_effort_var,
            values=["Low", "Medium", "High"],
            state="readonly",
            width=8,
            style="Mave.TCombobox",
            font=(self._mono_family, 8),
        )
        self.dev_effort_combo.bind("<<ComboboxSelected>>", self._handle_dev_effort_selected)
        self.dev_effort_combo.pack(side=tk.LEFT, padx=(0, 10))

        # 4. Permission selector
        tk.Label(
            self.dev_selector_row,
            text="Permission:",
            font=(self._mono_family, 8, "bold"),
            bg=self.SURFACE_BG,
            fg=self.MUTED_FG,
        ).pack(side=tk.LEFT, padx=(0, 4))

        self.dev_permission_var = tk.StringVar(
            value=self._permission_to_label(self._access_mode)
        )
        perm_values = [
            access_control.ACCESS_MODE_LABELS.get(m, m)
            for m in access_control.ACCESS_MODES
        ]
        self.dev_permission_combo = ttk.Combobox(
            self.dev_selector_row,
            textvariable=self.dev_permission_var,
            values=perm_values,
            state="readonly",
            width=15,
            style="Mave.TCombobox",
            font=(self._mono_family, 8),
        )
        self.dev_permission_combo.bind("<<ComboboxSelected>>", self._handle_dev_permission_selected)
        self.dev_permission_combo.pack(side=tk.LEFT)

        self.render_dev_conversation(None)
        self._populate_dev_file_tree(self._dev_active_project)

    def _build_summary_text(self):
        mode_label = access_control.ACCESS_MODE_LABELS.get(
            self._access_mode, self._access_mode
        )
        return self._fmt(
            f"Live: {self._live_model} | Coder: {self._coding_model} "
            f"| Access: {mode_label} | Voice: {self._selected_voice}"
        )

    def _refresh_summary_label(self):
        if hasattr(self, "summary_label"):
            self.summary_label.config(text=self._build_summary_text())

    def _sync_setup_banner(self):
        if not hasattr(self, "setup_banner"):
            return
        if self._api_key_configured:
            if self.setup_banner.winfo_manager():
                self.setup_banner.pack_forget()
            if hasattr(self, "dev_status_label") and not self._dev_busy:
                try:
                    self.dev_status_dot.config(fg=self.DIM_FG)
                    self.dev_status_label.config(text=self._fmt("Ready"), fg=self.MUTED_FG)
                except tk.TclError:
                    pass
        else:
            if not self.setup_banner.winfo_manager():
                self.setup_banner.pack(
                    after=self.summary_label, pady=(0, 8), padx=12, fill=tk.X
                )
            if hasattr(self, "dev_status_label") and not self._dev_busy:
                try:
                    self.dev_status_dot.config(fg=self.WARN_FG)
                    self.dev_status_label.config(
                        text=self._fmt("GEMINI_API_KEY missing - open Options -> API Keys"),
                        fg=self.WARN_FG,
                    )
                except tk.TclError:
                    pass

    # --- Binding API ---

    def bind_mic_toggle(self, callback):
        """Wire the Mute/Unmute button to VoiceAssistant.toggle_mic."""
        self._on_mic_toggle = callback

    def bind_send_text(self, callback):
        """Wire text input submission to VoiceAssistant.send_text_message."""
        self._on_send_text = callback

    def bind_voice_change(self, callback):
        """Wire voice changes to VoiceAssistant.set_voice."""
        self._on_voice_change = callback

    def bind_device_change(self, callback):
        """Wire mic device changes to VoiceAssistant.set_input_device."""
        self._on_device_change = callback

    def bind_ptt_mode(self, callback):
        """Wire Push-to-Talk mode toggle to VoiceAssistant.set_ptt_mode."""
        self._on_ptt_mode = callback

    def bind_ptt_active(self, callback):
        """Wire Push-to-Talk press/release to VoiceAssistant.set_ptt_active."""
        self._on_ptt_active = callback

    def bind_shutdown(self, callback):
        """Wire window close cleanup to VoiceAssistant.shutdown."""
        self._on_shutdown = callback

    def bind_options_save(self, callback):
        """Wire Options dialog Save & Apply to persistence and runtime reload."""
        self._on_options_save = callback

    def bind_device_refresh(self, callback):
        """Wire Options mic device Refresh button to assistant.list_input_devices."""
        self._on_device_refresh = callback

    def bind_audio_level_provider(self, callback):
        """Wire real-time audio level polling -> (input_level, output_level, visual_state)."""
        self._audio_level_provider = callback

    def bind_settings_snapshot(self, callback):
        """Wire live runtime settings snapshot lookup for OptionsDialog initialization."""
        self._on_settings_snapshot = callback

    # --- Developer Mode Binding API ---

    def bind_mode_change(self, callback):
        """Wire Assistant/Developer mode switching to callback(mode)."""
        self._on_mode_change = callback

    def bind_dev_send(self, callback):
        """Wire Developer Mode composer send to callback(text)."""
        self._on_dev_send = callback

    def bind_dev_new_chat(self, callback):
        """Wire Developer Mode '+ New Chat' button to callback()."""
        self._on_dev_new_chat = callback

    def bind_dev_select_chat(self, callback):
        """Wire Developer Mode conversation selection to callback(conv_id)."""
        self._on_dev_select_chat = callback

    def bind_dev_delete_chat(self, callback):
        """Wire Developer Mode conversation delete button to callback(conv_id)."""
        self._on_dev_delete_chat = callback

    def bind_dev_project_change(self, callback):
        """Wire Developer Mode project selection/Open Folder to callback(project_dir)."""
        self._on_dev_project_change = callback

    def bind_dev_coding_model_change(self, callback):
        """Wire Developer Mode inline coding model selector to callback(model_name)."""
        self._on_dev_coding_model_change = callback

    def bind_dev_effort_change(self, callback):
        """Wire Developer Mode inline effort selector to callback(effort_level)."""
        self._on_dev_effort_change = callback

    def bind_dev_permission_change(self, callback):
        """Wire Developer Mode inline permission selector to callback(access_mode)."""
        self._on_dev_permission_change = callback

    # --- Mode Switching & Developer Mode UI Helpers ---

    def get_mode(self) -> str:
        """Return active UI mode ('assistant' or 'developer')."""
        return self._ui_mode

    def set_mode(self, mode: str):
        """Thread-safely switch between 'assistant' and 'developer' UI modes."""
        if self._closing:
            return
        norm = self._normalize_ui_mode(mode)
        if threading.current_thread() is threading.main_thread():
            self._apply_mode(norm, notify=False, resize=True)
        else:
            self.gui_queue.put(("set_mode", norm))

    def _handle_mode_click(self, mode: str):
        norm = self._normalize_ui_mode(mode)
        if norm == self._ui_mode:
            return
        self._apply_mode(norm, notify=True, resize=True)

    def _apply_mode(self, mode: str, notify: bool = False, resize: bool = True):
        norm = self._normalize_ui_mode(mode)
        self._ui_mode = norm

        if norm == "developer":
            if self.assistant_frame.winfo_manager():
                self.assistant_frame.pack_forget()
            if not self.dev_frame.winfo_manager():
                self.dev_frame.pack(fill=tk.BOTH, expand=True)
            if resize:
                try:
                    self.root.minsize(820, 560)
                    self.root.geometry("1040x720")
                except tk.TclError:
                    pass
            self.assistant_mode_button.config(
                bg=self.CANVAS_BG,
                fg=self.MUTED_FG,
                highlightbackground=self.BORDER_FG,
            )
            self.dev_mode_button.config(
                bg=self.ELEVATED_BG,
                fg=self.FG,
                highlightbackground=self.DIM_FG,
            )
            self.mode_hint_label.config(
                text=self._fmt("Antigravity Coding Workspace + Voice")
            )
        else:
            if self.dev_frame.winfo_manager():
                self.dev_frame.pack_forget()
            if not self.assistant_frame.winfo_manager():
                self.assistant_frame.pack(fill=tk.BOTH, expand=True)
            if resize:
                try:
                    self.root.minsize(520, 480)
                    self.root.geometry("680x640")
                except tk.TclError:
                    pass
            self.assistant_mode_button.config(
                bg=self.ELEVATED_BG,
                fg=self.FG,
                highlightbackground=self.DIM_FG,
            )
            self.dev_mode_button.config(
                bg=self.CANVAS_BG,
                fg=self.MUTED_FG,
                highlightbackground=self.BORDER_FG,
            )
            self.mode_hint_label.config(
                text=self._fmt("Voice & Personal Assistant")
            )

        if notify and self._on_mode_change is not None:
            try:
                self._on_mode_change(norm)
            except Exception as exc:
                print(f"[gui] mode change callback error: {exc}", flush=True)

    def _handle_dev_open_folder(self):
        initial = self._dev_active_project or self._workspace_dir or os.path.expanduser("~")
        try:
            chosen = filedialog.askdirectory(parent=self.root, initialdir=initial)
        except tk.TclError:
            chosen = ""
        if chosen:
            self._emit_dev_project_change(chosen)

    def _handle_dev_project_selected(self, _event=None):
        label = self.dev_project_var.get()
        path = self._dev_project_display_to_path.get(label, "")
        if path and path != self._dev_active_project:
            self._emit_dev_project_change(path)

    def _emit_dev_project_change(self, path: str):
        clean_path = os.path.abspath(os.path.expanduser(str(path)))
        self._apply_active_project_labels(clean_path)
        self._populate_dev_file_tree(clean_path)
        if self._on_dev_project_change is not None:
            try:
                self._on_dev_project_change(clean_path)
            except Exception as exc:
                print(f"[gui] project change error: {exc}", flush=True)

    def _apply_active_project_labels(self, project_dir: str):
        clean = str(project_dir or "").strip() or os.path.expanduser("~")
        self._dev_active_project = clean
        base = os.path.basename(clean.rstrip("\\/")) or clean
        if hasattr(self, "dev_project_path_label"):
            self.dev_project_path_label.config(text=self._fmt(clean))
        if hasattr(self, "dev_composer_project_btn"):
            self.dev_composer_project_btn.config(text=self._fmt(base))

    def _populate_dev_file_tree(self, project_dir=None, entries=None):
        if not hasattr(self, "dev_file_tree"):
            return
        try:
            if not self.dev_file_tree.winfo_exists():
                return
        except tk.TclError:
            return

        target_dir = project_dir if project_dir is not None else self._dev_active_project
        if entries is None:
            list_fn = getattr(tools_files, "list_project_tree", None)
            if callable(list_fn):
                try:
                    entries = list_fn(target_dir, max_depth=3, max_entries=300)
                except Exception:
                    entries = []
            else:
                entries = []

        for item_id in self.dev_file_tree.get_children():
            self.dev_file_tree.delete(item_id)
        self._dev_tree_paths.clear()

        if not entries:
            self.dev_file_tree.insert("", tk.END, text=self._fmt("(empty or restricted)"))
            return

        node_ids = {}
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or "")
            rel_path = str(entry.get("rel_path") or name).replace("\\", "/")
            abs_path = str(entry.get("abs_path") or "")
            is_dir = bool(entry.get("is_dir", False))
            depth = int(entry.get("depth", 0) or 0)
            if not name:
                continue

            parent_rel = rel_path.rsplit("/", 1)[0] if "/" in rel_path else ""
            parent_id = node_ids.get(parent_rel, "")
            label = f"[+] {name}/" if is_dir else f"    {name}"
            item_id = self.dev_file_tree.insert(
                parent_id,
                tk.END,
                text=self._fmt(label),
                open=(is_dir and depth == 0),
            )
            node_ids[rel_path] = item_id
            self._dev_tree_paths[item_id] = {
                "rel_path": rel_path,
                "abs_path": abs_path,
                "is_dir": is_dir,
            }

    def _handle_dev_file_double_click(self, _event=None):
        if not hasattr(self, "dev_file_tree") or not hasattr(self, "dev_composer_input"):
            return
        sel = self.dev_file_tree.selection()
        item_id = sel[0] if sel else self.dev_file_tree.focus()
        if not item_id:
            return
        info = self._dev_tree_paths.get(item_id)
        if not info or info.get("is_dir"):
            return
        insert_path = info.get("rel_path") or info.get("abs_path") or ""
        if not insert_path:
            return
        try:
            self.dev_composer_input.insert(tk.INSERT, f"{insert_path} ")
            self.dev_composer_input.focus_set()
        except tk.TclError:
            pass

    def _handle_dev_new_chat(self):
        if self._on_dev_new_chat is not None:
            try:
                self._on_dev_new_chat()
            except Exception as exc:
                print(f"[gui] new chat callback error: {exc}", flush=True)

    def _handle_dev_select_chat(self, conv_id: str):
        if self._on_dev_select_chat is not None:
            try:
                self._on_dev_select_chat(conv_id)
            except Exception as exc:
                print(f"[gui] select chat callback error: {exc}", flush=True)

    def _handle_dev_delete_chat(self, conv_id: str):
        if self._on_dev_delete_chat is not None:
            try:
                self._on_dev_delete_chat(conv_id)
            except Exception as exc:
                print(f"[gui] delete chat callback error: {exc}", flush=True)

    def _handle_dev_shift_return(self, _event=None):
        if hasattr(self, "dev_composer_input"):
            self.dev_composer_input.insert(tk.INSERT, "\n")
        return "break"

    def _handle_dev_send_event(self, event=None):
        if event is not None and (getattr(event, "state", 0) & 0x0001):
            return self._handle_dev_shift_return(event)
        self._submit_dev_text()
        return "break"

    def _submit_dev_text(self):
        if self._dev_busy or not hasattr(self, "dev_composer_input"):
            return
        text = self.dev_composer_input.get("1.0", tk.END).strip()
        if not text:
            return
        self.dev_composer_input.delete("1.0", tk.END)
        if self._on_dev_send is not None:
            try:
                self._on_dev_send(text)
            except Exception as exc:
                print(f"[gui] dev send callback error: {exc}", flush=True)
        else:
            self.append_dev_message("user", text)

    def update_coding_model_choices(self, coding_models):
        """Refresh Developer Mode's coding model dropdown options safely."""
        cleaned = [str(m).strip() for m in (coding_models or []) if str(m).strip()]
        self._discovered_coding_models = list(dict.fromkeys(cleaned))
        if hasattr(self, "dev_model_combo"):
            vals = list(
                dict.fromkeys(
                    [*config.CODING_MODELS, *self._discovered_coding_models, self._coding_model]
                )
            )
            try:
                self.dev_model_combo.config(values=[v for v in vals if v])
            except tk.TclError:
                pass

    def _handle_dev_model_selected(self, _event=None):
        if not hasattr(self, "dev_model_var"):
            return
        chosen = self.dev_model_var.get().strip()
        if not chosen or chosen == self._coding_model:
            return
        self._coding_model = chosen
        self._refresh_summary_label()
        if self._on_dev_coding_model_change is not None:
            try:
                self._on_dev_coding_model_change(chosen)
            except Exception as exc:
                print(f"[gui] coding model change error: {exc}", flush=True)

    def _handle_dev_effort_selected(self, _event=None):
        if not hasattr(self, "dev_effort_var"):
            return
        effort = self._normalize_effort(self.dev_effort_var.get())
        if effort == self._coding_effort:
            return
        self._coding_effort = effort
        if self._on_dev_effort_change is not None:
            try:
                self._on_dev_effort_change(effort)
            except Exception as exc:
                print(f"[gui] effort change error: {exc}", flush=True)

    def _handle_dev_permission_selected(self, _event=None):
        if not hasattr(self, "dev_permission_var"):
            return
        raw_label = self.dev_permission_var.get().strip()
        try:
            mode_key = access_control.normalize_access_mode(raw_label)
        except ValueError:
            return
        if mode_key == self._access_mode:
            return
        self._access_mode = mode_key
        access_control.set_access_mode(mode_key)
        self._refresh_summary_label()
        if self._on_dev_permission_change is not None:
            try:
                self._on_dev_permission_change(mode_key)
            except Exception as exc:
                print(f"[gui] permission change error: {exc}", flush=True)

    def refresh_dev_sidebar(
        self,
        projects=_UNSET,
        active_project=_UNSET,
        conversations=_UNSET,
        active_conv_id=_UNSET,
        tree_entries=_UNSET,
    ):
        """Thread-safely refresh the Developer Mode projects, file tree, and conversations sidebar."""
        if self._closing:
            return
        payload = {
            "projects": projects,
            "active_project": active_project,
            "conversations": conversations,
            "active_conv_id": active_conv_id,
            "tree_entries": tree_entries,
        }
        if threading.current_thread() is threading.main_thread():
            self._apply_refresh_dev_sidebar(payload)
        else:
            self.gui_queue.put(("dev_sidebar", payload))

    def _apply_refresh_dev_sidebar(self, payload: dict):
        if not hasattr(self, "dev_project_combo"):
            return
        prev_project = self._dev_active_project
        projects = payload.get("projects", _UNSET)
        active_project = payload.get("active_project", _UNSET)
        conversations = payload.get("conversations", _UNSET)
        active_conv_id = payload.get("active_conv_id", _UNSET)
        tree_entries = payload.get("tree_entries", _UNSET)

        if projects is not _UNSET:
            self._dev_projects = list(projects or [])
        if active_project is not _UNSET:
            self._apply_active_project_labels(active_project or os.path.expanduser("~"))
        if conversations is not _UNSET:
            self._dev_conversations = list(conversations or [])
        if active_conv_id is not _UNSET:
            self._dev_active_conv_id = active_conv_id

        # Populate recent projects combobox cleanly
        display_to_path = {}
        labels = []
        active_label = None
        seen_paths = set()
        candidates = list(self._dev_projects)
        if self._dev_active_project:
            norm_active = os.path.normcase(os.path.abspath(self._dev_active_project))
            if not any(
                os.path.normcase(os.path.abspath(str(p.get("path", "")))) == norm_active
                for p in candidates
                if isinstance(p, dict)
            ):
                candidates.insert(
                    0,
                    {
                        "path": self._dev_active_project,
                        "name": os.path.basename(self._dev_active_project.rstrip("\\/"))
                        or self._dev_active_project,
                    },
                )

        for item in candidates:
            if not isinstance(item, dict):
                continue
            p_path = str(item.get("path") or "").strip()
            if not p_path:
                continue
            norm_p = os.path.normcase(os.path.abspath(p_path))
            if norm_p in seen_paths:
                continue
            seen_paths.add(norm_p)
            p_name = str(item.get("name") or os.path.basename(p_path.rstrip("\\/")) or p_path)
            label = f"{p_name} — {p_path}"
            if label in display_to_path:
                label = p_path
            display_to_path[label] = p_path
            labels.append(label)
            if os.path.normcase(os.path.abspath(self._dev_active_project or "")) == norm_p:
                active_label = label

        self._dev_project_display_to_path = display_to_path
        self.dev_project_combo.config(values=labels)
        if active_label:
            self.dev_project_var.set(active_label)
        elif labels:
            self.dev_project_var.set(labels[0])

        # Refresh file tree when project changed or explicit entries supplied
        project_changed = (
            os.path.normcase(os.path.abspath(prev_project or ""))
            != os.path.normcase(os.path.abspath(self._dev_active_project or ""))
        )
        if tree_entries is not _UNSET:
            self._populate_dev_file_tree(self._dev_active_project, entries=tree_entries)
        elif project_changed or active_project is not _UNSET:
            self._populate_dev_file_tree(self._dev_active_project)

        # Rebuild conversation list
        self._rebuild_dev_conversation_list()
        if hasattr(self, "dev_conv_title_label"):
            matched_title = None
            if self._dev_active_conv_id:
                for conv in self._dev_conversations:
                    if isinstance(conv, dict) and conv.get("id") == self._dev_active_conv_id:
                        matched_title = str(conv.get("title") or "New Conversation")
                        break
            if matched_title is not None:
                self._dev_conv_title = matched_title
            elif not self._dev_active_conv_id:
                self._dev_conv_title = "New Conversation"
            self.dev_conv_title_label.config(text=self._fmt(self._dev_conv_title))

    def _rebuild_dev_conversation_list(self):
        if not hasattr(self, "dev_conv_list_frame"):
            return
        for child in self.dev_conv_list_frame.winfo_children():
            child.destroy()

        if not self._dev_conversations:
            empty_lbl = tk.Label(
                self.dev_conv_list_frame,
                text=self._fmt("No conversations in this project.\nClick '+ New Chat' to start."),
                font=self.SMALL_FONT,
                bg=self.CANVAS_BG,
                fg=self.MUTED_FG,
                justify=tk.LEFT,
                anchor="w",
                padx=6,
                pady=6,
            )
            empty_lbl.pack(fill=tk.X)
            self._bind_mousewheel_widget(empty_lbl, self._dev_conv_wheel_handler)
            return

        for conv in self._dev_conversations:
            if not isinstance(conv, dict):
                continue
            conv_id = str(conv.get("id") or "")
            if not conv_id:
                continue
            title = str(conv.get("title") or "New Conversation").strip() or "New Conversation"
            if len(title) > 28:
                title = title[:25].rstrip() + "..."
            is_active = conv_id == self._dev_active_conv_id

            row_bg = self.ELEVATED_BG if is_active else self.CANVAS_BG
            row_border = self.DIM_FG if is_active else self.BORDER_FG
            row = tk.Frame(
                self.dev_conv_list_frame,
                bg=row_bg,
                highlightthickness=1,
                highlightbackground=row_border,
                padx=6,
                pady=4,
            )
            row.pack(fill=tk.X, pady=(0, 4))

            title_lbl = tk.Label(
                row,
                text=self._fmt(title),
                font=(self._mono_family, 9, "bold" if is_active else "normal"),
                bg=row_bg,
                fg=self.FG if is_active else self.TEXT_FG,
                anchor="w",
                cursor="hand2",
            )
            title_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)
            title_lbl.bind("<Button-1>", lambda _e, cid=conv_id: self._handle_dev_select_chat(cid))
            row.bind("<Button-1>", lambda _e, cid=conv_id: self._handle_dev_select_chat(cid))

            del_btn = tk.Button(
                row,
                text="x",
                command=lambda cid=conv_id: self._handle_dev_delete_chat(cid),
                font=(self._mono_family, 8, "bold"),
                bg=row_bg,
                fg=self.MUTED_FG,
                activebackground=self.SURFACE_BG,
                activeforeground=self.ALERT_FG,
                borderwidth=0,
                highlightthickness=0,
                padx=4,
                pady=0,
                cursor="hand2",
            )
            del_btn.pack(side=tk.RIGHT)
            self._bind_mousewheel_widget(row, self._dev_conv_wheel_handler)

    def render_dev_conversation(self, conv):
        """Thread-safely render an entire Developer Mode conversation in the chat feed."""
        if self._closing:
            return
        if threading.current_thread() is threading.main_thread():
            self._apply_render_dev_conversation(conv)
        else:
            self.gui_queue.put(("dev_render_conv", conv))

    def _apply_render_dev_conversation(self, conv):
        if not hasattr(self, "dev_chat_area"):
            return
        try:
            self.dev_chat_area.config(state="normal")
            self.dev_chat_area.delete("1.0", tk.END)
            self._dev_has_messages = False

            if not conv or not isinstance(conv, dict):
                self._dev_active_conv_id = None
                self._dev_conv_title = "New Conversation"
                self.dev_conv_title_label.config(text=self._fmt(self._dev_conv_title))
                self._insert_dev_placeholder()
            else:
                self._dev_conv_title = str(conv.get("title") or "New Conversation")
                self.dev_conv_title_label.config(text=self._fmt(self._dev_conv_title))
                if conv.get("id"):
                    self._dev_active_conv_id = conv.get("id")
                if conv.get("project_dir"):
                    self._apply_active_project_labels(conv["project_dir"])
                messages = conv.get("messages") or []
                if not messages:
                    self._insert_dev_placeholder()
                else:
                    for msg in messages:
                        if isinstance(msg, dict):
                            self._insert_dev_message_to_widget(
                                role=msg.get("role", "assistant"),
                                content=msg.get("content", ""),
                                model=msg.get("model"),
                                effort=msg.get("effort"),
                                modified_files=msg.get("modified_files"),
                            )
            self.dev_chat_area.see(tk.END)
            self.dev_chat_area.config(state="disabled")
        except tk.TclError:
            pass

    def _insert_dev_placeholder(self):
        self.dev_chat_area.insert(
            tk.END,
            self._fmt(
                "Developer Mode Workspace\n"
                "- Select or open a project folder in the left sidebar.\n"
                "- Double-click any file in Project Files to insert its path.\n"
                "- Choose Model, Effort (Low/Medium/High), and Permission below.\n"
                "- Speak directly via Voice Controls above or type below (Shift+Enter for newline).\n"
            ),
            "dev_meta",
        )

    def append_dev_message(
        self,
        role: str,
        content: str,
        model: str = None,
        effort: str = None,
        modified_files=None,
    ):
        """Thread-safely append one message to the Developer Mode chat feed."""
        if self._closing:
            return
        payload = {
            "role": role,
            "content": content,
            "model": model,
            "effort": effort,
            "modified_files": list(modified_files or []),
        }
        if threading.current_thread() is threading.main_thread():
            self._apply_append_dev_message(payload)
        else:
            self.gui_queue.put(("dev_append_msg", payload))

    def _apply_append_dev_message(self, payload: dict):
        if not hasattr(self, "dev_chat_area"):
            return
        try:
            self.dev_chat_area.config(state="normal")
            if not self._dev_has_messages:
                self.dev_chat_area.delete("1.0", tk.END)
            self._insert_dev_message_to_widget(
                role=payload.get("role", "assistant"),
                content=payload.get("content", ""),
                model=payload.get("model"),
                effort=payload.get("effort"),
                modified_files=payload.get("modified_files"),
            )
            self.dev_chat_area.see(tk.END)
            self.dev_chat_area.config(state="disabled")
            if payload.get("modified_files"):
                self._populate_dev_file_tree(self._dev_active_project)
        except tk.TclError:
            pass

    def _insert_dev_message_to_widget(
        self,
        role: str,
        content: str,
        model: str = None,
        effort: str = None,
        modified_files=None,
    ):
        self._dev_has_messages = True
        norm_role = str(role or "assistant").strip().lower()
        if norm_role == "user":
            header_label = "YOU"
            header_tag = "dev_role_user"
        elif norm_role == "system":
            header_label = "SYSTEM"
            header_tag = "dev_role_system"
        else:
            header_label = "DEVELOPER AI"
            header_tag = "dev_role_ai"

        self.dev_chat_area.insert(tk.END, self._fmt(header_label), header_tag)
        meta_parts = []
        if model:
            meta_parts.append(str(model))
        if effort:
            meta_parts.append(f"effort: {self._effort_to_label(effort)}")
        if meta_parts:
            self.dev_chat_area.insert(
                tk.END, self._fmt(f"  [{' | '.join(meta_parts)}]"), "dev_meta"
            )
        self.dev_chat_area.insert(tk.END, "\n")

        self._insert_formatted_dev_content(str(content or ""))

        mods = [str(m) for m in (modified_files or []) if m]
        if mods:
            badge_text = "Modified: " + ", ".join(mods)
            self.dev_chat_area.insert(
                tk.END, self._fmt(f" {badge_text} \n"), "dev_modified_badge"
            )
        self.dev_chat_area.insert(tk.END, "\n")

    def _insert_formatted_dev_content(self, text: str):
        pos = 0
        for match in _CODE_FENCE_RE.finditer(text):
            before = text[pos : match.start()]
            if before:
                self.dev_chat_area.insert(tk.END, self._fmt(before), "dev_body")
                if not before.endswith("\n"):
                    self.dev_chat_area.insert(tk.END, "\n", "dev_body")
            lang = (match.group(1) or "").strip() or "code"
            code = match.group(2)
            self.dev_chat_area.insert(
                tk.END, self._fmt(f" [{lang}]\n"), "dev_code_header"
            )
            self.dev_chat_area.insert(
                tk.END,
                self._fmt(code if code.endswith("\n") else f"{code}\n"),
                "dev_code",
            )
            pos = match.end()

        tail = text[pos:]
        if tail:
            self.dev_chat_area.insert(tk.END, self._fmt(tail), "dev_body")
            if not tail.endswith("\n"):
                self.dev_chat_area.insert(tk.END, "\n", "dev_body")

    def set_dev_busy(self, busy: bool, status_text: str = ""):
        """Thread-safely set Developer Mode busy indicator and status line."""
        if self._closing:
            return
        payload = (bool(busy), str(status_text or ""))
        if threading.current_thread() is threading.main_thread():
            self._apply_dev_busy(*payload)
        else:
            self.gui_queue.put(("dev_busy", payload[0], payload[1]))

    def _apply_dev_busy(self, busy: bool, status_text: str = ""):
        self._dev_busy = bool(busy)
        if not hasattr(self, "dev_status_label"):
            return
        try:
            if self._dev_busy:
                label = status_text or f"Thinking ({self._effort_to_label(self._coding_effort)})..."
                self.dev_status_dot.config(fg=self.THINK_FG)
                self.dev_status_label.config(text=self._fmt(label), fg=self.THINK_FG)
                self.dev_send_button.config(state=tk.DISABLED, text="Working...")
            else:
                label = status_text or "Ready"
                self.dev_status_dot.config(fg=self.DIM_FG)
                self.dev_status_label.config(text=self._fmt(label), fg=self.MUTED_FG)
                self.dev_send_button.config(state=tk.NORMAL, text="Send")
        except tk.TclError:
            pass

    def _dev_voice_canvas_size(self):
        c = self.dev_voice_canvas
        try:
            w = int(c.winfo_width())
            h = int(c.winfo_height())
        except tk.TclError:
            return 76, 26
        if w <= 2:
            try:
                w = int(float(c.cget("width")))
            except (TypeError, ValueError, tk.TclError):
                w = 76
        if h <= 2:
            try:
                h = int(float(c.cget("height")))
            except (TypeError, ValueError, tk.TclError):
                h = 26
        return max(54, w), max(22, h)

    def _render_dev_voice_meter(self, input_level: float, output_level: float, visual_state: str):
        if not hasattr(self, "dev_voice_canvas"):
            return
        try:
            if not self.dev_voice_canvas.winfo_exists():
                return
        except tk.TclError:
            return

        state = str(visual_state or "listening").strip().lower()
        palette = {
            "speaking": self.FG,
            "user_speaking": self.USER_FG,
            "thinking": self.THINK_FG,
            "listening": self.DIM_FG,
            "muted": self.ALERT_FG,
            "setup": self.WARN_FG,
        }
        accent = palette.get(state, self.DIM_FG)

        in_lvl = _clamp_level(input_level)
        out_lvl = _clamp_level(output_level)
        in_alpha = 0.50 if in_lvl > self._dev_smooth_in else 0.22
        out_alpha = 0.50 if out_lvl > self._dev_smooth_out else 0.22
        self._dev_smooth_in += (in_lvl - self._dev_smooth_in) * in_alpha
        self._dev_smooth_out += (out_lvl - self._dev_smooth_out) * out_alpha

        phase_step = {
            "speaking": 0.28,
            "user_speaking": 0.24,
            "thinking": 0.19,
            "listening": 0.11,
            "muted": 0.05,
            "setup": 0.06,
        }.get(state, 0.11)
        self._dev_phase = (self._dev_phase + phase_step) % (2.0 * math.pi * 100.0)

        w, h = self._dev_voice_canvas_size()
        cy = h / 2.0
        pulse = 0.5 + 0.5 * math.sin(self._dev_phase * 1.55)
        is_active = state in ("speaking", "user_speaking", "thinking")

        try:
            c = self.dev_voice_canvas
            c.delete("all")
            border_mix = (0.45 + 0.40 * pulse) if is_active else (0.20 + 0.15 * pulse)
            c.configure(highlightbackground=_lerp_color(self.BORDER_FG, accent, border_mix))

            # Subtle baseline behind equalizer bars
            c.create_line(20, cy, w - 4, cy, fill=_lerp_color(self.CANVAS_BG, accent, 0.18), width=1)

            # Animated pulsing orb + reactive glow ring on the left
            orb_x = 11.0
            orb_y = cy
            if state == "speaking":
                active_lvl = max(self._dev_smooth_out, 0.18 + 0.08 * pulse)
                halo_r = 5.6 + 3.0 * active_lvl + 0.9 * pulse
                orb_r = 3.1 + 1.9 * active_lvl + 0.5 * pulse
            elif state == "user_speaking":
                active_lvl = max(self._dev_smooth_in, 0.18 + 0.08 * pulse)
                halo_r = 5.6 + 3.0 * active_lvl + 0.9 * pulse
                orb_r = 3.1 + 1.9 * active_lvl + 0.5 * pulse
            elif state == "thinking":
                active_lvl = 0.55
                orb_y = cy + math.sin(self._dev_phase * 2.1) * 2.0
                halo_r = 5.5 + 1.8 * pulse
                orb_r = 3.0 + 0.9 * pulse
            elif state == "listening":
                active_lvl = 0.22
                halo_r = 4.8 + 1.4 * pulse
                orb_r = 2.6 + 0.7 * pulse
            else:
                active_lvl = 0.10
                halo_r = 4.6 + 0.6 * pulse
                orb_r = 2.4 + 0.4 * pulse

            c.create_oval(
                orb_x - halo_r,
                orb_y - halo_r,
                orb_x + halo_r,
                orb_y + halo_r,
                outline=_lerp_color(self.CANVAS_BG, accent, 0.35 + 0.50 * active_lvl),
                width=1.5 if is_active else 1.0,
            )
            c.create_oval(
                orb_x - orb_r,
                orb_y - orb_r,
                orb_x + orb_r,
                orb_y + orb_r,
                fill=_lerp_color(self.CANVAS_BG, accent, 0.65 + 0.35 * pulse),
                outline="",
            )

            # Multi-bar phase-modulated equalizer bars
            num_bars = len(self._dev_meter_bars)
            bars_left = 22.0
            bars_span = max(24.0, w - bars_left - 5.0)
            slot_w = bars_span / max(1, num_bars)
            bar_w = max(2.5, min(4.5, slot_w * 0.56))
            max_half_h = max(6.0, (h - 6.0) * 0.5)

            scan_pos = 0.5 + 0.5 * math.sin(self._dev_phase * 1.25)
            center_idx = (num_bars - 1) / 2.0

            for idx in range(num_bars):
                if state == "speaking":
                    w1 = 0.5 + 0.5 * math.sin(self._dev_phase * 2.3 - idx * 0.68)
                    w2 = 0.5 + 0.5 * math.cos(self._dev_phase * 1.6 + idx * 0.92)
                    env = 1.0 - 0.32 * (abs(idx - center_idx) / max(1.0, center_idx))
                    target = min(1.0, active_lvl * env * (0.35 + 0.65 * (0.62 * w1 + 0.38 * w2)) * 1.45)
                elif state == "user_speaking":
                    wave = 0.5 + 0.5 * math.sin(self._dev_phase * 2.5 + idx * 0.60)
                    env = 0.58 + 0.42 * (1.0 - abs(idx - center_idx) / max(1.0, center_idx))
                    target = min(1.0, active_lvl * env * (0.35 + 0.65 * wave) * 1.4)
                elif state == "thinking":
                    norm_x = idx / max(1, num_bars - 1)
                    dist = (norm_x - scan_pos) / 0.24
                    target = 0.16 + 0.78 * math.exp(-(dist * dist))
                elif state == "listening":
                    wave = 0.5 + 0.5 * math.sin(self._dev_phase * 1.05 + idx * 0.52)
                    target = 0.14 + 0.26 * wave * (0.7 + 0.3 * pulse)
                else:
                    wave = 0.5 + 0.5 * math.sin(self._dev_phase * 0.8 + idx * 0.55)
                    target = 0.08 + 0.08 * wave

                self._dev_meter_bars[idx] = self._dev_meter_bars[idx] * 0.40 + target * 0.60
                amp = self._dev_meter_bars[idx]
                half_h = max(1.5, min(max_half_h, amp * max_half_h))
                bx = bars_left + (idx + 0.5) * slot_w
                col = _lerp_color(self.CANVAS_BG, accent, 0.28 + 0.72 * min(1.0, amp * 1.15))
                c.create_rectangle(
                    bx - bar_w / 2.0,
                    cy - half_h,
                    bx + bar_w / 2.0,
                    cy + half_h,
                    fill=col,
                    outline="",
                )
        except tk.TclError:
            pass

    def _update_state_pill(self, visual_state):
        if not hasattr(self, "state_pill") or self._closing:
            return
        badge_map = {
            "speaking": ("SPEAKING", self.FG, self.DIM_FG),
            "user_speaking": ("MIC LIVE", self.USER_FG, self.USER_FG),
            "thinking": ("THINKING", self.THINK_FG, self.THINK_FG),
            "listening": ("LISTENING", self.DIM_FG, self.BORDER_FG),
            "muted": ("MUTED", self.ALERT_FG, self.ALERT_FG),
            "setup": ("SETUP", self.WARN_FG, self.WARN_FG),
        }
        text, fg_col, border_col = badge_map.get(
            visual_state, ("LISTENING", self.DIM_FG, self.BORDER_FG)
        )
        if visual_state != self._last_visual_state or self.state_pill.cget("text") == "IDLE":
            self._last_visual_state = visual_state
            try:
                if self.state_pill.winfo_exists():
                    self.state_pill.config(
                        text=text, fg=fg_col, highlightbackground=border_col
                    )
            except tk.TclError:
                pass
        if hasattr(self, "dev_voice_badge"):
            try:
                if self.dev_voice_badge.winfo_exists():
                    self.dev_voice_badge.config(
                        text=text, fg=fg_col, highlightbackground=border_col
                    )
            except tk.TclError:
                pass

    def _animate_visualizer(self):
        self._anim_after_id = None
        if self._closing:
            return
        try:
            if not self.root.winfo_exists():
                return
        except tk.TclError:
            return

        input_level = 0.0
        output_level = 0.0
        if not self._api_key_configured:
            visual_state = "setup"
        elif self._mic_muted:
            visual_state = "muted"
        elif self._ptt_held:
            visual_state = "user_speaking"
        else:
            visual_state = "listening"

        if self._audio_level_provider is not None:
            try:
                levels = self._audio_level_provider()
                if isinstance(levels, (tuple, list)) and len(levels) >= 3:
                    input_level, output_level, visual_state = (
                        levels[0],
                        levels[1],
                        levels[2],
                    )
            except Exception:
                pass

        norm_state = str(visual_state or "listening").strip().lower()
        try:
            if hasattr(self, "visualizer") and self.visualizer.winfo_exists():
                self.visualizer.update_levels(input_level, output_level, norm_state)
            self._render_dev_voice_meter(input_level, output_level, norm_state)
            self._update_state_pill(norm_state)
        except tk.TclError:
            pass
        finally:
            if not self._closing:
                try:
                    if self.root.winfo_exists():
                        self._anim_after_id = self.root.after(33, self._animate_visualizer)
                except tk.TclError:
                    self._anim_after_id = None

    # --- Options menu & helpers ---

    def refresh_input_devices(self):
        """Query available microphone devices via the bound callback or audio module."""
        if self._on_device_refresh is not None:
            devices = self._on_device_refresh()
        else:
            try:
                from audio import list_input_devices

                devices = list_input_devices()
            except Exception:
                devices = [(None, "System Default")]
        self._apply_devices(devices)
        return list(self._input_devices)

    def open_options(self, initial_tab=None):
        """Open the dark-themed Options dialog (or focus it if already open)."""
        if self._closing:
            return None
        if self._options_dialog is not None:
            try:
                if self._options_dialog.winfo_exists():
                    if initial_tab:
                        self._options_dialog.select_tab(initial_tab)
                    self._options_dialog.lift()
                    self._options_dialog.focus_force()
                    return self._options_dialog
            except tk.TclError:
                self._options_dialog = None

        current_settings = settings_store.load_settings(apply_to_config=False)
        current_settings["MAVE_VOICE_NAME"] = self._selected_voice
        current_settings["MAVE_INPUT_DEVICE"] = (
            "" if self._selected_device is None else str(self._selected_device)
        )
        current_settings["MAVE_LIVE_MODEL"] = self._live_model
        current_settings["MAVE_CODING_MODEL"] = self._coding_model
        current_settings["MAVE_CODING_EFFORT"] = self._coding_effort
        if self._workspace_dir:
            current_settings["MAVE_WORKSPACE_DIR"] = self._workspace_dir
        current_settings["MAVE_PTT_MODE"] = self._ptt_enabled
        current_settings["MAVE_PTT_SHORTCUT"] = self._ptt_shortcut
        current_settings["MAVE_ACCESS_MODE"] = access_control.get_access_mode()

        if self._on_settings_snapshot is not None:
            try:
                snapshot = self._on_settings_snapshot()
            except Exception:
                snapshot = None
            if isinstance(snapshot, dict):
                if snapshot.get("voice_name"):
                    current_settings["MAVE_VOICE_NAME"] = str(snapshot["voice_name"])
                elif snapshot.get("MAVE_VOICE_NAME"):
                    current_settings["MAVE_VOICE_NAME"] = str(snapshot["MAVE_VOICE_NAME"])

                if snapshot.get("live_model"):
                    current_settings["MAVE_LIVE_MODEL"] = str(snapshot["live_model"])
                elif snapshot.get("MAVE_LIVE_MODEL"):
                    current_settings["MAVE_LIVE_MODEL"] = str(snapshot["MAVE_LIVE_MODEL"])

                if snapshot.get("coding_model"):
                    current_settings["MAVE_CODING_MODEL"] = str(snapshot["coding_model"])
                elif snapshot.get("MAVE_CODING_MODEL"):
                    current_settings["MAVE_CODING_MODEL"] = str(snapshot["MAVE_CODING_MODEL"])

                if snapshot.get("coding_effort"):
                    current_settings["MAVE_CODING_EFFORT"] = self._normalize_effort(
                        snapshot["coding_effort"]
                    )
                elif snapshot.get("MAVE_CODING_EFFORT"):
                    current_settings["MAVE_CODING_EFFORT"] = self._normalize_effort(
                        snapshot["MAVE_CODING_EFFORT"]
                    )

                if "input_device" in snapshot:
                    dev = snapshot["input_device"]
                    current_settings["MAVE_INPUT_DEVICE"] = "" if dev is None else str(dev)
                elif "MAVE_INPUT_DEVICE" in snapshot:
                    dev = snapshot["MAVE_INPUT_DEVICE"]
                    current_settings["MAVE_INPUT_DEVICE"] = "" if dev is None else str(dev)

                if "ptt_mode" in snapshot:
                    current_settings["MAVE_PTT_MODE"] = bool(snapshot["ptt_mode"])
                elif "MAVE_PTT_MODE" in snapshot:
                    current_settings["MAVE_PTT_MODE"] = bool(snapshot["MAVE_PTT_MODE"])

                if "ptt_shortcut" in snapshot:
                    current_settings["MAVE_PTT_SHORTCUT"] = normalize_ptt_shortcut(
                        snapshot["ptt_shortcut"]
                    )
                elif "MAVE_PTT_SHORTCUT" in snapshot:
                    current_settings["MAVE_PTT_SHORTCUT"] = normalize_ptt_shortcut(
                        snapshot["MAVE_PTT_SHORTCUT"]
                    )

                if "barge_in_enabled" in snapshot:
                    current_settings["MAVE_BARGE_IN"] = bool(snapshot["barge_in_enabled"])
                elif "MAVE_BARGE_IN" in snapshot:
                    current_settings["MAVE_BARGE_IN"] = bool(snapshot["MAVE_BARGE_IN"])

                if "reminder_audio_enabled" in snapshot:
                    current_settings["MAVE_REMINDER_AUDIO"] = bool(
                        snapshot["reminder_audio_enabled"]
                    )
                elif "MAVE_REMINDER_AUDIO" in snapshot:
                    current_settings["MAVE_REMINDER_AUDIO"] = bool(
                        snapshot["MAVE_REMINDER_AUDIO"]
                    )

                if snapshot.get("access_mode"):
                    current_settings["MAVE_ACCESS_MODE"] = str(snapshot["access_mode"])
                elif snapshot.get("MAVE_ACCESS_MODE"):
                    current_settings["MAVE_ACCESS_MODE"] = str(snapshot["MAVE_ACCESS_MODE"])

                if snapshot.get("workspace_dir"):
                    current_settings["MAVE_WORKSPACE_DIR"] = str(snapshot["workspace_dir"])
                elif snapshot.get("MAVE_WORKSPACE_DIR"):
                    current_settings["MAVE_WORKSPACE_DIR"] = str(
                        snapshot["MAVE_WORKSPACE_DIR"]
                    )

        dialog = OptionsDialog(
            self,
            initial_settings=current_settings,
            devices=self._input_devices,
            on_save=self._handle_options_save,
            on_refresh_devices=self._on_device_refresh,
            initial_tab=initial_tab,
        )
        self._options_dialog = dialog
        return dialog

    def _handle_options_save(self, updates):
        if self._on_options_save is not None:
            self._on_options_save(updates)
        else:
            saved = settings_store.save_settings(updates)
            access_control.set_access_mode(
                saved.get("MAVE_ACCESS_MODE", config.ACCESS_MODE)
            )
            if self._on_voice_change is not None and updates.get("MAVE_VOICE_NAME"):
                self._on_voice_change(updates["MAVE_VOICE_NAME"])
            if self._on_device_change is not None:
                raw_dev = updates.get("MAVE_INPUT_DEVICE", "")
                self._on_device_change(config._parse_input_device(raw_dev))
            if self._on_ptt_mode is not None:
                self._on_ptt_mode(bool(updates.get("MAVE_PTT_MODE", False)))
            self._apply_settings_state(saved)

    # --- UI event handlers ---

    def _handle_mic_toggle(self):
        if self._on_mic_toggle is not None:
            self._on_mic_toggle()

    def _handle_send_event(self, _event):
        self._submit_text()
        return "break"

    def _submit_text(self):
        text = self.text_input.get().strip()
        if not text:
            return
        self.text_input.delete(0, tk.END)
        if self._on_send_text is not None:
            self._on_send_text(text)
        else:
            self.add_transcript("You", text)

    def _ptt_hold_button_text(self, active: bool = False) -> str:
        if active:
            return self._fmt("Talking...")
        if self._ptt_shortcut:
            return self._fmt(f"Hold to Talk [{self._ptt_shortcut}]")
        return self._fmt("Hold to Talk")

    def _apply_ptt_shortcut_ui(self, shortcut):
        self._ptt_shortcut = normalize_ptt_shortcut(shortcut)
        self._ptt_shortcut_parsed = parse_ptt_shortcut(self._ptt_shortcut)
        if not self._ptt_held:
            idle_label = self._ptt_hold_button_text(active=False)
            if hasattr(self, "ptt_hold_button"):
                try:
                    self.ptt_hold_button.config(text=idle_label)
                except tk.TclError:
                    pass
            if hasattr(self, "dev_ptt_hold_button"):
                try:
                    self.dev_ptt_hold_button.config(text=idle_label)
                except tk.TclError:
                    pass

    def _cancel_ptt_release_timer(self):
        if self._ptt_release_after_id is not None:
            try:
                self.root.after_cancel(self._ptt_release_after_id)
            except tk.TclError:
                pass
            self._ptt_release_after_id = None

    def _on_global_ptt_key_press(self, event=None):
        if self._closing or not self._ptt_enabled or self._ptt_shortcut_parsed is None:
            return None
        if self._options_dialog is not None and getattr(
            self._options_dialog, "_recording_ptt_key", False
        ):
            return None

        keysym = str(getattr(event, "keysym", "") or "").strip().lower()
        req_mods, req_key = self._ptt_shortcut_parsed
        if keysym != req_key or _event_modifiers(event) != req_mods:
            return None
        if not _is_ptt_shortcut_allowed_for_widget(
            getattr(event, "widget", None), self._ptt_shortcut_parsed
        ):
            return None

        # Linux X11 auto-repeat emits rapid KeyRelease + KeyPress while held;
        # cancel any pending debounced release so holding stays continuous.
        self._cancel_ptt_release_timer()
        self._ptt_key_pressed = True
        self._handle_ptt_press()
        return "break"

    def _on_global_ptt_key_release(self, event=None):
        if (
            self._closing
            or not self._ptt_held
            or not self._ptt_key_pressed
            or self._ptt_shortcut_parsed is None
        ):
            return None

        keysym = str(getattr(event, "keysym", "") or "").strip().lower()
        req_mods, req_key = self._ptt_shortcut_parsed
        mod_keysyms = set()
        if "Control" in req_mods:
            mod_keysyms.update({"control_l", "control_r"})
        if "Alt" in req_mods:
            mod_keysyms.update({"alt_l", "alt_r", "meta_l", "meta_r"})
        if "Shift" in req_mods:
            mod_keysyms.update({"shift_l", "shift_r"})

        if keysym != req_key and keysym not in mod_keysyms:
            return None

        self._cancel_ptt_release_timer()
        delay = max(0, int(getattr(self, "_ptt_release_delay_ms", 45) or 0))
        if delay <= 0:
            self._finalize_ptt_key_release()
            return None
        try:
            self._ptt_release_after_id = self.root.after(
                delay, self._finalize_ptt_key_release
            )
        except tk.TclError:
            self._finalize_ptt_key_release()
        return None

    def _finalize_ptt_key_release(self):
        self._ptt_release_after_id = None
        if not self._ptt_key_pressed:
            return
        self._ptt_key_pressed = False
        self._handle_ptt_release()

    def _handle_root_focus_out(self, event=None):
        if getattr(event, "widget", None) is self.root and self._ptt_key_pressed:
            self._cancel_ptt_release_timer()
            self._ptt_key_pressed = False
            self._handle_ptt_release()

    def _handle_ptt_toggle(self):
        self._ptt_enabled = not self._ptt_enabled
        self._apply_ptt_mode_ui(self._ptt_enabled)
        if self._on_ptt_mode is not None:
            self._on_ptt_mode(self._ptt_enabled)

    def _apply_ptt_mode_ui(self, enabled):
        self._ptt_enabled = bool(enabled)
        idle_label = self._ptt_hold_button_text(active=False)
        if self._ptt_enabled:
            self.ptt_toggle_button.config(text="PTT: ON", fg=self.WARN_FG)
            self.ptt_hold_button.config(
                state=tk.NORMAL, text=idle_label if not self._ptt_held else self._ptt_hold_button_text(True)
            )
            if hasattr(self, "dev_ptt_toggle_button"):
                self.dev_ptt_toggle_button.config(text="PTT: ON", fg=self.WARN_FG)
            if hasattr(self, "dev_ptt_hold_button"):
                self.dev_ptt_hold_button.config(
                    state=tk.NORMAL, text=idle_label if not self._ptt_held else self._ptt_hold_button_text(True)
                )
        else:
            self._cancel_ptt_release_timer()
            self._ptt_key_pressed = False
            self._ptt_held = False
            self.ptt_toggle_button.config(text="PTT: OFF", fg=self.FG)
            self.ptt_hold_button.config(
                state=tk.DISABLED, text=idle_label, bg=self.SURFACE_BG, fg=self.FG
            )
            if hasattr(self, "dev_ptt_toggle_button"):
                self.dev_ptt_toggle_button.config(text="PTT: OFF", fg=self.FG)
            if hasattr(self, "dev_ptt_hold_button"):
                self.dev_ptt_hold_button.config(
                    state=tk.DISABLED, text=idle_label, bg=self.SURFACE_BG, fg=self.FG
                )

    def _handle_ptt_press(self, _event=None):
        if not self._ptt_enabled or self._ptt_held:
            return
        self._ptt_held = True
        active_label = self._ptt_hold_button_text(active=True)
        self.ptt_hold_button.config(
            text=active_label, bg=self.DIM_FG, fg=self.BG
        )
        if hasattr(self, "dev_ptt_hold_button"):
            self.dev_ptt_hold_button.config(
                text=active_label, bg=self.DIM_FG, fg=self.BG
            )
        if self._on_ptt_active is not None:
            self._on_ptt_active(True)

    def _handle_ptt_release(self, _event=None):
        if not self._ptt_held:
            return
        self._ptt_held = False
        self._ptt_key_pressed = False
        idle_label = self._ptt_hold_button_text(active=False)
        self.ptt_hold_button.config(
            text=idle_label, bg=self.SURFACE_BG, fg=self.FG
        )
        if hasattr(self, "dev_ptt_hold_button"):
            self.dev_ptt_hold_button.config(
                text=idle_label, bg=self.SURFACE_BG, fg=self.FG
            )
        if self._on_ptt_active is not None:
            self._on_ptt_active(False)

    def _apply_mic_button_ui(self, muted: bool):
        self._mic_muted = bool(muted)
        if self._mic_muted:
            txt = self._fmt("🔇 Unmute")
            fg_col = self.ALERT_FG
        else:
            txt = self._fmt("🎤 Mute")
            fg_col = self.FG
        self.mic_button.config(text=txt, fg=fg_col)
        if hasattr(self, "dev_mic_button"):
            self.dev_mic_button.config(text=txt, fg=fg_col)

    # --- Thread-safe update methods ---

    def update_status(self, text):
        self.gui_queue.put(("status", text))

    def update_mic_button(self, muted):
        self.gui_queue.put(("mic_button", bool(muted)))

    def update_ptt_mode(self, enabled):
        self.gui_queue.put(("ptt_mode", bool(enabled)))

    def add_transcript(self, speaker, text):
        self.gui_queue.put(("transcript", speaker, text))

    def notify_reminder(self, description):
        """Play a gentle bell and flash the status bar visually for a due reminder."""
        self.gui_queue.put(("reminder", description))

    def set_input_devices(self, devices):
        """Update available microphone input devices for the Options menu."""
        self.gui_queue.put(("devices", list(devices or [])))

    def set_selected_voice(self, voice_name):
        self.gui_queue.put(("voice", voice_name))

    def update_settings_state(self, settings):
        """Sync main window summary, PTT state, and API key banner with saved settings."""
        if self._closing:
            return
        snapshot = dict(settings or {})
        if threading.current_thread() is threading.main_thread():
            self._apply_settings_state(snapshot)
        else:
            self.gui_queue.put(("settings_state", snapshot))

    def _apply_settings_state(self, settings):
        if "MAVE_VOICE_NAME" in settings and settings["MAVE_VOICE_NAME"]:
            self._selected_voice = str(settings["MAVE_VOICE_NAME"])
        if "MAVE_INPUT_DEVICE" in settings:
            self._selected_device = config._parse_input_device(settings["MAVE_INPUT_DEVICE"])
        if "MAVE_LIVE_MODEL" in settings and settings["MAVE_LIVE_MODEL"]:
            self._live_model = str(settings["MAVE_LIVE_MODEL"])
        if "MAVE_CODING_MODEL" in settings and settings["MAVE_CODING_MODEL"]:
            self._coding_model = str(settings["MAVE_CODING_MODEL"])
        if "MAVE_CODING_EFFORT" in settings and settings["MAVE_CODING_EFFORT"]:
            self._coding_effort = self._normalize_effort(settings["MAVE_CODING_EFFORT"])
        if "MAVE_ACCESS_MODE" in settings and settings["MAVE_ACCESS_MODE"]:
            try:
                self._access_mode = access_control.normalize_access_mode(
                    str(settings["MAVE_ACCESS_MODE"])
                )
            except ValueError:
                self._access_mode = access_control.get_access_mode()
        else:
            self._access_mode = access_control.get_access_mode()
        if "MAVE_WORKSPACE_DIR" in settings and settings["MAVE_WORKSPACE_DIR"]:
            self._workspace_dir = str(settings["MAVE_WORKSPACE_DIR"])
        if "GEMINI_API_KEY" in settings:
            self._api_key_configured = bool(str(settings["GEMINI_API_KEY"] or "").strip())
        else:
            self._api_key_configured = bool(getattr(config, "GEMINI_API_KEY", ""))
        if "MAVE_PTT_SHORTCUT" in settings:
            self._apply_ptt_shortcut_ui(settings["MAVE_PTT_SHORTCUT"])
        if "MAVE_PTT_MODE" in settings:
            self._apply_ptt_mode_ui(bool(settings["MAVE_PTT_MODE"]))

        # Keep Developer Mode inline selectors synced
        if hasattr(self, "dev_model_var"):
            self.dev_model_var.set(self._coding_model)
            vals = list(
                dict.fromkeys(
                    [*config.CODING_MODELS, *self._discovered_coding_models, self._coding_model]
                )
            )
            self.dev_model_combo.config(values=vals)
        if hasattr(self, "dev_effort_var"):
            self.dev_effort_var.set(self._effort_to_label(self._coding_effort))
        if hasattr(self, "dev_permission_var"):
            self.dev_permission_var.set(self._permission_to_label(self._access_mode))

        self._refresh_summary_label()
        self._sync_setup_banner()

    def _apply_devices(self, devices):
        self._input_devices = list(devices or [])
        options, mapping, _ = _format_device_options(self._input_devices)
        self._device_display_to_id = mapping
        if not self._input_devices:
            self._input_devices = [(None, "System Default")]
        if self._options_dialog is not None:
            try:
                if self._options_dialog.winfo_exists():
                    self._options_dialog.set_devices(self._input_devices, self._selected_device)
            except tk.TclError:
                pass
        return options

    # --- Thread-safe modal permission prompt ---

    def request_permission_prompt(self, action_title: str, detail: str = "") -> bool:
        """Prompt the user Yes/No safely from any worker thread via Tkinter main thread."""
        if self._closing:
            return False

        with self._permission_lock:
            if self._closing:
                return False

            if threading.current_thread() is threading.main_thread():
                return self._show_permission_dialog(action_title, detail)

            done_event = threading.Event()
            result_holder = {"approved": False}
            self._pending_permissions.append((done_event, result_holder))
            try:
                self.gui_queue.put(
                    ("permission_prompt", action_title, detail, done_event, result_holder)
                )
                while not done_event.wait(timeout=0.1):
                    if self._closing:
                        return False
                return bool(result_holder.get("approved", False))
            finally:
                try:
                    self._pending_permissions.remove((done_event, result_holder))
                except ValueError:
                    pass

    def _show_permission_dialog(self, action_title: str, detail: str = "") -> bool:
        if self._closing:
            return False

        try:
            self.root.bell()
        except tk.TclError:
            pass

        approved = False
        dlg = tk.Toplevel(self.root)
        self._active_permission_dialogs.add(dlg)
        dlg.title(self._fmt("Mave Permission Request"))
        dlg.geometry("480x260")
        dlg.minsize(380, 210)
        dlg.configure(bg=self.BG)
        try:
            dlg.transient(self.root)
        except tk.TclError:
            pass

        tk.Label(
            dlg,
            text=self._fmt("⚠️ Action Requires Permission"),
            font=(self._mono_family, 12, "bold"),
            bg=self.BG,
            fg=self.WARN_FG,
            anchor="w",
        ).pack(fill=tk.X, padx=14, pady=(12, 6))

        tk.Label(
            dlg,
            text=self._fmt(action_title),
            font=(self._mono_family, 10, "bold"),
            bg=self.BG,
            fg=self.TEXT_FG,
            wraplength=440,
            justify=tk.LEFT,
            anchor="w",
        ).pack(fill=tk.X, padx=14, pady=(0, 6))

        detail_box = scrolledtext.ScrolledText(
            dlg,
            wrap=tk.WORD,
            height=5,
            bg=self.SURFACE_BG,
            fg=self.TEXT_FG,
            font=self.SMALL_FONT,
            borderwidth=0,
            highlightthickness=1,
            highlightbackground=self.BORDER_FG,
        )
        detail_box.insert("1.0", self._fmt(detail or "No additional details."))
        detail_box.config(state="disabled")
        detail_box.pack(fill=tk.BOTH, expand=True, padx=14, pady=(0, 10))

        def _choose(val: bool):
            nonlocal approved
            approved = bool(val)
            try:
                dlg.destroy()
            except tk.TclError:
                pass

        btn_row = tk.Frame(dlg, bg=self.BG)
        btn_row.pack(fill=tk.X, padx=14, pady=(0, 12))

        deny_btn = self._make_button(btn_row, "Deny", command=lambda: _choose(False))
        deny_btn.config(fg=self.ALERT_FG)
        deny_btn.pack(side=tk.RIGHT)

        allow_btn = self._make_button(btn_row, "Allow", command=lambda: _choose(True))
        allow_btn.pack(side=tk.RIGHT, padx=(0, 8))

        dlg.protocol("WM_DELETE_WINDOW", lambda: _choose(False))
        dlg.bind("<Escape>", lambda _e: _choose(False))

        try:
            dlg.grab_set()
        except tk.TclError:
            pass
        try:
            deny_btn.focus_set()
        except tk.TclError:
            pass

        try:
            self.root.wait_window(dlg)
        except tk.TclError:
            return False
        finally:
            self._active_permission_dialogs.discard(dlg)

        return bool(approved and not self._closing)

    def _status_colors_for(self, clean_text):
        lower = clean_text.lower()
        if "reminder" in lower or "⚠" in clean_text or "[!]" in clean_text or "invalid" in lower:
            return self.WARN_FG, self.WARN_FG
        if "muted" in lower or "🔇" in clean_text or "[muted]" in lower:
            return self.ALERT_FG, self.ALERT_FG
        if "thinking" in lower or "⏳" in clean_text or "[...]" in clean_text:
            return self.THINK_FG, self.THINK_FG
        if "speaking" in lower or "🔊" in clean_text or "[ai]" in lower:
            return self.FG, self.FG
        if "ptt" in lower or "🎙" in clean_text or "[ptt]" in lower:
            return self.USER_FG, self.USER_FG
        return self.FG, self.DIM_FG

    def _trigger_reminder_alert(self, description):
        try:
            self.root.bell()
        except tk.TclError:
            pass
        try:
            self.status_label.config(
                text=self._fmt(f"🔔 Reminder: {description}"),
                fg=self.WARN_FG,
                highlightbackground=self.WARN_FG,
            )
        except tk.TclError:
            pass
        if self._reminder_reset_id is not None:
            try:
                self.root.after_cancel(self._reminder_reset_id)
            except tk.TclError:
                pass
        if not self._closing:
            try:
                self._reminder_reset_id = self.root.after(4000, self._restore_status_color)
            except tk.TclError:
                self._reminder_reset_id = None

    def _restore_status_color(self):
        self._reminder_reset_id = None
        if not self._closing:
            try:
                if self.status_label.winfo_exists():
                    self.status_label.config(fg=self.FG, highlightbackground=self.DIM_FG)
            except tk.TclError:
                pass

    def schedule_restart(self, main_script_path=None, delay_ms=1000):
        """Thread-safely show a restart notice, shut down cleanly, and relaunch Mave."""
        if self._closing:
            return
        delay = max(0, int(delay_ms or 0))
        if threading.current_thread() is threading.main_thread():
            self._apply_schedule_restart(main_script_path=main_script_path, delay_ms=delay)
        else:
            self.gui_queue.put(("schedule_restart", main_script_path, delay))

    def _apply_schedule_restart(self, main_script_path=None, delay_ms=1000):
        if self._closing:
            return
        notice = "Restarting Mave after self-heal..."
        try:
            if hasattr(self, "status_label") and self.status_label.winfo_exists():
                self.status_label.config(
                    text=self._fmt(f"⚠️ {notice}"),
                    fg=self.WARN_FG,
                    highlightbackground=self.WARN_FG,
                )
        except tk.TclError:
            pass
        self._apply_dev_busy(True, notice)

        if self._restart_after_id is not None:
            try:
                self.root.after_cancel(self._restart_after_id)
            except tk.TclError:
                pass
            self._restart_after_id = None

        delay = max(0, int(delay_ms or 0))
        try:
            self._restart_after_id = self.root.after(
                delay, lambda: self._execute_restart(main_script_path)
            )
        except tk.TclError:
            self._execute_restart(main_script_path)

    def _execute_restart(self, main_script_path=None):
        self._restart_after_id = None
        try:
            self._on_close()
        finally:
            if self_heal is not None and hasattr(self_heal, "restart_process"):
                self_heal.restart_process(main_script_path=main_script_path)

    def process_gui_queue(self):
        if self._closing:
            return
        try:
            while True:
                msg = self.gui_queue.get_nowait()
                kind = msg[0]
                if kind == "status":
                    clean_status = self._fmt(msg[1])
                    fg_col, border_col = self._status_colors_for(clean_status)
                    self.status_label.config(
                        text=clean_status,
                        fg=fg_col,
                        highlightbackground=border_col,
                    )
                elif kind == "mic_button":
                    self._apply_mic_button_ui(msg[1])
                elif kind == "ptt_mode":
                    self._apply_ptt_mode_ui(msg[1])
                elif kind == "set_mode":
                    self._apply_mode(msg[1], notify=False, resize=True)
                elif kind == "dev_sidebar":
                    self._apply_refresh_dev_sidebar(msg[1])
                elif kind == "dev_render_conv":
                    self._apply_render_dev_conversation(msg[1])
                elif kind == "dev_append_msg":
                    self._apply_append_dev_message(msg[1])
                elif kind == "dev_busy":
                    self._apply_dev_busy(msg[1], msg[2])
                elif kind == "transcript":
                    _, speaker, text = msg
                    clean_speaker = self._fmt(speaker)
                    clean_text = self._fmt(text)
                    tag = "speaker_ai"
                    lower_speaker = clean_speaker.lower()
                    if lower_speaker == "you":
                        tag = "speaker_user"
                    elif lower_speaker.startswith("coder"):
                        tag = "speaker_coder"
                    elif clean_text.startswith("(Reminder)") or lower_speaker == "reminder":
                        tag = "speaker_reminder"
                    self.transcript_area.config(state="normal")
                    self.transcript_area.insert(
                        tk.END, f"{clean_speaker}: {clean_text}\n", tag
                    )
                    self.transcript_area.see(tk.END)
                    self.transcript_area.config(state="disabled")
                elif kind == "reminder":
                    self._trigger_reminder_alert(msg[1])
                elif kind == "devices":
                    self._apply_devices(msg[1])
                elif kind == "voice":
                    voice_name = str(msg[1] or "").strip()
                    if voice_name:
                        self._selected_voice = voice_name
                        self._refresh_summary_label()
                elif kind == "settings_state":
                    self._apply_settings_state(msg[1])
                elif kind == "schedule_restart":
                    self._apply_schedule_restart(main_script_path=msg[1], delay_ms=msg[2])
                elif kind == "run_callback":
                    cb = msg[1]
                    if callable(cb):
                        cb()
                elif kind == "permission_prompt":
                    _, action_title, detail, done_event, result_holder = msg

                    def _run_prompt(
                        t=action_title, d=detail, ev=done_event, holder=result_holder
                    ):
                        try:
                            if self._closing:
                                holder["approved"] = False
                            else:
                                holder["approved"] = self._show_permission_dialog(t, d)
                        except Exception:
                            holder["approved"] = False
                        finally:
                            ev.set()

                    if not self._closing:
                        self.root.after(0, _run_prompt)
                    else:
                        result_holder["approved"] = False
                        done_event.set()
        except (queue.Empty, tk.TclError):
            pass
        finally:
            if not self._closing:
                try:
                    if self.root.winfo_exists():
                        self._after_id = self.root.after(100, self.process_gui_queue)
                except tk.TclError:
                    self._after_id = None

    def _on_close(self):
        if self._closing:
            return
        self._closing = True
        for ev, holder in list(self._pending_permissions):
            holder["approved"] = False
            ev.set()
        for dlg in list(self._active_permission_dialogs):
            try:
                if dlg.winfo_exists():
                    dlg.destroy()
            except tk.TclError:
                pass
        self._active_permission_dialogs.clear()
        if self._options_dialog is not None:
            try:
                if self._options_dialog.winfo_exists():
                    self._options_dialog._closed = True
                    self._options_dialog.destroy()
            except tk.TclError:
                pass
            self._options_dialog = None
        for attr in (
            "_anim_after_id",
            "_after_id",
            "_reminder_reset_id",
            "_ptt_release_after_id",
            "_restart_after_id",
        ):
            timer_id = getattr(self, attr, None)
            if timer_id is not None:
                try:
                    self.root.after_cancel(timer_id)
                except tk.TclError:
                    pass
                setattr(self, attr, None)
        if self._on_shutdown is not None:
            try:
                self._on_shutdown()
            except Exception as exc:
                print(f"[gui] shutdown error: {exc}", flush=True)
        try:
            self.root.destroy()
        except tk.TclError:
            pass
