"""The five agents. Prompts live in instapostsforge/prompts/*.md; a ModelClient sends them to the provider."""

from __future__ import annotations

import json
import logging
import time
from datetime import date
from pathlib import Path
from importlib import resources
from string import Template
from typing import TypeVar

from pydantic import BaseModel

from ..models import Caption
from ..usage import UsageLog
from .base import AIWorkflow, ChapterItem, PlanItem, Review, SetPhoto
from .clients import Image, ModelClient, Part, Text
from .playbooks import Playbooks
from .schemas import CaptionDraft, ChapterPlan, HashtagSet, PhotoAnalysis, Plan, ReviewResult

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)

AGENTS = ("analyst", "planner", "caption_writer", "hashtags", "reviewer")

ACCOUNT_FIELDS = (
    ("niche", "What the account is about"),
    ("audience", "Who follows it"),
    ("location", "Where the photographer is based"),
    ("voice", "How the account sounds"),
    ("avoid", "Never write about or in this way"),
    ("ending_style", "Preferred way to end a caption"),
)

QUOTE_RULES = {
    "always": "Always include one quote that fits the mood of the photo.",
    "when_fitting": "Leave quotes out for everyday photos; use a quote only for a verified sacred mantra/shloka on a devotional post or when a short original line truly elevates the image.",
    "never": "Do not include a quote.",
}

CAPTION_MODE_GUIDES = {
    "title_fragment": (
        "Mode: title_fragment (2 to 7 words). Write a quiet, understated title, place, or time fragment "
        "(e.g. 'waiting for the light.' or 'bengaluru, 6:20 am.'). Do NOT write full explanatory sentences, "
        "do NOT ask a question, and do NOT add emojis."
    ),
    "field_note": (
        "Mode: field_note (1 short sentence, under 95 chars). Write a grounded documentary note about light, "
        "weather, timing, or place—like a photographer's margin note (e.g. 'The fog lifted for four minutes, "
        "then closed back in.'). Do NOT ask a question."
    ),
    "dry_one_liner": (
        "Mode: dry_one_liner (1 short sentence, under 100 chars). An observant, lightly wry line about a small "
        "truth in the frame (great for street timing, animals, city details). Do NOT ask a question or force a pun."
    ),
    "micro_story": (
        "Mode: micro_story (1 to 3 crisp sentences, up to the character limit). Share a concrete moment around the "
        "frame—what happened just before, how long you waited, or what you heard—rather than narrating obvious pixels. "
        "End on a clear statement, NOT a question."
    ),
    "gentle_question": (
        "Mode: gentle_question (1 to 2 short sentences). One natural observation followed by one unforced question "
        "a friend would actually ask. Keep it plain—no 'let me know in the comments' bait."
    ),
    "devotional": (
        "Mode: devotional. Reverent, personal tone following 'Deities, temples and festivals' in standing instructions; "
        "end with the traditional devotional greeting/jaikara, never a question."
    ),
}


def load_prompt(name: str) -> str:
    return resources.files("instapostsforge.prompts").joinpath(f"{name}.md").read_text(encoding="utf-8")


