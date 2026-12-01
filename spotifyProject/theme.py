"""Unified design system, color palette, typography, and vector icons for SpotiTool."""
from __future__ import annotations

import ctypes
import sys
from pathlib import Path
import customtkinter as ctk
from PIL import Image, ImageDraw, ImageTk

from .config import RESOURCE_DIR

# Use polygon corner rendering when private font shapes aren't available
try:
    if getattr(ctk.DrawEngine, "preferred_drawing_method", "") == "circle_shapes":
        ctk.DrawEngine.preferred_drawing_method = "polygon_shapes"
except Exception:
    pass

# ── Quiet Neutral Palette + Single Focal Accent: (Light, Dark) tuples ─────────
BG_APP = ("#F6F7F8", "#0E1012")
BG_SURFACE = ("#FFFFFF", "#15171A")
BG_CARD = ("#F0F2F4", "#1C1F24")
BG_CARD_HOVER = ("#E6E9ED", "#23272E")
BG_INPUT = ("#FFFFFF", "#101215")

BORDER_SUBTLE = ("#E2E5E9", "#242830")
BORDER_STRONG = ("#C7CDD4", "#363C47")
BORDER_ACCENT = ("#169C46", "#1DB954")

# Focal accent — reserved strictly for primary CTA and active playback/progress
ACCENT = ("#169C46", "#1DB954")
ACCENT_HOVER = ("#12833A", "#22C95E")
ACCENT_MUTED = ("#EAF7EF", "#14261B")
TEXT_ON_ACCENT = ("#FFFFFF", "#06140B")

TEXT_PRIMARY = ("#111316", "#F3F4F6")
TEXT_SECONDARY = ("#5A616B", "#9CA3AF")
TEXT_MUTED = ("#7A828E", "#6B7280")

BTN_SECONDARY = ("#EEF0F3", "#20242B")
BTN_SECONDARY_HOVER = ("#E2E5EA", "#2A2F38")
BTN_DISABLED = ("#EEF0F3", "#1A1D22")

DANGER = ("#DC2626", "#EF4444")
DANGER_HOVER = ("#B91C1C", "#DC2626")
WARNING = ("#D97706", "#F59E0B")
SUCCESS = ("#15803D", "#22C55E")

SKELETON_BG = ("#ECEFF2", "#1A1D22")
SKELETON_FG = ("#DCE1E6", "#252932")

# Radii & strict 4px/8px spacing tokens
RADIUS_LG = 12
RADIUS_MD = 10
RADIUS_SM = 6

SPACE_XS = 4
SPACE_SM = 8
SPACE_MD = 16
SPACE_LG = 24
SPACE_XL = 32

ICON_SIZE = 16
ICON_LIGHT_PRIMARY = "#111316"
ICON_DARK_PRIMARY = "#F3F4F6"
ICON_LIGHT_MUTED = "#5A616B"
ICON_DARK_MUTED = "#9CA3AF"

FONT_FAMILY = (
    "Segoe UI"
    if sys.platform == "win32"
    else ("SF Pro Display" if sys.platform == "darwin" else "Inter")
)


def init_theme(default_mode: str = "dark") -> None:
    """Initialize global appearance mode."""
    ctk.set_appearance_mode(default_mode)
    ctk.set_default_color_theme("green")


def toggle_appearance_mode() -> str:
    """Switch between Dark and Light mode and return the new mode name ('Dark' or 'Light')."""
    current = (ctk.get_appearance_mode() or "Dark").lower()
    next_mode = "light" if current == "dark" else "dark"
    ctk.set_appearance_mode(next_mode)
    return next_mode.capitalize()


# ── Typography helpers ────────────────────────────────────────────────────────

def font_hero() -> ctk.CTkFont:
    return ctk.CTkFont(FONT_FAMILY, 20, "bold")


def font_title() -> ctk.CTkFont:
    return ctk.CTkFont(FONT_FAMILY, 18, "bold")


def font_section() -> ctk.CTkFont:
    return ctk.CTkFont(FONT_FAMILY, 13, "bold")


def font_body() -> ctk.CTkFont:
    return ctk.CTkFont(FONT_FAMILY, 13, "normal")


def font_body_bold() -> ctk.CTkFont:
    return ctk.CTkFont(FONT_FAMILY, 13, "bold")


def font_caption() -> ctk.CTkFont:
    return ctk.CTkFont(FONT_FAMILY, 12, "normal")


