"""Global film-inspired colour grading presets and caption-mode selection rules.

All transforms use pure Pillow (3D LUTs, curves, subtle noise) so no extra binary
dependencies are required.
"""

from __future__ import annotations

import hashlib
import io
from functools import lru_cache
from typing import Callable

from PIL import Image, ImageEnhance, ImageFilter

try:
    from PIL import ImageCms
except ImportError:  # pragma: no cover
    ImageCms = None  # type: ignore[assignment]


COLOR_GRADES: tuple[str, ...] = (
    "natural",
    "classic_chrome",
    "portra_warm",
    "tucker_matte",
    "whitehead_night",
    "kodak_gold",
    "schaller_mono",
)

CAPTION_MODES: tuple[str, ...] = (
    "title_fragment",
    "field_note",
    "dry_one_liner",
    "micro_story",
    "gentle_question",
    "devotional",
)

# Grades that should not be used where faithful colour is essential.
DISALLOWED_GRADES_BY_CATEGORY: dict[str, frozenset[str]] = {
    "food": frozenset({"schaller_mono", "tucker_matte", "whitehead_night"}),
    "event": frozenset({"schaller_mono", "tucker_matte"}),
    "macro": frozenset({"schaller_mono"}),
}

GRADE_AFFINITY_BY_CATEGORY: dict[str, tuple[str, ...]] = {
    "landscape": ("tucker_matte", "kodak_gold", "classic_chrome", "natural"),
    "sky": ("portra_warm", "kodak_gold", "tucker_matte", "whitehead_night", "natural"),
    "city": ("classic_chrome", "schaller_mono", "tucker_matte", "whitehead_night", "natural"),
    "street": ("classic_chrome", "schaller_mono", "portra_warm", "kodak_gold", "natural"),
    "people": ("portra_warm", "classic_chrome", "schaller_mono", "natural"),
    "food": ("portra_warm", "natural", "kodak_gold", "classic_chrome"),
    "animals": ("natural", "portra_warm", "classic_chrome", "kodak_gold"),
    "macro": ("natural", "portra_warm", "kodak_gold", "classic_chrome"),
    "night": ("whitehead_night", "schaller_mono", "classic_chrome", "natural"),
    "travel": ("kodak_gold", "classic_chrome", "portra_warm", "tucker_matte", "natural"),
    "event": ("natural", "kodak_gold", "portra_warm", "classic_chrome"),
    "abstract": ("schaller_mono", "tucker_matte", "classic_chrome", "whitehead_night", "natural"),
}

DEFAULT_CAPTION_MODE_POOL: tuple[str, ...] = (
    "title_fragment",
    "field_note",
    "title_fragment",
    "dry_one_liner",
    "micro_story",
    "field_note",
    "title_fragment",
    "micro_story",
    "dry_one_liner",
    "gentle_question",
)

CAPTION_MODE_AFFINITY: dict[str, tuple[str, ...]] = {
    "landscape": ("title_fragment", "field_note", "micro_story", "gentle_question"),
    "sky": ("title_fragment", "field_note", "micro_story", "gentle_question"),
    "city": ("title_fragment", "field_note", "dry_one_liner", "micro_story"),
    "street": ("field_note", "dry_one_liner", "micro_story", "title_fragment"),
    "people": ("micro_story", "title_fragment", "field_note", "gentle_question"),
    "food": ("dry_one_liner", "field_note", "title_fragment", "gentle_question"),
    "animals": ("dry_one_liner", "micro_story", "title_fragment", "gentle_question"),
    "macro": ("title_fragment", "field_note", "dry_one_liner"),
    "night": ("title_fragment", "field_note", "micro_story"),
    "travel": ("field_note", "micro_story", "title_fragment", "gentle_question"),
    "event": ("field_note", "micro_story", "title_fragment", "gentle_question"),
    "abstract": ("title_fragment", "dry_one_liner", "field_note"),
}


def _clamp(v: float) -> float:
    return 0.0 if v < 0.0 else 1.0 if v > 1.0 else v


def _s_curve(x: float, strength: float) -> float:
    smooth = x * x * (3.0 - 2.0 * x)
    return _clamp(x + strength * (smooth - x))


def _make_lut(size: int, fn: Callable[[float, float, float], tuple[float, float, float]]) -> ImageFilter.Color3DLUT:
    return ImageFilter.Color3DLUT.generate(size, fn)


