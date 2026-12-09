"""One day's run for one profile.

Code steps fetch, prepare, post and keep score; AI steps (see agents/) decide what to post
and what to say. Every AI step has a safe fallback, so a bad AI answer never produces a
broken post: at worst the planner falls back to a random photo, or nothing is posted.

A day's post is one photo, or, when multi-photo posts are on, possibly 2 to 5 photos of the
same shape from one outing or place (see grouping.py). Code proposes the sets; the planner decides.
"""

from __future__ import annotations

import io
import logging
import os
import random
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable
from datetime import date, datetime, timedelta
from pathlib import Path

from PIL import Image

from .agents import AIWorkflow, ChapterItem, PlanItem, SetPhoto, build_workflow
from .agents.playbooks import NO_QUOTE_CATEGORIES
from .captions import CaptionError, CaptionRules, ContentPolicy, normalize_caption, trim_caption_text
from .config import Profile
from .hosting import ImageHost, build_host
from .grouping import PhotoSet, propose_sets
from .imaging import (
    PreparedImage,
    apply_color_grade,
    fingerprint,
    fingerprint_distance,
    focus_from,
    name_time,
    prepare_image,
    resolve_caption_mode,
    resolve_color_grade,
)
from .imaging.grading import COLOR_GRADES
from .imaging import backdrops, carousels, frames, layouts, marks, popout
from .imaging.palette import palette
from .imaging.processor import _to_jpeg
from .models import Caption, Photo, PostResult
from .publishers import InstagramPublisher, Publisher
from .sources import PhotoSource, build_source
from .state import ProfileState
from .state.store import photo_key
from .styles import FALLBACK, MULTI_STYLES, SINGLE_STYLES, TEMPLATE_STYLES, Look, StyleRequest, choose_look, choose_style, grid_size, look_brief, style_request, usable_anchors
from .usage import UsageLog

log = logging.getLogger(__name__)

DRAFTS_DIR = Path("drafts")
ANALYSIS_FIELDS = (
    "category", "mood", "shot_style", "subject", "main_subject", "orientation", "shape", "setting", "place_name", "taken_at", "colors", "season", "time_of_day", "quality_score", "themes",
)
# Reviewer checklist items serious enough to skip a day: a false claim about the photo, a wrongly
# attributed quote, or a safety problem (explicit content, an address). Everything else is style.
HARD_CHECKS = frozenset({"accuracy", "quote", "safety"})
NEAR_DUPLICATE_DISTANCE = 6  # fingerprint bits that may differ for two photos to count as near-duplicates
TAKEN_AT_FORMAT = "%A %d %B %Y, %H:%M"
# Instagram shows every photo of a multi-photo post in the cover's shape, so a set only holds photos
# whose own width:height matches to within this much: they go out as they are, with no added border.
SAME_SHAPE_TOLERANCE = 0.01


def same_shape(a: float | None, b: float | None) -> bool:
    return bool(a and b) and abs(a / b - 1) <= SAME_SHAPE_TOLERANCE


def orientation(shape: float) -> str:
    return "portrait" if shape < 0.95 else "landscape" if shape > 1.05 else "square"
OFF_WORDS = {"false", "0", "no", "off"}


def multi_photo_settings(profile: Profile) -> dict:
    """selection.multi_photo, with the MULTI_PHOTO environment variable (a GitHub variable in
    Actions) overriding its enabled switch, so multi-photo posts can be turned off without a commit."""
    settings = dict(profile.selection.get("multi_photo") or {})
    settings["switched_by"] = "selection.multi_photo.enabled in the config"
    switch = os.environ.get("MULTI_PHOTO", "").strip().strip("\"'").strip().lower()  # False, " false", "'false'"
    if switch:
        settings["enabled"] = switch not in OFF_WORDS
        settings["switched_by"] = f"MULTI_PHOTO={switch}"
    settings.setdefault("enabled", False)
    settings["max_photos"] = max(2, min(10, int(settings.get("max_photos", 5))))
    return settings


def subject_word(subject: str | None) -> str:
    """The analyst's main subject in one comparable form: "Full Moon " and "full moon" match."""
    return " ".join((subject or "").lower().split())


class NothingToPost(Exception):
    pass


class ReviewRejected(Exception):
    pass


def _lazy_mask_maker(selection: dict) -> Callable[[Image.Image], Image.Image] | None:
    """The cut-out model, loaded only when a pop-out is actually drawn (it downloads once and takes a few
    seconds), or None when onnxruntime and numpy aren't installed or the pop-out is switched off."""
    import importlib.util

    settings = ((selection.get("style") or {}).get("popout") or {})
    if settings.get("enabled", True) is False or not all(importlib.util.find_spec(m) for m in ("onnxruntime", "numpy")):
        return None
    loaded: list = []

    def make(image: Image.Image) -> Image.Image:
        if not loaded:
            from .imaging import cutout

            loaded.append(cutout.MaskMaker(cutout.settings_from(selection)["model"]))
        return loaded[0](image)

    make.name = "lazy"  # type: ignore[attr-defined]
    return make


@dataclass
class _Popout:
    """The checked cut-out for today's cover, made before the words are written."""

    mask: Image.Image
    variants: list[str]
    model: str


@dataclass
class Components:
    """Everything a run needs. Tests pass fakes; real runs build from the profile."""

    source: PhotoSource
    ai: AIWorkflow
    state: ProfileState
    host: ImageHost | None = None
    publisher: Publisher | None = None
    usage: UsageLog | None = None
    # Makes the pop-out poster's subject mask (imaging/cutout.MaskMaker, or a fake in tests). None means
    # the cut-out isn't installed, so the pop-out style is never offered.
    mask_maker: Callable[[Image.Image], Image.Image] | None = None

    @classmethod
    def from_profile(cls, profile: Profile, *, publish: bool, command: str = "", with_insights: bool = False) -> "Components":
        usage = UsageLog(profile.name, pricing=profile.ai.get("pricing"), command=command)
        ai = build_workflow(profile.ai, usage_log=usage)  # first, so a missing AI key stops the run before anything else
        return cls(
            source=build_source(profile.source),
            ai=ai,
            state=ProfileState(profile.name),
            host=build_host(profile.hosting) if publish else None,
            publisher=InstagramPublisher(profile.instagram) if (publish or with_insights) else None,
            usage=usage,
            mask_maker=_lazy_mask_maker(profile.selection),
        )


