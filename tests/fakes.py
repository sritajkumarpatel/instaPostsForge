"""Fake sources, AI, host and publisher so the workflow can be tested without accounts."""

from __future__ import annotations

from instapostsforge.agents import AIWorkflow, ChapterItem, PlanItem, Review
from instapostsforge.hosting import ImageHost
from instapostsforge.models import Caption, Photo
from instapostsforge.publishers import Publisher
from instapostsforge.sources import PhotoSource


class FakeSource(PhotoSource):
    def __init__(self, files: dict[str, bytes]):
        self.files = files
        self.downloads = 0

    def list_photos(self):
        return [Photo(id=name, name=name) for name in sorted(self.files)]

    def download(self, photo):
        self.downloads += 1
        return self.files[photo.id]


class FakeAI(AIWorkflow):
    """Scripted answers; records what each agent was asked."""

    def __init__(self, *, plan_order=None, captions=None, tag_sets=None, reviews=None, fail=(), analyses=None, quotes=None, extras=None, overlays=None, styles=None, chapters=None):
        self.styles = styles or {}  # photo ID -> the post style the planner picks for it
        self.overlays = list(overlays or [])  # text for styled images, one dict per caption written
        self.plan_order = plan_order
        self.extras = extras or {}  # cover photo ID -> the other photos the planner puts with it
        self.captions = list(captions or [])
        self.tag_sets = list(tag_sets or [])
        self.reviews = list(reviews or [])
        self.fail = set(fail)
        self.analyses = analyses or {}
        self.quotes = list(quotes or [])
        self.chapters = list(chapters) if chapters is not None else None
        self.calls: dict[str, list] = {"analyze": [], "plan": [], "plan_chapters": [], "caption": [], "tags": [], "review": []}

    def analyze(self, image_jpeg, *, photo_name):
        self.calls["analyze"].append(photo_name)
        if "analyze" in self.fail:
            raise RuntimeError("analyst down")
        base = {
            "subject": f"subject of {photo_name}",
            "main_subject": f"thing {photo_name}",
            "category": "street",
            "mood": "calm",
            "shot_style": "street_candid",
            "quality_score": 7,
        }
        return {**base, **self.analyses.get(photo_name, {})}

    def plan(self, candidates, history, *, today, horizon, photo_sets=None, style_options=None):
        self.calls["plan"].append({"candidates": candidates, "history": history, "horizon": horizon, "photo_sets": photo_sets, "style_options": style_options})
        if "plan" in self.fail:
            raise RuntimeError("planner down")
        # Code shuffles the candidates; by default this fake plans them best first, like a planner would.
        default = [c["photo_id"] for c in sorted(candidates, key=lambda c: (-c.get("quality_score", 0), c["photo_id"]))]
        order = self.plan_order or default
        return [PlanItem(pid, f"because {pid}", f"angle for {pid}", list(self.extras.get(pid, [])), self.styles.get(pid)) for pid in order]

    def plan_chapters(self, candidates, history, *, today, chapter_size=6, min_size=3, max_templates=2, photo_sets=None, style_options=None):
        self.calls["plan_chapters"].append({"candidates": candidates, "history": history, "chapter_size": chapter_size, "min_size": min_size, "max_templates": max_templates, "style_options": style_options})
        if "plan_chapters" in self.fail:
            raise RuntimeError("chapter planner down")
        if self.chapters is not None:
            return list(self.chapters)
        return super().plan_chapters(
            candidates,
            history,
            today=today,
            chapter_size=chapter_size,
            min_size=min_size,
            max_templates=max_templates,
            photo_sets=photo_sets,
            style_options=style_options,
        )

    def write_caption(self, image_jpeg, *, analysis, angle, recent_captions, top_captions, feedback="", more_photos=None, style_brief="", caption_mode=None):
        self.calls["caption"].append(
            {
                "angle": angle,
                "feedback": feedback,
                "analysis": analysis,
                "more_photos": more_photos,
                "style_brief": style_brief,
                "caption_mode": caption_mode,
                "image_jpeg": image_jpeg,
            }
        )
        text = self.captions.pop(0) if self.captions else "Quiet streets after rain."
        quote = self.quotes.pop(0) if self.quotes else None
        more_alts = [f"Photo {n} of the set." for n in range(2, 2 + len(more_photos or []))]
        default = {"title": "Quiet streets", "line": "The city after rain.", "note": "Same roads"}
        if "hand-drawn" in style_brief or "close crop" in style_brief:
            default.update({"mark1": "still warm", "mark2": "six pm light"})
        if "editorial poster" in style_brief:
            default = {"kicker": "Road trips", "title": "Somewhere ahead", "line": "Good roads, brighter days", "tag1": "Roads", "tag2": "People"}
        overlay = (self.overlays.pop(0) if self.overlays else default) if style_brief else {}
        return Caption(text=text, hashtags=[], alt_text="A wet street at night.", quote=quote, more_alt_texts=more_alts, overlay=overlay)

    def choose_hashtags(self, *, analysis, caption_text, recent_tag_sets, tag_stats, feedback="", more_analyses=None):
        self.calls["tags"].append({"recent": recent_tag_sets, "stats": tag_stats, "feedback": feedback, "more": more_analyses})
        return self.tag_sets.pop(0) if self.tag_sets else ["#streetphotography", "#rain", "#citylights"]

    def review(self, image_jpeg, *, caption, analysis=None, more_photos=None, caption_mode=None):
        self.calls["review"].append(caption.render())
        self.reviewed_photo_counts = [*getattr(self, "reviewed_photo_counts", []), 1 + len(more_photos or [])]
        return self.reviews.pop(0) if self.reviews else Review(approved=True)


class FakeHost(ImageHost):
    def __init__(self):
        self.uploaded, self.deleted = {}, []

    def upload(self, key, jpeg):
        self.uploaded[key] = jpeg
        return f"https://example.com/{key}"

    def delete(self, key):
        self.deleted.append(key)


class FakePublisher(Publisher):
    def __init__(self, insights=None):
        self.posts = []
        self.locations = []
        self.insights = insights or {}
        self.counter = 0

    def publish_image(self, image_url, caption, alt_text=None, *, location_id=None):
        self.counter += 1
        self.posts.append((image_url, caption, alt_text))
        self.locations.append(location_id)
        return f"media-{self.counter}"

    def publish_carousel(self, image_urls, caption, alt_texts=None, *, location_id=None):
        self.counter += 1
        self.posts.append((list(image_urls), caption, list(alt_texts or [])))
        self.locations.append(location_id)
        return f"media-{self.counter}"

    def fetch_insights(self, media_id, metrics):
        return self.insights.get(media_id, {"reach": 100})


class FakeMaskMaker:
    """Stands in for the cut-out model: returns a drawn mask instead of running one.

    `shapes` are boxes as fractions (left, top, right, bottom), drawn solid; `soft` draws them at half
    strength instead, like a model that isn't sure."""

    name = "fake"

    def __init__(self, shapes=((0.35, 0.2, 0.65, 0.8),), soft: bool = False):
        self.shapes = shapes
        self.soft = soft
        self.calls = 0

    def __call__(self, image):
        from PIL import Image, ImageDraw

        self.calls += 1
        mask = Image.new("L", image.size, 0)
        draw = ImageDraw.Draw(mask)
        w, h = image.size
        for left, top, right, bottom in self.shapes:
            draw.rectangle((left * w, top * h, right * w - 1, bottom * h - 1), fill=150 if self.soft else 255)
        return mask