@lru_cache(maxsize=16)
def _lut_for_grade(grade: str) -> ImageFilter.Color3DLUT | None:
    if grade == "natural":
        def fn(r: float, g: float, b: float) -> tuple[float, float, float]:
            return (_s_curve(r, 0.16), _s_curve(g, 0.16), _s_curve(b, 0.16))

        return _make_lut(17, fn)

    if grade == "classic_chrome":
        def fn(r: float, g: float, b: float) -> tuple[float, float, float]:
            lum = 0.299 * r + 0.587 * g + 0.114 * b
            r1 = r * 0.86 + lum * 0.14
            g1 = g * 0.80 + lum * 0.20
            b1 = b * 0.78 + lum * 0.22
            shadow = (1.0 - lum) ** 1.5
            mid = 4.0 * lum * (1.0 - lum)
            r2 = _s_curve(r1 + 0.018 * mid - 0.015 * shadow, 0.34)
            g2 = _s_curve(g1 + 0.006 * mid - 0.005 * shadow, 0.34)
            b2 = _s_curve(b1 - 0.015 * mid + 0.020 * shadow, 0.36)
            return (_clamp(r2 * 0.98), _clamp(g2 * 0.98), _clamp(b2 * 0.97))

        return _make_lut(17, fn)

    if grade == "portra_warm":
        def fn(r: float, g: float, b: float) -> tuple[float, float, float]:
            lum = 0.299 * r + 0.587 * g + 0.114 * b
            r1 = r * 0.92 + lum * 0.08
            g1 = g * 0.92 + lum * 0.08
            b1 = b * 0.88 + lum * 0.12
            r2 = 0.03 + 0.94 * _s_curve(r1, 0.15) + 0.025 * lum
            g2 = 0.025 + 0.94 * _s_curve(g1, 0.15) + 0.012 * lum
            b2 = 0.020 + 0.92 * _s_curve(b1, 0.14) - 0.015 * lum
            return (_clamp(r2), _clamp(g2), _clamp(b2))

        return _make_lut(17, fn)

    if grade == "tucker_matte":
        def fn(r: float, g: float, b: float) -> tuple[float, float, float]:
            lum = 0.299 * r + 0.587 * g + 0.114 * b
            r1 = r * 0.76 + lum * 0.24
            g1 = g * 0.78 + lum * 0.22
            b1 = b * 0.80 + lum * 0.20
            shadow = (1.0 - lum) ** 1.6
            r2 = 0.045 + 0.91 * _s_curve(r1, 0.22) - 0.010 * shadow
            g2 = 0.048 + 0.91 * _s_curve(g1, 0.22) + 0.002 * shadow
            b2 = 0.055 + 0.90 * _s_curve(b1, 0.20) + 0.018 * shadow
            return (_clamp(r2), _clamp(g2), _clamp(b2))

        return _make_lut(17, fn)

    if grade == "whitehead_night":
        def fn(r: float, g: float, b: float) -> tuple[float, float, float]:
            lum = 0.299 * r + 0.587 * g + 0.114 * b
            shadow = (1.0 - lum) ** 1.4
            high = lum ** 1.4
            r1 = _s_curve(r - 0.055 * shadow + 0.055 * high, 0.36)
            g1 = _s_curve(g + 0.010 * shadow + 0.015 * high, 0.34)
            b1 = _s_curve(b + 0.070 * shadow - 0.055 * high, 0.36)
            return (_clamp(r1), _clamp(g1), _clamp(b1))

        return _make_lut(17, fn)

    if grade == "kodak_gold":
        def fn(r: float, g: float, b: float) -> tuple[float, float, float]:
            lum = 0.299 * r + 0.587 * g + 0.114 * b
            high = lum ** 1.2
            shadow = (1.0 - lum) ** 1.5
            r1 = _s_curve(r + 0.045 * high + 0.012 * shadow, 0.28)
            g1 = _s_curve(g + 0.020 * high + 0.006 * shadow, 0.26)
            b1 = _s_curve(b - 0.045 * high - 0.010 * shadow, 0.26)
            return (_clamp(r1), _clamp(g1), _clamp(b1))

        return _make_lut(17, fn)

    if grade == "schaller_mono":
        def fn(r: float, g: float, b: float) -> tuple[float, float, float]:
            mono = _clamp(0.36 * r + 0.52 * g + 0.12 * b)
            curved = _s_curve(mono, 0.55)
            final = _clamp((curved - 0.02) / 0.96)
            return (final, final, final)

        return _make_lut(17, fn)

    return None


def to_srgb(image: Image.Image, icc_profile: bytes | None) -> tuple[Image.Image, bytes | None]:
    """Converts a wide-gamut photo (e.g. Display P3) to sRGB before applying colour LUTs."""
    if not icc_profile or ImageCms is None:
        return image, icc_profile
    try:
        src = ImageCms.ImageCmsProfile(io.BytesIO(icc_profile))
        dst = ImageCms.createProfile("sRGB")
        converted = ImageCms.profileToProfile(image, src, dst, outputMode="RGB")
        return converted, ImageCms.ImageCmsProfile(dst).tobytes()
    except Exception:
        return image, icc_profile