class Run:
    def __init__(self, profile: Profile, components: Components, today: date | None = None):
        self.profile = profile
        self.c = components
        self.today = today or date.today()
        self._lock = threading.Lock()
        self._raw_bytes: dict[str, bytes] = {}
        self._images: dict[str, PreparedImage] = {}
        self.notes: list[str] = []
        self.style: StyleRequest = style_request(profile.selection)
        if components.mask_maker is None and "popout" in self.style.any_styles:
            self.style.any_styles.remove("popout")  # not installed: never offered
        self.popout: _Popout | None = None
        self.drawn_style: str | None = None  # what styled_slides actually drew, when it had to fall back

    def multi(self) -> dict:
        """The multi-photo settings for today: a grid or story style asks for several photos whatever the
        switch says, and a style that holds one photo turns sets off."""
        settings = multi_photo_settings(self.profile)
        name = self.style.name
        if self.style.any and any(s in MULTI_STYLES for s in self.style.any_styles) and settings["enabled"]:
            return {**settings, "max_photos": max(settings["max_photos"], 9)}  # room for a full grid
        if self.style.wants_set:
            return {**settings, "enabled": True, "max_photos": MULTI_STYLES[name], "max_per_7_days": 7, "switched_by": f"the {name} style"}
        if self.style.single_only:
            return {**settings, "enabled": False, "switched_by": f"the {name} style, which holds one photo"}
        return settings

    # --- code steps --------------------------------------------------------

    def refresh_insights(self) -> None:
        publisher = self.c.publisher
        if not hasattr(publisher, "fetch_insights"):
            return
        metrics = self.profile.instagram.get("insight_metrics", "reach,likes,comments,saved,shares")
        for media_id in self.c.state.media_needing_insights():
            try:
                self.c.state.save_insights(media_id, publisher.fetch_insights(media_id, metrics))
            except Exception as err:  # insights are a bonus; never block a post on them
                log.warning("Could not fetch insights for %s: %s", media_id, err)
                return

    def unposted(self) -> tuple[list[Photo], int]:
        photos = self.c.source.list_photos()
        unposted = [p for p in photos if not self.c.state.is_posted(p.id)]
        if not unposted and photos and self.profile.selection.get("when_exhausted", "stop") == "recycle":
            log.info("Every photo has been posted; starting a new cycle.")
            self.c.state.forget_posts()
            unposted = photos
        if not unposted:
            raise NothingToPost(
                f"All {len(photos)} photos for profile '{self.profile.name}' have been posted. Add more photos to the folder."
            )
        return unposted, len(photos)

    def raw_bytes(self, photo: Photo) -> bytes:
        with self._lock:
            cached = self._raw_bytes.get(photo.id)
        if cached is not None:
            return cached
        data = self.c.source.download(photo)
        with self._lock:
            return self._raw_bytes.setdefault(photo.id, data)

    def image(self, photo: Photo) -> PreparedImage:
        with self._lock:
            cached = self._images.get(photo.id)
        if cached is not None:
            return cached
        prepared = prepare_image(self.raw_bytes(photo), self.profile.image)
        with self._lock:
            return self._images.setdefault(photo.id, prepared)

    def grade_intensity(self) -> float:
        return float(((self.profile.image.get("color_grading") or {}).get("intensity", 0.65)))

    def post_image(self, photo: Photo, color_grade: str | None = None) -> PreparedImage:
        """The image as it goes out. A trimmed photo is prepared again with the subject band the analyst
        reported, so the strip comes from where the subject isn't; without one it stays centred."""
        image = self.image(photo)
        focus = focus_from(self.c.state.analysis_for(photo.id))
        use_grade = color_grade if color_grade and color_grade != "natural" else (
            "natural" if (self.profile.image.get("color_grading") or {}).get("enabled") else None
        )
        if not use_grade and (not image.cropped or focus is None):
            return image
        return prepare_image(
            self.raw_bytes(photo),
            self.profile.image,
            focus,
            color_grade=use_grade,
            grade_intensity=self.grade_intensity(),
        )

    def taken_at(self, photo: Photo) -> str | None:
        """When the photo was taken, from EXIF or the file name, as the AI steps see it."""
        when = photo.taken_at or self.image(photo).taken_at or name_time(photo.name)
        return when.strftime(TAKEN_AT_FORMAT) if when else None

    def known_time(self, photo: Photo) -> datetime | None:
        """The capture time without downloading the photo: source metadata, the analyst's notes or the file name."""
        if photo.taken_at:
            return photo.taken_at
        noted = (self.c.state.analysis_for(photo.id) or {}).get("taken_at")
        if noted:
            try:
                return datetime.strptime(noted, TAKEN_AT_FORMAT)
            except ValueError:
                pass
        return name_time(photo.name)

    # --- AI steps ----------------------------------------------------------

    def analyse_new(self, photos: list[Photo]) -> None:
        budget = int(self.profile.ai.get("max_new_analyses_per_run", 20))
        to_analyze: list[Photo] = []
        for photo in photos:
            existing = self.c.state.analysis_for(photo.id)
            if existing is not None and "category" in existing and "main_subject" in existing:
                if "shape" not in existing and budget > 0:  # added later: measured by code, no AI call
                    budget -= 1
                    try:
                        shape = self.image(photo).shape
                        updated = {**existing, "shape": shape, "orientation": orientation(shape)}
                        self.c.state.save_analysis(photo.id, photo.name, updated, self.c.state.fingerprint_for(photo.id))
                    except Exception as err:
                        log.warning("Could not measure %s: %s", photo.name, err)
                continue  # older analyses, from before categories or main subjects existed, are redone once
            if budget <= 0:
                break
            budget -= 1
            to_analyze.append(photo)

        def _scan(photo: Photo) -> None:
            try:
                prepared = self.image(photo)
                preview = prepared.preview_jpeg
                analysis = self.c.ai.analyze(preview, photo_name=photo.name)
                if taken := self.taken_at(photo):
                    analysis["taken_at"] = taken  # from metadata, not the model, so later steps can trust it
                analysis["shape"] = prepared.shape
                analysis["orientation"] = orientation(prepared.shape)
                self.c.state.save_analysis(photo.id, photo.name, analysis, fingerprint(preview))
            except Exception as err:
                log.warning("Could not analyse %s: %s", photo.name, err)

        if len(to_analyze) <= 1:
            for photo in to_analyze:
                _scan(photo)
            return
        workers = min(4, len(to_analyze))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(_scan, to_analyze))

    # --- content rules (code, so they hold whatever the AI says) ---------------

    def eligible(self, photos: list[Photo]) -> list[Photo]:
        """Drops photos that must not be posted (now), and low-quality ones while better remain."""
        rules = self.profile.selection
        recent_prints = self.c.state.recent_fingerprints(int(rules.get("near_duplicate_days", 30)))
        skipped: dict[str, int] = {}
        allowed = []
        for photo in photos:
            analysis = self.c.state.analysis_for(photo.id) or {}
            reason = None
            if analysis.get("is_explicit"):
                reason = "explicit or nude content"
            elif analysis.get("is_sensitive_topic") and rules.get("skip_sensitive_topics", True):
                reason = "politics, protests, the armed forces or communal messages"
            elif analysis.get("is_screenshot_or_meme") and rules.get("skip_screenshots", True):
                reason = "screenshots or memes"
            elif analysis.get("has_children") and not rules.get("allow_children", False):
                reason = "children in the photo (set selection.allow_children to post these)"
            elif (fp := self.c.state.fingerprint_for(photo.id)) and any(
                fingerprint_distance(fp, other) <= NEAR_DUPLICATE_DISTANCE for other in recent_prints
            ):
                reason = "near-duplicates of a recent post"
            if reason:
                skipped[reason] = skipped.get(reason, 0) + 1
            else:
                allowed.append(photo)
        for reason, count in skipped.items():
            log.info("Skipping %d photo(s): %s", count, reason)
        if not allowed:
            detail = "; ".join(f"{n} {r}" for r, n in skipped.items())
            raise NothingToPost(f"{len(photos)} unposted photos, but none can be posted: {detail}. Add more photos to the folder.")
        floor = int(rules.get("min_quality", 4))
        good = [p for p in allowed if (self.c.state.analysis_for(p.id) or {}).get("quality_score", floor) >= floor]
        if good:
            return good
        self.notes.append(f"Every remaining photo scored below {floor} for quality, so a low-scoring one was posted.")
        return allowed

    def members(self, entry: tuple[Photo, PlanItem]) -> list[str]:
        return [entry[0].id, *entry[1].extra_ids]

    def keep_variety(self, order: list[tuple[Photo, PlanItem]], horizon: int, *, history_override: list[dict] | None = None) -> list[tuple[Photo, PlanItem]]:
        """Reorders so no main subject repeats within a few days, no mood exceeds its weekly limit,
        and consecutive or vertically stacked posts (3-column grid) vary shot_style.
        Relaxes row-neighbour then consecutive shot_style before relaxing harder rules (subject, mood, category)."""
        planning = self.profile.ai.get("planning") or {}
        no_repeat = planning.get("no_repeat_category", False)
        no_repeat_shot = planning.get("no_repeat_shot_style", True)
        subject_days = int(planning.get("no_repeat_subject_days", 3))
        max_mood = int(planning.get("max_same_mood_per_7_days", 2))
        max_multi = int(self.multi().get("max_per_7_days", 3))
        history = list(history_override) if history_override is not None else self.c.state.history(limit=max(7, subject_days))
        # Today's post must not share a category with the last post, nor with anything posted
        # yesterday or earlier today (a second run in one day still counts against yesterday).
        since = (self.today - timedelta(days=1)).isoformat()
        last_categories = {h.get("category") for h in history[:1]} | {h.get("category") for h in history if (h.get("posted_at") or "") >= since}
        last_shot_style = history[0].get("shot_style") if history else None
        recent_moods = [h.get("mood") for h in history]  # newest first; with today, a 7-day window
        recent_subjects = [{subject_word(s) for s in h.get("all_subjects") or [h.get("main_subject")]} for h in history]
        recent_multi = [h.get("photo_count", 1) > 1 for h in history]
        sim_history = list(history)
        remaining = list(order)
        chosen, used = [], set()
        while remaining and len(chosen) < horizon:
            remaining = [e for e in remaining if not used & set(self.members(e))]  # a photo goes out once
            if not remaining:
                break
            row_below_shot = sim_history[2].get("shot_style") if len(sim_history) > 2 else None

            def fits(entry, *, check_shot: bool = True, check_row: bool = True):
                analysis = self.c.state.analysis_for(entry[0].id) or {}
                category, mood, shot = analysis.get("category"), analysis.get("mood"), analysis.get("shot_style")
                if no_repeat and category and category in last_categories:
                    return False
                if check_shot and no_repeat_shot and shot and last_shot_style and shot == last_shot_style:
                    return False
                if check_row and no_repeat_shot and shot and row_below_shot and shot == row_below_shot:
                    return False
                taken = set().union(*recent_subjects[:subject_days])
                if any(subject_word((self.c.state.analysis_for(i) or {}).get("main_subject")) in taken - {""} for i in self.members(entry)):
                    return False
                return not mood or recent_moods[:6].count(mood) < max_mood

            pick = next(
                (e for e in remaining if fits(e, check_shot=True, check_row=True)),
                next(
                    (e for e in remaining if fits(e, check_shot=True, check_row=False)),
                    next((e for e in remaining if fits(e, check_shot=False, check_row=False)), remaining[0]),
                ),
            )
            if pick is not remaining[0]:
                log.info("Moved %s up to keep the feed varied.", pick[0].name)
            remaining.remove(pick)
            if pick[1].extra_ids and sum(recent_multi[:6]) >= max_multi:
                log.info("Posting %s on its own: %d multi-photo posts already in the last 7.", pick[0].name, max_multi)
                pick[1].extra_ids = []
            analysis = self.c.state.analysis_for(pick[0].id) or {}
            grade = resolve_color_grade(
                analysis,
                sim_history,
                photo_id=pick[0].id,
                post_style=pick[1].style or self.style.name,
                planned_grade=pick[1].color_grade,
                grading_cfg=self.profile.image.get("color_grading") or {},
                lock_planned=bool(pick[1].chapter_title),
            )
            mode = resolve_caption_mode(
                analysis,
                sim_history,
                photo_id=pick[0].id,
                planned_mode=pick[1].caption_mode,
                allowed_modes=self.profile.ai.get("caption_modes"),
            )
            pick[1].color_grade = grade
            pick[1].caption_mode = mode
            chosen.append(pick)
            used.update(self.members(pick))
            last_categories = {analysis.get("category")}
            last_shot_style = analysis.get("shot_style")
            recent_moods.insert(0, analysis.get("mood"))
            recent_subjects.insert(0, {subject_word((self.c.state.analysis_for(i) or {}).get("main_subject")) for i in self.members(pick)})
            recent_multi.insert(0, bool(pick[1].extra_ids))
            sim_history.insert(0, {"color_grade": grade, "caption_mode": mode, **analysis})
        return chosen

    def photo_sets(self, pool: list[Photo]) -> list[PhotoSet]:
        """Sets of photos that could go out together: split by shape, so every photo in a set has the
        same width:height and nothing needs a border, and with near-identical frames removed."""
        settings = self.multi()
        # A grid or story redraws every photo onto its own slide, so its photos needn't share a shape.
        split_by_shape = self.style.sets_need_one_shape
        analyses = {p.id: self.c.state.analysis_for(p.id) or {} for p in pool}
        times = {p.id: t for p in pool if (t := self.known_time(p))}
        place_names = {
            p.id: name.strip().lower()
            for p in pool
            if (name := analyses[p.id].get("place_name")) and not analyses[p.id].get("shows_private_home")
        }
        quality = {p.id: analyses[p.id].get("quality_score", 0) for p in pool}
        sets = []
        for found in propose_sets(
            pool,
            times=times,
            place_names=place_names,
            quality=quality,
            hours=float(settings.get("group_hours", 3)),
            km=float(settings.get("group_km", 2)),
        ):
            kept: list[Photo] = []
            for photo in found.photos:  # best first, so the better of two near-identical frames stays
                fp = self.c.state.fingerprint_for(photo.id)
                if fp and any(
                    (other := self.c.state.fingerprint_for(k.id)) and fingerprint_distance(fp, other) <= NEAR_DUPLICATE_DISTANCE for k in kept
                ):
                    continue
                kept.append(photo)
            by_shape: list[list[Photo]] = [] if split_by_shape else [kept]
            for photo in kept if split_by_shape else []:
                shape = analyses[photo.id].get("shape")
                group = next((g for g in by_shape if same_shape(shape, analyses[g[0].id].get("shape"))), None)
                if group:
                    group.append(photo)
                elif shape:  # a photo whose shape isn't measured yet waits for a later run
                    by_shape.append([photo])
            for n, group in enumerate(g for g in by_shape if len(g) >= 2):
                sets.append(PhotoSet(f"{found.set_id}{'abcdefghij'[n]}" if n else found.set_id, found.kind, group))
        return sets

    def check_extras(self, item: PlanItem, sets: list[PhotoSet], allowed: set[str]) -> list[str]:
        """The planner's extra photos, kept only if they come from one set with the cover (so they have
        its shape) and may be posted."""
        best: list[str] = []
        for photo_set in sets:
            if item.photo_id not in photo_set.ids:
                continue
            extras = [i for i in dict.fromkeys(item.extra_ids) if i in photo_set.ids and i != item.photo_id and i in allowed]
            if len(extras) > len(best):
                best = extras
        limit = self.multi()["max_photos"] - 1
        if len(best) < len(item.extra_ids):
            log.info("Dropped %d extra photo(s) the planner named outside the cover's set.", len(item.extra_ids) - len(best))
        return best[:limit]

    def chosen_kind(self, photos: list[Photo]) -> list[Photo]:
        """Only photos of the mood and category picked for this run (POST_MOOD, POST_CATEGORY), when any
        match; otherwise every photo, with a note, so a narrow choice never stops the day's post."""
        mood, category = self.style.mood, self.style.category
        if not (mood or category):
            return photos
        wanted = " and ".join(f"{k} {v}" for k, v in (("mood", mood), ("category", category)) if v)
        keep = [
            p for p in photos
            if (not mood or (self.c.state.analysis_for(p.id) or {}).get("mood") == mood)
            and (not category or (self.c.state.analysis_for(p.id) or {}).get("category") == category)
        ]
        if keep:
            log.info("Planning from the %d photo(s) with %s.", len(keep), wanted)
            return keep
        self.notes.append(f"No unposted photo has {wanted}, so the planner chose from all photos.")
        return photos

    def _prepare_planner_pool(self, photos: list[Photo], rng: random.Random) -> tuple[list[Photo], list[dict], list[PhotoSet], dict | None]:
        """Builds candidate briefs and multi-photo sets shared by both single-post and chapter planners."""
        limit = int(self.profile.selection.get("max_candidates", 60))
        pool = sorted(photos, key=lambda p: (-(self.c.state.analysis_for(p.id) or {}).get("quality_score", 0), p.id))[:limit]
        rng.shuffle(pool)  # so the planner doesn't always read the same photos first
        candidates = []
        for p in pool:
            analysis = self.c.state.analysis_for(p.id) or {}
            candidates.append({"photo_id": p.id, "name": p.name, **{k: analysis.get(k) for k in ANALYSIS_FIELDS if k in analysis}})
        multi = self.multi()
        log.info("Multi-photo posts are %s (%s).", "on" if multi["enabled"] else "off", multi["switched_by"])
        sets = self.photo_sets(pool) if multi["enabled"] else []
        rng.shuffle(sets)
        brief_sets = None
        if sets:
            history = self.c.state.history(limit=7)
            brief_sets = {
                "max_photos_per_post": multi["max_photos"],
                "multi_photo_posts_in_last_7": sum(1 for h in history if h.get("photo_count", 1) > 1),
                "sets": [{"set_id": x.set_id, "kind": x.kind, "photo_ids": x.ids} for x in sets],
            }
            if self.style.wants_set:
                brief_sets["todays_style"] = (
                    f"The account owner chose a {self.style.name} post today, so plan today's post as a multi-photo post "
                    f"from one set: the cover plus 1 to {multi['max_photos'] - 1} extra photos"
                    + (" (3, 5 or 8 extras fill a grid of 4, 6 or 9 best)" if self.style.name == "grid" else "")
                    + ". The photos are redrawn onto the layout, so they needn't share a shape; pick ones that look good together."
                )
        return pool, candidates, sets, brief_sets

    def _queued_chapter_entries(self, photos: list[Photo]) -> tuple[list[tuple[Photo, PlanItem]], set[str]]:
        """Resolves queued visual-chapter items stored by photo_key back to current unposted Photos."""
        by_key = {photo_key(p.id): p for p in photos}
        entries: list[tuple[Photo, PlanItem]] = []
        queued_keys: set[str] = set()
        for ch in (self.c.state.queue or {}).get("chapters") or []:
            ch_title = str(ch.get("title") or "").strip() or None
            ch_grade = ch.get("color_grade")
            for raw in ch.get("items") or []:
                pkey = raw.get("photo_key")
                photo = by_key.get(pkey)
                if not photo or pkey in queued_keys:
                    continue
                extra_ids = []
                for ek in raw.get("extra_keys") or []:
                    if ek in by_key and ek != pkey and ek not in queued_keys:
                        extra_ids.append(by_key[ek].id)
                queued_keys.add(pkey)
                queued_keys.update(photo_key(i) for i in extra_ids)
                entries.append(
                    (
                        photo,
                        PlanItem(
                            photo_id=photo.id,
                            reason=str(raw.get("reason") or f"Visual chapter: {ch_title or 'series'}"),
                            angle=str(raw.get("angle") or ""),
                            extra_ids=extra_ids,
                            style=raw.get("style"),
                            caption_mode=raw.get("caption_mode"),
                            color_grade=raw.get("color_grade") or ch_grade,
                            chapter_title=ch_title,
                        ),
                    )
                )
        return entries, queued_keys

    def _build_chapter_queue(self, photos: list[Photo], rng: random.Random, *, persist_queue: bool) -> list[tuple[Photo, PlanItem]]:
        """Calls the AI chapter planner, normalizes variety/templates inside each chapter, and optionally persists queue.json."""
        by_id = {p.id: p for p in photos}
        _, candidates, sets, brief_sets = self._prepare_planner_pool(photos, rng)
        chapters_cfg = self.profile.selection.get("chapters") or {}
        style_cfg = self.profile.selection.get("style") or {}
        chapter_size = int(chapters_cfg.get("size", 6))
        min_size = int(chapters_cfg.get("min_size", 3))
        max_templates = int(chapters_cfg.get("max_templates_per_chapter", style_cfg.get("max_templates_per_6", 2)))
        style_options = self.style.options_for_planner()
        planned = self.c.ai.plan_chapters(
            candidates,
            self.c.state.history(limit=12),
            today=self.today,
            chapter_size=chapter_size,
            min_size=min_size,
            max_templates=max_templates,
            photo_sets=brief_sets,
            **({"style_options": style_options} if style_options else {}),
        )
        seen: set[str] = set()
        normalized_chapters: list[dict] = []
        flattened: list[tuple[Photo, PlanItem]] = []
        sim_history = self.c.state.history(limit=12)
        for ch in planned:
            ch_title = str(ch.title or "").strip() or "Untitled chapter"
            ch_grade = ch.color_grade if ch.color_grade in COLOR_GRADES else "natural"
            raw_entries: list[tuple[Photo, PlanItem]] = []
            tpl_count = 0
            for item in ch.items:
                if item.photo_id not in by_id or item.photo_id in seen:
                    continue
                item.extra_ids = self.check_extras(item, sets, set(by_id) - seen) if item.extra_ids else []
                item.chapter_title = ch_title
                item.color_grade = ch_grade
                if item.style in TEMPLATE_STYLES:
                    if tpl_count >= max_templates:
                        item.style = "single"
                    else:
                        tpl_count += 1
                raw_entries.append((by_id[item.photo_id], item))
                seen.add(item.photo_id)
                seen.update(item.extra_ids)
            if not raw_entries:
                continue
            ordered = self.keep_variety(raw_entries, len(raw_entries), history_override=sim_history)
            for p, it in ordered:
                it.chapter_title = ch_title
                analysis = self.c.state.analysis_for(p.id) or {}
                sim_history.insert(0, {"color_grade": it.color_grade, "caption_mode": it.caption_mode, "style": it.style or "single", **analysis})
            normalized_chapters.append(
                {
                    "title": ch_title,
                    "color_grade": ordered[0][1].color_grade or ch_grade,
                    "items": [
                        {
                            "photo_key": photo_key(p.id),
                            "extra_keys": [photo_key(x) for x in it.extra_ids],
                            "style": it.style,
                            "caption_mode": it.caption_mode,
                            "color_grade": it.color_grade or ch_grade,
                            "angle": it.angle,
                            "reason": it.reason,
                        }
                        for p, it in ordered
                    ],
                }
            )
            flattened.extend(ordered)
        if not flattened:
            return []
        if persist_queue:
            self.c.state.save_queue(normalized_chapters)
        return flattened

    def plan(self, photos: list[Photo], horizon: int = 1, *, replan: bool = False, persist_queue: bool = False) -> list[tuple[Photo, PlanItem]]:
        photos = self.chosen_kind(self.eligible(photos))
        by_id = {p.id: p for p in photos}
        rng = random.Random(self.today.isoformat())
        strategy = self.profile.selection.get("strategy", "ai_planner")
        if strategy == "chapters":
            entries, queued_keys = ([], set()) if replan else self._queued_chapter_entries(photos)
            chapters_cfg = self.profile.selection.get("chapters") or {}
            if entries and not replan:
                if chapters_cfg.get("allow_festival_interrupt", True):
                    history = self.c.state.history(limit=3)
                    already_devotional = bool(history and history[0].get("caption_mode") == "devotional")
                    if not already_devotional:
                        interrupt = next(
                            (
                                p
                                for p in sorted(photos, key=lambda x: (-(self.c.state.analysis_for(x.id) or {}).get("quality_score", 0), x.id))
                                if photo_key(p.id) not in queued_keys and (self.c.state.analysis_for(p.id) or {}).get("is_devotional")
                            ),
                            None,
                        )
                        if interrupt:
                            analysis = self.c.state.analysis_for(interrupt.id) or {}
                            grade = resolve_color_grade(
                                analysis,
                                history,
                                photo_id=interrupt.id,
                                post_style=self.style.name,
                                grading_cfg=self.profile.image.get("color_grading") or {},
                            )
                            entries.insert(
                                0,
                                (
                                    interrupt,
                                    PlanItem(
                                        interrupt.id,
                                        "Festival or devotional photo added mid-chapter.",
                                        "Quiet seasonal or festival moment.",
                                        caption_mode="devotional",
                                        color_grade=grade,
                                    ),
                                ),
                            )
                return entries[:horizon]
            try:
                built = self._build_chapter_queue(photos, rng, persist_queue=persist_queue)
                if built:
                    return built[:horizon]
                log.warning("Chapter planner returned no usable photo IDs; falling back to single-post planner.")
            except Exception as err:
                log.warning("Chapter planner failed (%s); falling back to single-post planner.", err)
            strategy = "ai_planner"
        if strategy == "ai_planner":
            pool, candidates, sets, brief_sets = self._prepare_planner_pool(photos, rng)
            try:
                style_options = self.style.options_for_planner()
                items = self.c.ai.plan(
                    candidates,
                    self.c.state.history(),
                    today=self.today,
                    horizon=horizon,
                    photo_sets=brief_sets,
                    **({"style_options": style_options} if style_options else {}),
                )
                chosen, seen = [], set()
                for item in items:
                    if item.photo_id in by_id and item.photo_id not in seen:
                        item.extra_ids = self.check_extras(item, sets, set(by_id) - seen) if item.extra_ids else []
                        chosen.append((by_id[item.photo_id], item))
                        seen.add(item.photo_id)
                        seen.update(item.extra_ids)
                if chosen:
                    # Photos the planner left out stay available as backups for the variety rules.
                    backups = [p for p in sorted(photos, key=lambda p: p.id) if p.id not in seen]
                    rng.shuffle(backups)
                    chosen += [(p, PlanItem(p.id, "Picked to keep the feed varied.", "")) for p in backups]
                    return self.keep_variety(chosen, horizon)
                log.warning("The planner returned no usable photo IDs; falling back to random.")
            except Exception as err:
                log.warning("Planner failed (%s); falling back to random.", err)
            self.notes.append("The AI planner was unavailable, so today's photo was picked at random.")
        if strategy == "ordered":
            order = sorted(photos, key=lambda p: (p.created_at is None, p.created_at or 0, p.name))
            sim_history = self.c.state.history(limit=7)
            items = []
            for p in order[:horizon]:
                item = PlanItem(p.id, "ordered pick", "")
                analysis = self.c.state.analysis_for(p.id) or {}
                item.color_grade = resolve_color_grade(
                    analysis, sim_history, photo_id=p.id, post_style=self.style.name, grading_cfg=self.profile.image.get("color_grading") or {}
                )
                item.caption_mode = resolve_caption_mode(
                    analysis, sim_history, photo_id=p.id, allowed_modes=self.profile.ai.get("caption_modes")
                )
                sim_history.insert(0, {"color_grade": item.color_grade, "caption_mode": item.caption_mode, **analysis})
                items.append((p, item))
            return items
        order = sorted(photos, key=lambda p: p.id)
        rng.shuffle(order)
        return self.keep_variety([(p, PlanItem(p.id, f"{strategy} pick", "")) for p in order], horizon)

    def post_images(self, photo: Photo, more: list[Photo], *, color_grade: str | None = None) -> list[bytes]:
        """The JPEGs to post, cover first. Sets only hold photos of one shape, so each goes out as it is."""
        images = [self.post_image(p, color_grade=color_grade) for p in [photo, *more]]
        if any(not same_shape(images[0].shape, i.shape) for i in images[1:]):
            raise RuntimeError("A multi-photo post must have photos of one shape; refusing to crop or add borders.")
        return [i.jpeg for i in images]

    def notes_for(self, photo: Photo) -> dict:
        """The analyst's notes as the writing steps see them."""
        analysis = dict(self.c.state.analysis_for(photo.id) or {})
        if "taken_at" not in analysis and (taken := self.taken_at(photo)):
            analysis["taken_at"] = taken
        if analysis.get("shows_private_home"):
            analysis["place_name"] = None  # never name the location of a private home
        return analysis

    def _preview_for(self, photo: Photo, color_grade: str | None) -> bytes:
        if color_grade and (color_grade != "natural" or (self.profile.image.get("color_grading") or {}).get("enabled")):
            return self.post_image(photo, color_grade=color_grade).preview_jpeg
        return self.image(photo).preview_jpeg

    def compose(self, photo: Photo, plan_item: PlanItem, more: list[Photo] | None = None, style: str = "single", look: Look | None = None) -> Caption:
        ai, state, settings = self.c.ai, self.c.state, self.profile.ai
        effective_grade = "natural" if style == "popout" else plan_item.color_grade
        preview = self._preview_for(photo, effective_grade)
        analysis = self.notes_for(photo)
        if effective_grade:
            analysis["color_grade"] = effective_grade
        if plan_item.caption_mode:
            analysis["caption_mode"] = plan_item.caption_mode
        more_photos = [SetPhoto(self._preview_for(p, effective_grade), self.notes_for(p)) for p in more or []] or None
        rules = CaptionRules.from_settings(settings)
        policy = ContentPolicy.from_settings(settings)
        max_revisions = int(settings.get("max_revisions", 2))
        feedback = ""
        last_problem = ""
        reviewed_draft: Caption | None = None
        draft: Caption | None = None
        tags: list[str] = []
        redo_caption = redo_tags = True
        first_failed: set[str] | None = None  # what the first review faulted; later rounds may only re-raise these
        hard_problem = False  # whether the last review raised a concern that must stop the post
        # what goes on a styled image; empty for a plain photo
        brief = look_brief(style, look, usable_anchors(analysis)) if style != "single" else ""

        def write(note: str) -> Caption:
            text = ai.write_caption(
                preview,
                analysis=analysis,
                angle=plan_item.angle,
                recent_captions=state.recent_captions(),
                top_captions=state.top_captions(),
                feedback=note,
                **({"more_photos": more_photos} if more_photos else {}),
                **({"style_brief": brief} if brief else {}),
                **({"caption_mode": plan_item.caption_mode} if plan_item.caption_mode else {}),
            )
            if text.quote and analysis.get("category") in NO_QUOTE_CATEGORIES and settings.get("quote", "when_fitting") == "when_fitting":
                text.quote = text.quote_author = None
            return text

        for attempt in range(max_revisions + 1):
            # Only the part the reviewer faulted is redone, so a fix to one part can't break another.
            if redo_caption or draft is None:
                draft = write(feedback)
                if len(draft.text.strip()) > rules.max_text_chars:
                    # One quick shortening pass by the writer, which knows what each sentence covers; it
                    # doesn't count as a review round. Code trims only what is still too long after it.
                    over = len(draft.text.strip())
                    log.info("The caption is %d characters; asking the writer to shorten it.", over)
                    draft = write(
                        (feedback + "\n\n" if feedback else "")
                        + f"length: the caption text is {over} characters; the limit is {rules.max_text_chars}. "
                        "Shorten it, keeping the hook, the closing question and a mention of every photo."
                    )
                trimmed = trim_caption_text(draft.text, rules.max_text_chars)
                if trimmed is None:
                    feedback = last_problem = (
                        f"length: the first sentence alone is over {rules.max_text_chars} characters. "
                        f"Write a shorter hook and keep the whole caption under {rules.max_text_chars} characters."
                    )
                    log.info("Attempt %d: %s", attempt + 1, last_problem)
                    redo_caption, redo_tags = True, False
                    continue
                if trimmed != draft.text.strip():
                    log.info("Trimmed the caption from %d to %d characters.", len(draft.text.strip()), len(trimmed))
                    draft.text = trimmed
            if redo_tags or not tags:
                tags = ai.choose_hashtags(
                    analysis=analysis,
                    caption_text=draft.text,
                    recent_tag_sets=state.recent_tag_sets(),
                    tag_stats=state.tag_stats(),
                    feedback=feedback,
                    **({"more_analyses": [p.analysis for p in more_photos]} if more_photos else {}),
                )
            draft.hashtags = list(tags)
            if not brief:
                draft.overlay = {}  # a plain photo carries no text, whatever the writer returned
            try:
                caption = normalize_caption(draft, rules, policy)
            except CaptionError as err:
                feedback = last_problem = f"The post broke a rule: {err}"
                log.warning("Attempt %d: %s", attempt + 1, last_problem)
                redo_caption = redo_tags = True
                continue
            if (
                settings.get("skip_review_for_minimal", False)
                and plan_item.caption_mode in ("title_fragment", "field_note")
                and not caption.quote
                and not caption.overlay
                and not more_photos
            ):
                log.info("Skipping LLM review for minimal %s post (code checks passed).", plan_item.caption_mode)
                return caption
            if not settings.get("review", True):
                return caption
            review = ai.review(
                preview,
                caption=caption,
                analysis=analysis,
                **({"more_photos": more_photos} if more_photos else {}),
                **({"caption_mode": plan_item.caption_mode} if plan_item.caption_mode else {}),
            )
            # Code has already held the caption to its length limit, so a length complaint alone doesn't block it.
            failed = set(review.failed) - {"length"}
            if first_failed is None:
                first_failed = set(failed)
            else:
                # No moving goalposts: after the first round only its own concerns and hard problems count.
                ignored = failed - first_failed - HARD_CHECKS
                if ignored:
                    log.info("Attempt %d: treating new %s notes as suggestions only.", attempt + 1, ", ".join(sorted(ignored)))
                failed -= ignored
            if review.approved or (review.failed and not failed):
                return caption
            reviewed_draft = caption
            hard_problem = not failed or bool(failed & HARD_CHECKS)
            feedback = last_problem = review.feedback or "The reviewer asked for a revision."
            redo_tags = not failed or "hashtags" in failed
            redo_caption = not failed or bool(failed - {"hashtags"})
            log.info("Attempt %d sent back by the reviewer: %s", attempt + 1, feedback)
        mode = settings.get("on_review_reject", "skip_if_serious")
        if reviewed_draft is not None and (mode == "post" or (mode == "skip_if_serious" and not hard_problem)):
            self.notes.append(f"Posted although the reviewer still had a style concern: {last_problem}")
            return reviewed_draft
        raise ReviewRejected(f"No post today: the caption did not pass review. Last concern: {last_problem}")


    # --- styled posts (code: layouts from templates) -----------------------------

    def seed(self, photo: Photo) -> int:
        """Picks layouts, finishes and looks: the same post looks the same on a re-run that day, and
        every other post gets a fresh combination."""
        return int(photo_key(photo.id)[-8:], 16) ^ self.today.toordinal()

    def place_and_month(self, photo: Photo) -> tuple[str | None, str | None]:
        """The place (never a private home's) and the month, as code puts them on frames and marks."""
        analysis = self.c.state.analysis_for(photo.id) or {}
        place_name = None if analysis.get("shows_private_home") else ((analysis.get("place_name") or "").strip() or None)
        when = self.known_time(photo)
        return place_name, (when.strftime("%B %Y") if when else None)

    def light_label(self, photo: Photo) -> str | None:
        """A viewfinder line such as "6:12 pm · golden hour", made by code from the capture time only."""
        when = self.known_time(photo)
        if when is None or (when.hour, when.minute) == (0, 0):
            return None
        light = "early light" if 5 <= when.hour < 8 else "golden hour" if 17 <= when.hour < 19 else "after dark" if when.hour >= 19 or when.hour < 5 else "daylight"
        return f"{when.strftime('%I:%M %p').lstrip('0').lower()} · {light}"

    def look_for(self, style: str, photo: Photo, photo_count: int) -> Look:
        place_name, _ = self.place_and_month(photo)
        recent_looks = [h.get("look") for h in self.c.state.history(limit=3) if h.get("look")]
        return choose_look(
            style,
            self.c.state.analysis_for(photo.id) or {},
            seed=self.seed(photo),
            photo_count=photo_count,
            last_look=recent_looks[0] if recent_looks else None,
            recent_looks=recent_looks,
            has_time=self.known_time(photo) is not None,
            has_place=bool(place_name),
            settings=(self.profile.selection.get("style") or {}).get("looks") or {},
        )

    def notes_slides(self, photo: Photo, caption: Caption, look: Look, quality: int, color_grade: str | None = None) -> tuple[list[bytes], list[str]]:
        """A notes post: one image, the photo as a single post sends it with the look's marks drawn on a
        layer over it. Never the clean photo and then a marked copy, which read as the same photo twice."""
        clean = self.post_image(photo, color_grade=color_grade)
        base = Image.open(io.BytesIO(clean.jpeg))
        icc = base.info.get("icc_profile")
        base = base.convert("RGB")
        analysis = self.c.state.analysis_for(photo.id) or {}
        text = caption.overlay
        # A bordered photo's frame doesn't match the analyst's numbers, so nothing points into it.
        anchors = [] if clean.padded else [
            marks.Anchor(a["name"], a["x"], a["y"], text.get(f"mark{n}")) for n, a in enumerate(usable_anchors(analysis), 1)
        ]
        place_name, month = self.place_and_month(photo)
        options = dict(
            anchors=anchors,
            focus=None if clean.padded else focus_from(analysis),
            subject_is_person=bool(analysis.get("has_people") or analysis.get("has_children")),
            taken_at=self.known_time(photo),
            light_label=self.light_label(photo),
            place=place_name,
            title=text.get("title"),
            line=text.get("line"),
            note=text.get("note"),
            issue=f"No. {self.today.timetuple().tm_yday} · {month or self.today.strftime('%B %Y')}",
            colours=palette(base),
            steam=analysis.get("category") == "food",
            seed=self.seed(photo),
        )
        # draw_notes never leaves only a corner date stamp (a moon with no stars around it for a
        # constellation): a post that barely differs from the photo isn't worth calling notes.
        drawn = marks.draw_notes(base, list(look.marks), **options)
        self.notes.append(f"Drawn on the photo: {', '.join(m.replace('_', ' ') for m in drawn.marks)}.")
        extra = f" With hand-drawn notes: {'; '.join(drawn.notes)}." if drawn.notes else " With hand-drawn marks."
        return [_to_jpeg(drawn.image, quality, icc, subsampling=0)], [(caption.alt_text + extra).strip()[:1000]]

    def cut_out(self, photo: Photo) -> str | None:
        """Runs the cut-out model on the cover and checks the mask. Returns why the pop-out can't be
        used, or None after keeping the mask for drawing. Never raises: any failure means a plain poster."""
        try:
            from .imaging import cutout

            settings = cutout.settings_from(self.profile.selection)
            image = layouts.load_photo(self.c.source.download(photo))
            result = cutout.cut_out(image, focus_from(self.c.state.analysis_for(photo.id)), settings, self.c.mask_maker)
        except Exception as err:  # a missing model or a download failure costs only the pop-out
            log.warning("The cut-out failed (%s); using a colour palette.", type(err).__name__)
            return f"the cut-out couldn't run ({type(err).__name__})"
        log.info("Cut-out: %s %s", result.check.summary(), result.check.stats)
        if not result.check.ok:
            return "; ".join(result.check.reasons)
        self.popout = _Popout(result.mask, result.check.variants, result.model)
        return None

    def styled_slides(
        self,
        style: str,
        photo: Photo,
        more: list[Photo],
        caption: Caption,
        look: Look | None = None,
        color_grade: str | None = None,
    ) -> tuple[list[bytes], list[str]]:
        """The slides of a styled post, as JPEGs, and an alt text for each."""
        quality = int(self.profile.image.get("jpeg_quality", 95))
        look = look or Look()
        if style == "notes":
            return self.notes_slides(photo, caption, look, quality, color_grade=color_grade)
        alts = [caption.alt_text, *caption.more_alt_texts]
        apply_grade = bool(
            style != "popout"
            and color_grade
            and (color_grade != "natural" or (self.profile.image.get("color_grading") or {}).get("enabled"))
        )
        intensity = self.grade_intensity()

        def load_graded(p: Photo) -> Image.Image:
            img = layouts.load_photo(self.raw_bytes(p))
            return apply_color_grade(img, color_grade, intensity=intensity) if apply_grade and color_grade else img

        photos = [
            layouts.LayoutPhoto(load_graded(p), focus_from(self.c.state.analysis_for(p.id)), alts[i] if i < len(alts) else "")
            for i, p in enumerate([photo, *more])
        ]
        text = caption.overlay
        title, line = text.get("title"), text.get("line")
        seed = self.seed(photo)
        back = backdrops.backdrop(look.backdrop, photos[0].image, seed) if look.backdrop else None
        place_name, month = self.place_and_month(photo)
        slides: list[layouts.Slide] = []
        opening = layouts.Slide(carousels.opening(photos[0]), photos[0].alt_text)
        if style == "grid":
            joined = "; ".join(a for a in alts if a)
            if look.frame == "polaroids" and 2 <= len(photos) <= 4:
                first = frames.polaroids(photos, title, seed=seed)
                kind = f"{len(photos)} instant prints"
            else:
                first, kind = layouts.grid(photos, title), f"A grid of {len(photos)} photos"
            slides.append(layouts.Slide(first, kind + (f" titled {title}" if title else "") + (f": {joined}" if joined else ".")))
            slides += [layouts.Slide(carousels.opening(p), p.alt_text) for p in photos]
        elif style == "story":
            slides.append(layouts.Slide(layouts.title_over(photos[0], title), photos[0].alt_text))
            slides += [layouts.Slide(carousels.opening(p), p.alt_text) for p in photos[1:]]
            if line:
                slides.append(layouts.Slide(layouts.closing(line, seed), line))
        elif style == "contact_sheet":
            label = " · ".join(p for p in (place_name, month) if p) or None
            sheet = carousels.contact_sheet(photos, 0, title, label, seed)
            slides += [opening, layouts.Slide(sheet, f"A film contact sheet of all {len(photos)} photos, the first circled in red pencil.")]
            slides += [layouts.Slide(carousels.opening(p), p.alt_text) for p in photos[1:]]
        elif style == "seamless":
            parts = carousels.seamless(photos, title, seed)
            joined = "; ".join(a for a in alts[: len(photos)] if a)
            slides += [
                layouts.Slide(img, (f"Part {n} of {len(parts)} of one strip of {len(photos)} photos joined by a drawn line" + (f": {joined}" if joined and n == 1 else ".")))
                for n, img in enumerate(parts, 1)
            ]
        elif style == "sequence" and (order := carousels.sequence_order(times := [self.known_time(p) for p in [photo, *more]])):
            by_time = sorted(range(len(times)), key=lambda i: times[i])
            for i in order:
                slide = carousels.sequence_slide(photos[i], times[i], len(times), by_time.index(i))
                slides.append(layouts.Slide(slide, f"{photos[i].alt_text} ({carousels.time_label(times[i])})".strip()))
        elif style == "sequence":  # the times don't make a sequence: told as a story instead
            self.drawn_style = "story"
            self.notes.append("The photos' capture times don't make one short sequence, so they were posted as a story instead.")
            slides.append(layouts.Slide(layouts.title_over(photos[0], title), photos[0].alt_text))
            slides += [layouts.Slide(carousels.opening(p), p.alt_text) for p in photos[1:]]
        elif style == "popout" and self.popout is not None:
            words = popout.PopoutText(
                kicker=text.get("kicker"),
                title=title,
                line=line,
                tags=tuple(text[k] for k in ("tag1", "tag2", "tag3", "tag4") if text.get(k)),
            )
            placed = popout.popout(photos[0].image, self.popout.mask, self.popout.variants, words, seed=seed, backdrop=back)
            if placed is not None:
                self.drawn_style = "popout"
                self.notes.append(f"Pop-out: the subject steps out of the frame ({placed.variant.replace('_', ' ')}); a composite of the unedited photo.")
                slides.append(layouts.Slide(placed.image, (photos[0].alt_text + popout.alt_suffix(placed.variant)).strip()))
            else:
                self.notes.append("The pop-out's words and photo didn't fit on one page, so it was set as a colour palette.")
                slides += self.palette_slides(photos[0], None)
        elif style == "details" and (crops := self.detail_crops(photos[0], photo, text)):
            slides.append(opening)
            for n, detail in enumerate(crops, 1):
                about = f"A close look at part of the photo{': ' + detail.label if detail.label else ''}."
                slides.append(layouts.Slide(carousels.detail_slide(photos[0], detail, n), about))
        elif style == "panorama" and (parts := layouts.panorama(photos[0])):
            slides += [layouts.Slide(img, f"{photos[0].alt_text} (part {n} of {len(parts)})".strip()) for n, img in enumerate(parts, 1)]
        elif style == "film":
            slides.append(layouts.Slide(frames.film(photos[0], title, 1 + seed % 36, seed=seed), photos[0].alt_text))
        elif style == "mat":
            slides.append(layouts.Slide(layouts.mat(photos[0], back, seed=seed), photos[0].alt_text))
        elif style == "ambient_blur":
            slides.append(layouts.Slide(layouts.ambient_blur(photos[0]), photos[0].alt_text))
        else:  # palette, and any single-photo style that couldn't be drawn
            if style != FALLBACK:
                self.drawn_style = FALLBACK
                self.notes.append(f"The {style} style couldn't be drawn for this photo, so it was set as a colour palette.")
            slides += self.palette_slides(photos[0], title if style == FALLBACK else None)
        return [layouts.to_jpeg(s.image, quality) for s in slides[:10]], [s.alt_text[:1000] for s in slides[:10]]

    def palette_slides(self, photo: layouts.LayoutPhoto, title: str | None) -> list[layouts.Slide]:
        if self.drawn_style is None:
            self.drawn_style = FALLBACK
        card, named = carousels.palette_card(photo, title)
        colours = ", ".join(name for name, _ in named)
        return [
            layouts.Slide(carousels.opening(photo), photo.alt_text),
            layouts.Slide(card, f"The photo above a row of its colours: {colours}." + (f" Titled {title}." if title else "")),
        ]

    def detail_crops(self, image: layouts.LayoutPhoto, photo: Photo, text: dict[str, str]) -> list[carousels.Detail]:
        """The detail walk's crops: one per anchor (never a person) that makes a sharp crop, labelled
        with the writer's mark text. Fewer than two means the walk isn't worth posting."""
        anchors = usable_anchors(self.c.state.analysis_for(photo.id) or {})
        crops = carousels.detail_boxes(image, [(a["x"], a["y"], text.get(f"mark{n}")) for n, a in enumerate(anchors, 1)])
        return crops if len(crops) >= 2 else []