def font_badge() -> ctk.CTkFont:
    return ctk.CTkFont(FONT_FAMILY, 11, "bold")


# ── Rounded Image Helper ──────────────────────────────────────────────────────

def round_pil_image(img: Image.Image, size: tuple[int, int], radius: int = 8) -> Image.Image:
    """Resize and apply smooth rounded alpha corners to a PIL image."""
    resized = img.convert("RGBA").resize(size, Image.Resampling.LANCZOS)
    scale = 4
    mask = Image.new("L", (size[0] * scale, size[1] * scale), 0)
    draw = ImageDraw.Draw(mask)
    draw.rounded_rectangle(
        (0, 0, size[0] * scale - 1, size[1] * scale - 1),
        radius=radius * scale,
        fill=255,
    )
    mask = mask.resize(size, Image.Resampling.LANCZOS)
    resized.putalpha(mask)
    return resized


# ── Supersampled Crisp Vector Icons ───────────────────────────────────────────

_ICON_CACHE: dict[tuple[str, int, str, str], ctk.CTkImage] = {}


def _draw_icon_pil(name: str, px: int, hex_color: str) -> Image.Image:
    s = 4
    w = px * s
    img = Image.new("RGBA", (w, w), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    lw = max(2, int(round(w * 0.095)))
    pad = int(w * 0.16)

    if name == "mic":
        # Capsule + U-stand + base
        mw = int(w * 0.28)
        cx = w // 2
        d.rounded_rectangle((cx - mw // 2, pad, cx + mw // 2, int(w * 0.56)), radius=mw // 2, outline=hex_color, width=lw)
        d.arc((cx - int(w * 0.26), int(w * 0.26), cx + int(w * 0.26), int(w * 0.72)), start=0, end=180, fill=hex_color, width=lw)
        d.line((cx, int(w * 0.72), cx, w - pad), fill=hex_color, width=lw)
        d.line((cx - int(w * 0.18), w - pad, cx + int(w * 0.18), w - pad), fill=hex_color, width=lw)

    elif name == "speaker":
        # Speaker cone + sound waves
        pts = [
            (pad, int(w * 0.38)),
            (int(w * 0.30), int(w * 0.38)),
            (int(w * 0.50), int(w * 0.20)),
            (int(w * 0.50), int(w * 0.80)),
            (int(w * 0.30), int(w * 0.62)),
            (pad, int(w * 0.62)),
        ]
        d.polygon(pts, outline=hex_color, width=lw)
        d.arc((int(w * 0.42), int(w * 0.30), int(w * 0.72), int(w * 0.70)), start=-55, end=55, fill=hex_color, width=lw)
        d.arc((int(w * 0.34), int(w * 0.18), int(w * 0.86), int(w * 0.82)), start=-55, end=55, fill=hex_color, width=lw)

    elif name == "download":
        cx = w // 2
        d.line((cx, pad, cx, int(w * 0.66)), fill=hex_color, width=lw)
        d.line((cx - int(w * 0.20), int(w * 0.46), cx, int(w * 0.66)), fill=hex_color, width=lw)
        d.line((cx + int(w * 0.20), int(w * 0.46), cx, int(w * 0.66)), fill=hex_color, width=lw)
        d.line((pad, w - pad, w - pad, w - pad), fill=hex_color, width=lw)

    elif name == "stats":
        bw = int(w * 0.16)
        gap = int(w * 0.08)
        x0 = int(w * 0.20)
        d.rounded_rectangle((x0, int(w * 0.52), x0 + bw, w - pad), radius=3 * s // 2, fill=hex_color)
        x1 = x0 + bw + gap
        d.rounded_rectangle((x1, int(w * 0.22), x1 + bw, w - pad), radius=3 * s // 2, fill=hex_color)
        x2 = x1 + bw + gap
        d.rounded_rectangle((x2, int(w * 0.38), x2 + bw, w - pad), radius=3 * s // 2, fill=hex_color)

    elif name == "paste":
        d.rounded_rectangle((int(w * 0.22), int(w * 0.22), int(w * 0.78), w - pad), radius=int(w * 0.08), outline=hex_color, width=lw)
        d.rounded_rectangle((int(w * 0.36), int(w * 0.12), int(w * 0.64), int(w * 0.28)), radius=int(w * 0.05), fill=hex_color)

    elif name == "folder":
        d.rounded_rectangle((pad, int(w * 0.28), w - pad, int(w * 0.80)), radius=int(w * 0.08), outline=hex_color, width=lw)
        d.line((pad + lw // 2, int(w * 0.28), int(w * 0.42), int(w * 0.28)), fill=hex_color, width=lw)
        d.rounded_rectangle((pad, int(w * 0.20), int(w * 0.44), int(w * 0.34)), radius=int(w * 0.05), fill=hex_color)

    elif name == "play":
        pts = [(int(w * 0.28), int(w * 0.20)), (int(w * 0.78), w // 2), (int(w * 0.28), int(w * 0.80))]
        d.polygon(pts, fill=hex_color)

    elif name == "stop":
        m = int(w * 0.25)
        d.rounded_rectangle((m, m, w - m, w - m), radius=int(w * 0.06), fill=hex_color)

    elif name == "refresh":
        d.arc((pad, pad, w - pad, w - pad), start=35, end=315, fill=hex_color, width=lw)
        ax, ay = int(w * 0.76), int(w * 0.26)
        d.polygon([(ax, ay - int(w * 0.12)), (ax + int(w * 0.12), ay + int(w * 0.06)), (ax - int(w * 0.10), ay + int(w * 0.06))], fill=hex_color)

    elif name == "theme":
        # Crescent moon / sun hybrid
        d.ellipse((pad, pad, w - pad, w - pad), outline=hex_color, width=lw)
        d.pieslice((pad, pad, w - pad, w - pad), start=90, end=270, fill=hex_color)

    elif name == "arrow_left":
        cy = w // 2
        d.line((int(w * 0.24), cy, int(w * 0.78), cy), fill=hex_color, width=lw)
        d.line((int(w * 0.44), int(w * 0.28), int(w * 0.22), cy), fill=hex_color, width=lw)
        d.line((int(w * 0.44), int(w * 0.72), int(w * 0.22), cy), fill=hex_color, width=lw)

    elif name == "chevron_right":
        cy = w // 2
        d.line((int(w * 0.38), int(w * 0.24), int(w * 0.64), cy), fill=hex_color, width=lw)
        d.line((int(w * 0.64), cy, int(w * 0.38), int(w * 0.76)), fill=hex_color, width=lw)

    else:  # "music" default
        d.ellipse((int(w * 0.18), int(w * 0.58), int(w * 0.44), int(w * 0.82)), fill=hex_color)
        d.ellipse((int(w * 0.54), int(w * 0.50), int(w * 0.80), int(w * 0.74)), fill=hex_color)
        d.line((int(w * 0.41), int(w * 0.68), int(w * 0.41), int(w * 0.22)), fill=hex_color, width=lw)
        d.line((int(w * 0.77), int(w * 0.60), int(w * 0.77), int(w * 0.16)), fill=hex_color, width=lw)
        d.line((int(w * 0.41), int(w * 0.22), int(w * 0.77), int(w * 0.16)), fill=hex_color, width=lw + 2)

    return img.resize((px, px), Image.Resampling.LANCZOS)


def get_icon(
    name: str,
    size: int = ICON_SIZE,
    light_color: str = ICON_LIGHT_PRIMARY,
    dark_color: str = ICON_DARK_PRIMARY,
) -> ctk.CTkImage:
    """Return a cached dual-mode ``CTkImage`` vector icon."""
    key = (name, size, light_color, dark_color)
    cached = _ICON_CACHE.get(key)
    if cached is not None:
        return cached
    light_img = _draw_icon_pil(name, size, light_color)
    dark_img = _draw_icon_pil(name, size, dark_color)
    ctk_img = ctk.CTkImage(light_image=light_img, dark_image=dark_img, size=(size, size))
    _ICON_CACHE[key] = ctk_img
    return ctk_img


def make_divider(parent, *, horizontal: bool = True) -> ctk.CTkFrame:
    """Create a crisp 1px hairline structural divider."""
    if horizontal:
        return ctk.CTkFrame(parent, height=1, fg_color=BORDER_SUBTLE, corner_radius=0)
    return ctk.CTkFrame(parent, width=1, fg_color=BORDER_SUBTLE, corner_radius=0)


def attach_card_hover(
    frame: ctk.CTkFrame,
    normal_color=BG_CARD,
    hover_color=BG_CARD_HOVER,
) -> None:
    """Attach subtle hover background elevation to a container without child flicker."""
    def _is_pointer_inside() -> bool:
        try:
            if not frame.winfo_exists():
                return False
            px, py = frame.winfo_pointerxy()
            rx, ry = frame.winfo_rootx(), frame.winfo_rooty()
            rw, rh = frame.winfo_width(), frame.winfo_height()
            return rx <= px <= rx + rw and ry <= py <= ry + rh
        except Exception:
            return False

    def on_enter(_e=None):
        if frame.winfo_exists():
            frame.configure(fg_color=hover_color)

    def on_leave(_e=None):
        if frame.winfo_exists() and not _is_pointer_inside():
            frame.configure(fg_color=normal_color)

    frame.bind("<Enter>", on_enter, add="+")
    frame.bind("<Leave>", on_leave, add="+")


# ── Brand Logo & Window Icon Helpers ──────────────────────────────────────────

_LOGO_CACHE: dict[tuple[str, int, int], ctk.CTkImage] = {}
_APP_ID_SET = False


def get_assets_dir() -> Path:
    """Return the package assets directory anchored to ``RESOURCE_DIR``."""
    return RESOURCE_DIR / "assets"


def get_logo_path(variant: str = "mark") -> Path:
    """Return the path to a brand asset: ``'mark'``, ``'full'``, or ``'ico'``."""
    assets = get_assets_dir()
    mapping = {
        "mark": assets / "logo_mark.png",
        "full": assets / "logo_full.png",
        "ico": assets / "spotitool.ico",
    }
    return mapping.get(variant, assets / "logo_mark.png")


def load_brand_logo(
    size: tuple[int, int] | int,
    variant: str = "mark",
) -> ctk.CTkImage | None:
    """Return a crisp, HiDPI-ready ``CTkImage`` of the SpotiTool logo.

    ``variant='mark'`` returns the circular soundwave+wrench emblem (best for headers
    and small UI slots). ``variant='full'`` returns the emblem + wordmark lockup
    (best for sign-in, loading splash, and About).
    """
    if isinstance(size, int):
        w = h = max(1, size)
    else:
        w, h = max(1, int(size[0])), max(1, int(size[1]))

    key = (variant, w, h)
    cached = _LOGO_CACHE.get(key)
    if cached is not None:
        return cached

    path = get_logo_path(variant)
    if not path.is_file():
        return None
    try:
        # Supersample at 2x (clamped to source size) so HiDPI Windows scaling stays crisp
        with Image.open(path) as raw:
            rgba = raw.convert("RGBA")
            target_w = min(rgba.width, w * 2)
            target_h = min(rgba.height, h * 2)
            resized = rgba.resize((target_w, target_h), Image.Resampling.LANCZOS)
        ctk_img = ctk.CTkImage(light_image=resized, dark_image=resized, size=(w, h))
        _LOGO_CACHE[key] = ctk_img
        return ctk_img
    except Exception:
        return None


def set_windows_app_id(app_id: str = "SpotiTool.Desktop.App") -> bool:
    """Register an explicit Windows AppUserModelID so the taskbar uses SpotiTool's icon."""
    global _APP_ID_SET
    if sys.platform != "win32":
        return False
    if _APP_ID_SET:
        return True
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
        _APP_ID_SET = True
        return True
    except Exception:
        return False


def apply_window_icon(window) -> bool:
    """Apply the SpotiTool icon to a ``CTk`` or ``CTkToplevel`` window.

    On Windows, applies the multi-size ``spotitool.ico`` immediately and re-applies
    after 250ms to override CustomTkinter's built-in 200ms default icon timer on
    ``CTkToplevel`` windows. Falls back to ``wm_iconphoto`` on non-Windows platforms.
    """
    ico_path = get_logo_path("ico")
    mark_path = get_logo_path("mark")
    applied = False

    if sys.platform == "win32" and ico_path.is_file():
        ico_str = str(ico_path)

        def _apply_ico() -> bool:
            try:
                if not window.winfo_exists():
                    return False
                window.iconbitmap(ico_str)
                return True
            except Exception:
                return False

        applied = _apply_ico()
        try:
            # Override CustomTkinter's 200ms CTkToplevel default icon replacement
            window.after(250, _apply_ico)
        except Exception:
            pass
        if applied:
            return True

    if mark_path.is_file():
        try:
            with Image.open(mark_path) as raw:
                icon_img = raw.convert("RGBA").resize((64, 64), Image.Resampling.LANCZOS)
            photo = ImageTk.PhotoImage(icon_img, master=window)
            window._spotitool_icon_photo = photo  # prevent GC
            window.wm_iconphoto(False, photo)
            return True
        except Exception:
            return False

    return applied