def _add_subtle_grain(image: Image.Image, amount: float = 0.03) -> Image.Image:
    noise = Image.effect_noise(image.size, 14).convert("RGB")
    return Image.blend(image, noise, amount)


def apply_color_grade(image: Image.Image, grade: str, *, intensity: float = 0.65) -> Image.Image:
    """Applies a named global colour grade blended at `intensity` (0.0 to 1.0)."""
    if grade not in COLOR_GRADES:
        raise ValueError(f"Unknown color_grade {grade!r}; expected one of {COLOR_GRADES}")
    lut = _lut_for_grade(grade)
    if lut is None:
        return image
    graded = image.filter(lut)
    if grade == "natural":
        graded = ImageEnhance.Color(graded).enhance(1.04)
        blend = min(1.0, max(0.0, intensity * 0.6))
        return Image.blend(image, graded, blend)
    if grade in {"portra_warm", "kodak_gold", "schaller_mono"}:
        graded = _add_subtle_grain(graded, 0.025 if grade != "schaller_mono" else 0.032)
    if grade == "schaller_mono":
        return graded if intensity >= 0.5 else Image.blend(image, graded, intensity)
    return Image.blend(image, graded, min(1.0, max(0.0, intensity)))


def _pick_from_pool(
    candidates: tuple[str, ...],
    recent: list[str | None],
    *,
    seed_key: str,
    cooldown: int = 2,
) -> str:
    blocked = {r for r in recent[:cooldown] if r}
    fresh = [c for c in candidates if c not in blocked]
    pool = fresh or [c for c in candidates if c != (recent[0] if recent else None)] or list(candidates)
    digest = hashlib.sha256(seed_key.encode("utf-8")).digest()
    return pool[int.from_bytes(digest[:4], "big") % len(pool)]


def resolve_color_grade(
    analysis: dict,
    history: list[dict],
    *,
    photo_id: str,
    post_style: str = "single",
    planned_grade: str | None = None,
    grading_cfg: dict | None = None,
    lock_planned: bool = False,
) -> str:
    """Chooses a non-repeating colour grade suited to the photo's category and post style."""
    cfg = grading_cfg or {}
    if not cfg.get("enabled", False) or post_style == "popout":
        return "natural"
    category = str(analysis.get("category") or "street")
    disallowed = set(DISALLOWED_GRADES_BY_CATEGORY.get(category, frozenset()))
    if analysis.get("is_devotional"):
        disallowed.add("schaller_mono")
    allowed = tuple(g for g in (cfg.get("presets") or COLOR_GRADES) if g in COLOR_GRADES) or COLOR_GRADES
    recent = [h.get("color_grade") for h in history]
    if planned_grade in allowed and planned_grade not in disallowed and (lock_planned or planned_grade not in recent[:2]):
        return planned_grade
    preferred = tuple(
        g for g in GRADE_AFFINITY_BY_CATEGORY.get(category, allowed) if g in allowed and g not in disallowed
    ) or tuple(g for g in allowed if g not in disallowed) or allowed
    return _pick_from_pool(preferred, recent, seed_key=f"grade:{photo_id}:{len(history)}", cooldown=2)


def resolve_caption_mode(
    analysis: dict,
    history: list[dict],
    *,
    photo_id: str,
    planned_mode: str | None = None,
    allowed_modes: tuple[str, ...] | list[str] | None = None,
) -> str:
    """Chooses a natural, varied caption voice, forcing devotional when needed and keeping questions rare."""
    if analysis.get("is_devotional"):
        return "devotional"
    enabled = tuple(m for m in (allowed_modes or CAPTION_MODES) if m in CAPTION_MODES) or CAPTION_MODES
    recent = [h.get("caption_mode") for h in history]
    if planned_mode in enabled and planned_mode != "devotional" and planned_mode not in recent[:2]:
        if planned_mode != "gentle_question" or "gentle_question" not in recent[:4]:
            return planned_mode
    category = str(analysis.get("category") or "street")
    affinity = CAPTION_MODE_AFFINITY.get(category, DEFAULT_CAPTION_MODE_POOL)
    pool = tuple(m for m in affinity if m in enabled and m != "devotional") or tuple(
        m for m in DEFAULT_CAPTION_MODE_POOL if m in enabled and m != "devotional"
    )
    if "gentle_question" in recent[:4] and len(pool) > 1:
        pool = tuple(m for m in pool if m != "gentle_question") or pool
    return _pick_from_pool(pool, recent, seed_key=f"mode:{photo_id}:{len(history)}", cooldown=2)