def popout_footer(selection: dict) -> str | None:
    """The short line that says a pop-out is a composite, added by code after the caption text."""
    settings = ((selection.get("style") or {}).get("popout") or {})
    if settings.get("disclose_in_caption", True) is False:
        return None
    return str(settings.get("disclosure") or "Cut-out layout · photo unedited").strip() or None


def _safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name)[:80]


def resolve_location_id(cover_meta: dict, profile: Profile) -> str | None:
    """Maps a public place_name to an Instagram/Facebook Page ID when configured and safe."""
    if not cover_meta or cover_meta.get("shows_private_home"):
        return None
    place = str(cover_meta.get("place_name") or "").strip().lower()
    if not place:
        return None
    locations = profile.instagram.get("locations") or {}
    for name, page_id in locations.items():
        key = str(name).strip().lower()
        if page_id and key and key == place:
            return str(page_id).strip()
    for name, page_id in locations.items():
        key = str(name).strip().lower()
        if page_id and len(key) >= 4 and (key in place or place in key):
            return str(page_id).strip()
    return None


def _pop_published_from_queue(state: ProfileState, published_id: str) -> None:
    """Removes a newly published photo from queue.json and drops empty chapters."""
    chapters = list((state.queue or {}).get("chapters") or [])
    if not chapters:
        return
    key = photo_key(published_id)
    updated: list[dict] = []
    for ch in chapters:
        items = [it for it in (ch.get("items") or []) if it.get("photo_key") != key]
        if items:
            updated.append({**ch, "items": items})
    state.save_queue(updated)