class AgentWorkflow(AIWorkflow):
    def __init__(self, settings: dict, client: ModelClient, usage_log: UsageLog | None = None):
        self.settings = settings
        self.model = settings["model"]  # filled in by providers.resolve
        self.client = client
        self.usage_log = usage_log
        self.account_notes = self._account_notes(settings)
        self.standing_instructions = self._load_instructions(settings.get("instructions_file"))
        self.playbooks = Playbooks.load(settings.get("playbooks_dir"))

    @staticmethod
    def _account_notes(settings: dict) -> str:
        account = dict(settings.get("account") or {})
        if settings.get("account_theme") and not account.get("niche"):  # older configs
            account["niche"] = settings["account_theme"]
        lines = [f"- {label}: {account[key]}" for key, label in ACCOUNT_FIELDS if account.get(key)]
        if settings.get("extra_instructions"):
            lines.append(f"- Also keep in mind: {settings['extra_instructions']}")
        if not lines:
            return ""
        return "\n## About this account\n\n" + "\n".join(lines) + "\n"

    def _prompt(self, name: str, **values) -> str:
        values.setdefault("caption_max", int(self.settings.get("max_caption_text_chars", 150)))
        return Template(load_prompt(name)).safe_substitute(account_notes=self.account_notes, **values)

    @staticmethod
    def _load_instructions(path: str | None) -> str:
        if not path:
            return ""
        file = Path(path)
        if not file.exists():
            log.warning("AI instructions file %s not found; continuing without it.", path)
            return ""
        return file.read_text(encoding="utf-8").strip()

    def agent_settings(self, agent: str) -> dict:
        """Model, effort and token limit for one agent: its own entry overrides the ai defaults."""
        own = (self.settings.get("agents") or {}).get(agent) or {}
        return {
            "model": own.get("model", self.model),
            "effort": own.get("effort", self.settings.get("effort")),
            "max_tokens": int(own.get("max_tokens", self.settings.get("max_tokens", 16000))),
        }

    def _ask(self, agent: str, system: str, parts: list[Part], schema: type[T]) -> T:
        cfg = self.agent_settings(agent)
        if self.standing_instructions:
            system += "\n\n# Standing instructions from the account owner\n\n" + self.standing_instructions
        started = time.monotonic()
        try:
            reply = self.client.ask(
                model=cfg["model"], effort=cfg["effort"], max_tokens=cfg["max_tokens"], system=system, parts=parts, schema=schema
            )
        except Exception as err:
            if self.usage_log:
                self.usage_log.record(
                    agent=agent, provider=self.client.provider, model=cfg["model"],
                    seconds=time.monotonic() - started, ok=False, error=str(err),
                )
            raise
        if self.usage_log:
            self.usage_log.record(
                agent=agent,
                provider=self.client.provider,
                model=cfg["model"],
                tokens=reply.tokens,
                seconds=time.monotonic() - started,
                ok=reply.stop == "done",
                error="" if reply.stop == "done" else reply.detail or reply.stop,
            )
        if reply.stop == "refused":
            raise RuntimeError(f"The model declined the {agent} request.")
        if reply.parsed is None:
            raise RuntimeError(f"No usable {schema.__name__} returned ({reply.detail or reply.stop}).")
        return reply.parsed

    def analyze(self, image_jpeg: bytes, *, photo_name: str) -> dict:
        result = self._ask(
            "analyst",
            self._prompt("analyst"),
            [Image(image_jpeg), Text(f"File name: {photo_name}\n\nAnalyse this photo.")],
            PhotoAnalysis,
        )
        return result.model_dump()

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
        planning = self.settings.get("planning") or {}
        brief = {
            "today": today.isoformat(),
            "weekday": today.strftime("%A"),
            "plan_this_many_days": horizon,
            "unposted_photos": candidates,
            "recent_posts_newest_first": history,
        }
        if photo_sets:
            brief["photo_sets"] = photo_sets
        else:
            brief["photo_sets"] = "Multi-photo posts are off today: plan single photos only."
        if style_options:
            brief["post_styles"] = style_options
        result = self._ask(
            "planner",
            self._prompt(
                "planner",
                max_same_mood=planning.get("max_same_mood_per_7_days", 2),
                subject_days=planning.get("no_repeat_subject_days", 3),
            ),
            [Text(json.dumps(brief, ensure_ascii=False, indent=1))],
            Plan,
        )
        return [
            PlanItem(
                p.photo_id,
                p.reason,
                p.angle,
                list(p.extra_photo_ids),
                p.style if style_options and p.style in style_options else None,
                color_grade=p.color_grade,
                caption_mode=p.caption_mode,
            )
            for p in result.order
        ]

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
        planning = self.settings.get("planning") or {}
        brief = {
            "today": today.isoformat(),
            "weekday": today.strftime("%A"),
            "chapter_size": chapter_size,
            "min_chapter_size": min_chapter_size,
            "unposted_photos": candidates,
            "recent_posts_newest_first": history,
            "photo_sets": photo_sets or "Multi-photo posts are off today: plan single photos only.",
        }
        if style_options:
            brief["post_styles"] = style_options
        result = self._ask(
            "planner",
            self._prompt(
                "chapter_planner",
                chapter_size=chapter_size,
                min_chapter_size=min_chapter_size,
                subject_days=planning.get("no_repeat_subject_days", 3),
            ),
            [Text(json.dumps(brief, ensure_ascii=False, indent=1))],
            ChapterPlan,
        )
        return [
            ChapterItem(
                title=ch.title,
                color_grade=ch.color_grade,
                items=[
                    PlanItem(
                        p.photo_id,
                        p.reason,
                        p.angle,
                        list(p.extra_photo_ids),
                        p.style if style_options and p.style in style_options else None,
                        color_grade=p.color_grade or ch.color_grade,
                        caption_mode=p.caption_mode,
                        chapter_title=ch.title,
                    )
                    for p in ch.photos
                ],
            )
            for ch in result.chapters
        ]

    @staticmethod
    def _photos_content(image_jpeg: bytes, analysis: dict, more_photos: list[SetPhoto] | None) -> tuple[list[Part], str]:
        """The image blocks and the analyst's notes, for one photo or every photo of a multi-photo post."""
        if not more_photos:
            return [Image(image_jpeg)], f"Analyst's notes:\n{json.dumps(analysis, ensure_ascii=False)}"
        blocks, notes = [], []
        for n, (jpeg, notes_for) in enumerate([(image_jpeg, analysis), *((p.image_jpeg, p.analysis) for p in more_photos)], 1):
            blocks += [Text(f"Photo {n}{' (cover)' if n == 1 else ''}:"), Image(jpeg)]
            notes.append(f"Photo {n}: {json.dumps(notes_for, ensure_ascii=False)}")
        intro = f"This is a multi-photo post of {len(blocks) // 2} photos, shown in this order; photo 1 is the cover."
        return blocks, intro + "\n\nAnalyst's notes:\n" + "\n".join(notes)

    def write_caption(
        self,
        image_jpeg,
        *,
        analysis,
        angle,
        recent_captions,
        top_captions,
        feedback="",
        more_photos=None,
        style_brief="",
        caption_mode=None,
    ):
        mode = caption_mode or analysis.get("caption_mode") or "field_note"
        system = self._prompt(
            "caption_writer",
            quote_rule=QUOTE_RULES.get(self.settings.get("quote", "when_fitting"), QUOTE_RULES["when_fitting"]),
            language=self.settings.get("language", "English"),
            playbook=self.playbooks.for_photo(analysis),
            style_brief=style_brief or "Nothing is written on the image today: leave every overlay field empty.",
            caption_mode=mode,
            caption_mode_guide=CAPTION_MODE_GUIDES.get(mode, CAPTION_MODE_GUIDES["field_note"]),
        )
        blocks, notes = self._photos_content(image_jpeg, analysis, more_photos)
        grade_note = ""
        if analysis.get("color_grade") == "schaller_mono":
            grade_note = "\nVisual presentation: black-and-white monochrome; do not mention colour names unless metaphorical.\n"
        text = (
            f"{notes}\n"
            f"{grade_note}\n"
            f"Caption mode: {mode}\n"
            f"Angle chosen by the planner: {angle or 'your choice'}\n\n"
            f"Recent captions (do not repeat their openings or structure):\n" + ("\n---\n".join(recent_captions) or "(none yet)") + "\n\n"
            "Captions that performed best so far:\n" + ("\n---\n".join(top_captions) or "(no results yet)")
        )
        if feedback:
            text += f"\n\nThe reviewer sent the previous draft back with this feedback:\n{feedback}"
        draft = self._ask("caption_writer", system, [*blocks, Text(text)], CaptionDraft)
        more_alts = list(draft.more_alt_texts[: len(more_photos or [])])
        more_alts += [""] * (len(more_photos or []) - len(more_alts))  # a missing alt text is left out, never invented
        return Caption(
            text=draft.caption,
            hashtags=[],
            alt_text=draft.alt_text,
            quote=draft.quote,
            quote_author=draft.quote_author if draft.quote_is_attributed else None,
            more_alt_texts=more_alts,
            overlay={
                k: v.strip()
                for k, v in (
                    ("title", draft.overlay_title),
                    ("line", draft.overlay_line),
                    ("note", draft.overlay_note),
                    *((f"mark{n}", m) for n, m in enumerate(draft.overlay_marks[:3], 1)),
                    ("kicker", draft.overlay_kicker),
                    *((f"tag{n}", t) for n, t in enumerate(draft.overlay_tags[:4], 1)),
                )
                if style_brief and v and v.strip()
            },
        )

    def choose_hashtags(self, *, analysis, caption_text, recent_tag_sets, tag_stats, feedback="", more_analyses=None):
        tags = self.settings.get("hashtags") or {}
        system = self._prompt(
            "hashtags", min_tags=tags.get("min", 3), max_tags=tags.get("max", 5), playbook=self.playbooks.for_photo(analysis)
        )
        brief = {
            "photo": analysis,
            **({"other_photos_in_this_multi_photo_post": more_analyses} if more_analyses else {}),
            "caption": caption_text,
            "recent_tag_sets_newest_first": recent_tag_sets,
            "tag_results": tag_stats,
        }
        text = json.dumps(brief, ensure_ascii=False, indent=1)
        if feedback:
            text += f"\n\nThe reviewer's feedback on the previous set:\n{feedback}"
        result = self._ask("hashtags", system, [Text(text)], HashtagSet)
        for t in result.hashtags:
            log.info("Hashtag %s (%s): %s", t.tag, t.role, t.reason)
        return [t.tag for t in result.hashtags]

    def review(self, image_jpeg, *, caption, analysis=None, more_photos=None, caption_mode=None):
        analysis = analysis or {}
        mode = caption_mode or analysis.get("caption_mode") or "field_note"
        blocks, notes = self._photos_content(image_jpeg, analysis, more_photos)
        alt = caption.alt_text
        if more_photos:
            alt = "\n".join(f"Photo {n}: {a or '(none)'}" for n, a in enumerate([caption.alt_text, *caption.more_alt_texts], 1))
        text = (
            f"{notes}\n\n"
            f"Caption mode: {mode}\n"
            f"Caption:\n{caption.text}\n\nQuote: {caption.quote or '(none)'}"
            f"{' by ' + caption.quote_author if caption.quote_author else ''}\n\n"
            f"Hashtags: {' '.join(caption.hashtags)}\n\nAlt text: {alt}"
        )
        if caption.overlay:
            text += "\n\nText drawn on the image: " + "; ".join(f"{k}: \"{v}\"" for k, v in caption.overlay.items())
        system = self._prompt(
            "reviewer",
            playbook=self.playbooks.for_photo(analysis),
            caption_mode=mode,
            caption_mode_guide=CAPTION_MODE_GUIDES.get(mode, CAPTION_MODE_GUIDES["field_note"]),
        )
        result = self._ask("reviewer", system, [*blocks, Text(text)], ReviewResult)
        failed = [c for c in result.checks if not c.passed]
        # A failed checklist item means revise, even if the model's verdict said approve.
        if result.verdict == "approve" and not failed:
            return Review(approved=True)
        feedback = result.feedback or "; ".join(f"{c.item}: {c.note or 'failed'}" for c in failed)
        return Review(approved=False, feedback=feedback or "The reviewer asked for a revision.", failed=[c.item for c in failed])
