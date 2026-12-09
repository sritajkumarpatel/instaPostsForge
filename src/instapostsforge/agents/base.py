"""What each AI agent is asked to do. The pipeline only talks to this interface."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date

from ..models import Caption


@dataclass
class PlanItem:
    photo_id: str  # the photo to post, or the cover (first photo) of a multi-photo post
    reason: str
    angle: str
    extra_ids: list[str] = field(default_factory=list)  # the other photos of a multi-photo post, in order
    style: str | None = None  # the post style the planner chose, when the style is "any" (styles.py)
    color_grade: str | None = None
    caption_mode: str | None = None
    chapter_title: str | None = None


@dataclass
class ChapterItem:
    title: str
    color_grade: str
    items: list[PlanItem]


@dataclass
class SetPhoto:
    """One more photo of a multi-photo post, as the caption writer and reviewer see it."""

    image_jpeg: bytes
    analysis: dict


@dataclass
class Review:
    approved: bool
    feedback: str = ""
    failed: list[str] = field(default_factory=list)  # checklist items that failed, e.g. ["hashtags"]


class AIWorkflow(ABC):
    @abstractmethod
    def analyze(self, image_jpeg: bytes, *, photo_name: str) -> dict:
        """Photo analyst: describes one photo once, for every later step."""

    @abstractmethod
    def plan(
        self,
        candidates: list[dict],
        history: list[dict],
        *,
        today: date,
        horizon: int,
        photo_sets: dict | None = None,
        style_options: dict[str, str] | None = None,
    ) -> list[PlanItem]:
        """Planner: orders unposted photos for the coming days. The first item is today's post.
        When photo_sets is given, an item may instead be 2 or more photos of one set, posted together.
        When style_options is given, each item also names the post style to draw it in."""

    def plan_chapters(
        self,
        candidates: list[dict],
        history: list[dict],
        *,
        today: date,
        chapter_size: int = 6,
        min_chapter_size: int = 3,
        photo_sets: dict | None = None,
        style_options: dict[str, str] | None = None,
    ) -> list[ChapterItem]:
        """Optional batch planner: groups candidates into 6-post (or 3-post) grid chapters."""
        items = self.plan(
            candidates,
            history,
            today=today,
            horizon=min(len(candidates), chapter_size * 2),
            photo_sets=photo_sets,
            style_options=style_options,
        )
        chapters = []
        for i in range(0, len(items), chapter_size):
            chunk = items[i : i + chapter_size]
            if len(chunk) >= min_chapter_size or not chapters:
                chapters.append(ChapterItem(title=f"Chapter {len(chapters) + 1}", color_grade=chunk[0].color_grade or "natural", items=chunk))
        return chapters

    @abstractmethod
    def write_caption(
        self,
        image_jpeg: bytes,
        *,
        analysis: dict,
        angle: str,
        recent_captions: list[str],
        top_captions: list[str],
        feedback: str = "",
        more_photos: list[SetPhoto] | None = None,
        style_brief: str = "",
        caption_mode: str | None = None,
    ) -> Caption:
        """Caption writer: caption text, optional quote and alt text (hashtags left empty).
        For a multi-photo post, image_jpeg and analysis are the cover and more_photos the rest, in order.
        For a styled post, style_brief says what text goes on the image; it comes back in Caption.overlay."""

    @abstractmethod
    def choose_hashtags(
        self,
        *,
        analysis: dict,
        caption_text: str,
        recent_tag_sets: list[list[str]],
        tag_stats: dict[str, dict],
        feedback: str = "",
        more_analyses: list[dict] | None = None,
    ) -> list[str]:
        """Hashtag strategist: a small, varied, specific set of tags."""

    @abstractmethod
    def review(
        self,
        image_jpeg: bytes,
        *,
        caption: Caption,
        analysis: dict | None = None,
        more_photos: list[SetPhoto] | None = None,
        caption_mode: str | None = None,
    ) -> Review:
        """Reviewer: approves the post, or sends it back with feedback and the checklist items that failed."""