def run(profile: Profile, components: Components, *, publish: bool, today: date | None = None, drafts_dir: Path = DRAFTS_DIR) -> PostResult:
    r = Run(profile, components, today)
    if components.publisher is not None:
        r.refresh_insights()
    unposted, total = r.unposted()
    log.info("%d of %d photos not posted yet", len(unposted), total)
    r.analyse_new(unposted)
    photo, plan_item = r.plan(unposted, persist_queue=publish)[0]
    by_id = {p.id: p for p in unposted}
    more = [by_id[i] for i in plan_item.extra_ids]
    if more:
        log.info("Planner chose a multi-photo post of %d, cover %s: %s", 1 + len(more), photo.name, plan_item.reason)
    else:
        log.info("Planner chose %s: %s", photo.name, plan_item.reason)
    style_cfg = profile.selection.get("style") or {}
    max_tpl = int(style_cfg.get("max_templates_per_6", 2)) if style_cfg.get("portfolio_first", True) else None
    style, style_note = ("single", None) if r.style.plain else choose_style(
        r.style,
        photo_count=1 + len(more),
        cover=r.c.state.analysis_for(photo.id) or {},
        today=r.today,
        recent_styles=[h.get("style") or "single" for h in components.state.history(limit=5)],
        suggested=plan_item.style,
        popout_available=components.mask_maker is not None,
        sequence_ok=bool(more) and carousels.sequence_order([r.known_time(p) for p in [photo, *more]]) is not None,
        max_templates_in_window=max_tpl,
    )
    if style == "popout" and (why := r.cut_out(photo)):
        style, style_note = FALLBACK, f"No pop-out today: {why}. Today's photo was set as a colour palette instead."
    if style_note:
        r.notes.append(style_note)
    if style == "grid":
        more = more[: grid_size(1 + len(more)) - 1]  # a grid holds 2, 3, 4, 6 or 9 photos
    elif style in SINGLE_STYLES:
        more = []  # one photo; the planner's others stay unposted
    elif style in MULTI_STYLES:
        more = more[: MULTI_STYLES[style] - 1]
    look = r.look_for(style, photo, 1 + len(more)) if style != "single" else None
    color_grade = "natural" if style == "popout" else (plan_item.color_grade or "natural")
    caption_mode = plan_item.caption_mode or "field_note"
    if style != "single":
        log.info("Today's post is drawn in the %s style with the %s look, grade %s (%s).", style, look.name, color_grade, r.style.switched_by)
    caption = r.compose(photo, plan_item, more, style, look)
    if style == "single":
        jpegs, alts = r.post_images(photo, more, color_grade=color_grade), [caption.alt_text, *caption.more_alt_texts]
    else:
        jpegs, alts = r.styled_slides(style, photo, more, caption, look, color_grade=color_grade)
        style = r.drawn_style or style
        if style == "popout" and (footer := popout_footer(profile.selection)):
            caption.footer = footer

    result = PostResult(
        profile=profile.name,
        photo=photo,
        caption=caption,
        published=False,
        plan_reason=plan_item.reason,
        more_photos=more,
        style=style,
        color_grade=color_grade,
        caption_mode=caption_mode,
        chapter_title=plan_item.chapter_title,
    )
    result.notes.extend(r.notes)
    if style != "single":
        result.notes.append(f"Drawn in the {style} style ({look.name} look): {len(jpegs)} slide{'s' if len(jpegs) > 1 else ''}.")
    if components.usage is not None:
        result.usage = components.usage.summary()
    if style == "single" and any(r.image(p).padded for p in [photo, *more]):
        result.notes.append("A photo was outside Instagram's 4:5 to 1.91:1 range, so a border was added.")

    if not publish:
        out = drafts_dir / profile.name / f"{r.today.isoformat()}_{_safe_name(photo.name)}"
        out.mkdir(parents=True, exist_ok=True)
        if len(jpegs) > 1:
            for n, jpeg in enumerate(jpegs, 1):
                (out / f"{n}.jpg").write_bytes(jpeg)
        else:
            (out / "image.jpg").write_bytes(jpegs[0])
        (out / "caption.txt").write_text(caption.render() + "\n", encoding="utf-8")
        (out / "alt_text.txt").write_text("\n".join(alts) + "\n", encoding="utf-8")
        styled = (
            (f"Style: {style}\nLook: {look.name if look else 'plain'}\n" if style != "single" else "")
            + f"Color grade: {color_grade}\nCaption mode: {caption_mode}\n"
            + ("".join(f"Text on the image ({k}): {v}\n" for k, v in caption.overlay.items()) if style != "single" else "")
        )
        (out / "plan.txt").write_text(f"{plan_item.reason}\nAngle: {plan_item.angle}\n{styled}", encoding="utf-8")
        result.draft_dir = str(out)
        return result

    if components.host is None or components.publisher is None:
        raise RuntimeError("Publishing needs both an image host and a publisher.")
    if style == "single":
        keys = [f"{profile.name}-{photo_key(p.id)[len('h:'):]}.jpg" for p in [photo, *more]]  # never the Drive ID: the repo is public
    else:
        keys = [f"{profile.name}-{photo_key(photo.id)[len('h:'):]}-{style}-{n}.jpg" for n in range(1, len(jpegs) + 1)]
    cover_meta = r.notes_for(photo)
    location_id = resolve_location_id(cover_meta, profile)
    loc_kw = {"location_id": location_id} if location_id else {}
    uploaded: list[str] = []
    try:
        urls = []
        for key, jpeg in zip(keys, jpegs):
            urls.append(components.host.upload(key, jpeg))
            uploaded.append(key)
        if len(urls) > 1:
            media_id = components.publisher.publish_carousel(urls, caption.render(), alts, **loc_kw)
        else:
            media_id = components.publisher.publish_image(urls[0], caption.render(), alts[0] if alts else caption.alt_text, **loc_kw)
    finally:
        for key in uploaded:
            try:
                components.host.delete(key)
            except Exception:  # cleanup failure should not hide the real outcome
                log.warning("Could not delete temporary image %s", key)
    post_meta = {
        "category": cover_meta.get("category"),
        "mood": cover_meta.get("mood"),
        "shot_style": cover_meta.get("shot_style"),
        "orientation": cover_meta.get("orientation"),
        "colors": cover_meta.get("colors"),
        "time_of_day": cover_meta.get("time_of_day"),
        "is_carousel": bool(more) or len(jpegs) > 1,
    }
    components.state.record_post(
        photo.id,
        photo_name=photo.name,
        media_id=media_id,
        caption=caption.render(),
        hashtags=caption.hashtags,
        plan_reason=plan_item.reason,
        more_photo_ids=[p.id for p in more],
        color_grade=color_grade,
        caption_mode=caption_mode,
        chapter_title=plan_item.chapter_title,
        meta=post_meta,
        **({"style": style, "look": look.name} if style != "single" and look else {}),
    )
    if profile.selection.get("strategy") == "chapters":
        _pop_published_from_queue(components.state, photo.id)
    result.published = True
    result.media_id = media_id
    if components.usage is not None:
        result.usage = components.usage.summary()
    return result


def plan_days(
    profile: Profile,
    components: Components,
    days: int,
    today: date | None = None,
    *,
    replan: bool = False,
    persist_queue: bool = False,
) -> list[tuple[Photo, PlanItem]]:
    """What the planner would post over the next few days. Posts nothing."""
    r = Run(profile, components, today)
    unposted, _ = r.unposted()
    r.analyse_new(unposted)
    return r.plan(unposted, horizon=days, replan=replan, persist_queue=persist_queue)


def plan_chapters_view(
    profile: Profile,
    components: Components,
    today: date | None = None,
    *,
    replan: bool = False,
) -> tuple[list[dict], dict[str, Photo]]:
    """Builds or reads the visual-chapter queue for a profile, returning serialized chapters and photo lookup."""
    r = Run(profile, components, today)
    unposted, _ = r.unposted()
    r.analyse_new(unposted)
    eligible = r.chosen_kind(r.eligible(unposted))
    by_key = {photo_key(p.id): p for p in eligible}
    existing = [] if replan else list((components.state.queue or {}).get("chapters") or [])
    if not existing or not any(it.get("photo_key") in by_key for ch in existing for it in (ch.get("items") or [])):
        r.plan(unposted, horizon=max(len(eligible), 6), replan=True, persist_queue=True)
        existing = list((components.state.queue or {}).get("chapters") or [])
    return existing, by_key


def build_grid_preview(
    profile: Profile,
    components: Components,
    *,
    today: date | None = None,
    drafts_dir: Path = DRAFTS_DIR,
) -> Path:
    """Renders a 3x3 Instagram profile grid contact sheet (next 3 planned + last 6 posted) locally."""
    r = Run(profile, components, today)
    all_photos = components.source.list_photos()
    by_key = {photo_key(p.id): p for p in all_photos}
    unposted, _ = r.unposted()
    r.analyse_new(unposted)
    planned = r.plan(unposted, horizon=3) if unposted else []
    posted_entries = sorted(components.state.posts.items(), key=lambda kv: kv[1].get("posted_at", ""), reverse=True)[:6]

    # Instagram displays newest top-left -> older bottom-right: [next[2], next[1], next[0], hist[0]..hist[5]].
    upcoming_tiles = [
        {"photo": p, "grade": item.color_grade or "natural", "label": f"NEXT #{idx + 1} · {p.name}"}
        for idx, (p, item) in reversed(list(enumerate(planned)))
    ]
    posted_tiles = [
        {
            "photo": by_key.get(k),
            "grade": post.get("color_grade") or "natural",
            "label": f"{post.get('posted_at', '')[:10]} · {post.get('style') or 'single'}",
        }
        for k, post in posted_entries
    ]
    slots = (upcoming_tiles + posted_tiles)[:9]
    while len(slots) < 9:
        slots.append({"photo": None, "grade": "natural", "label": "empty"})

    tile_w, tile_h, gap = 360, 450, 6
    grid = Image.new("RGB", (3 * tile_w + 2 * gap, 3 * tile_h + 2 * gap), (255, 255, 255))
    grading_cfg = profile.image.get("color_grading") or {}
    intensity = float(grading_cfg.get("intensity", 0.65))
    for i, slot in enumerate(slots):
        col, row = i % 3, i // 3
        x, y = col * (tile_w + gap), row * (tile_h + gap)
        photo = slot["photo"]
        if photo is not None:
            try:
                img = layouts.load_photo(r.raw_bytes(photo))
                if slot["grade"] in COLOR_GRADES and slot["grade"] != "natural":
                    img = apply_color_grade(img, slot["grade"], intensity=intensity)
                tile = layouts.cover(img, (tile_w, tile_h))
                grid.paste(tile, (x, y))
                continue
            except Exception as err:
                log.warning("Could not render %s in grid preview (%s).", photo.name, err)
        placeholder = Image.new("RGB", (tile_w, tile_h), (235, 236, 240))
        grid.paste(placeholder, (x, y))

    out_dir = drafts_dir / "grid-preview"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{profile.name}.jpg"
    out_path.write_bytes(layouts.to_jpeg(grid, quality=92))
    return out_path
