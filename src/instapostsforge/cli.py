"""Command line entry point: `forge <command> --profile <name>`."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

from . import pipeline
from .config import DEFAULT_CONFIG_PATH, ConfigError, env_value, list_profiles, load_profile
from .usage import format_table, load_month, summarize, write_report


def _summary_lines(result) -> list[str]:
    if result.published:
        status = f"Published (media ID {result.media_id})"
    else:
        status = f"Preview only, nothing was posted to Instagram. Draft saved to `{result.draft_dir}`; to publish, run with mode **post**."
    title = result.photo.name if not result.more_photos else f"{len(result.photos)} photos, cover {result.photo.name}"
    if result.style != "single":
        title += f" ({result.style} style)"
    lines = [
        f"## {result.profile}: {title}",
        "",
        f"**Status:** {status}",
        f"**Why this photo:** {result.plan_reason}",
        f"**Visual & voice:** grade={result.color_grade}, caption={result.caption_mode}",
        "",
        "```",
        result.caption.render(),
        "```",
        f"**Alt text:** {result.caption.alt_text}",
    ]
    if result.caption.overlay:
        lines += ["", "**Text on the image:** " + " / ".join(result.caption.overlay.values())]
    if result.more_photos:
        lines += ["", "**Photos, in order:** " + ", ".join(p.name for p in result.photos)]
    lines += [f"- {note}" for note in result.notes]
    if result.usage:
        lines += ["", "**AI usage this run**", "", *format_table(result.usage)]
    return lines


def _report(result) -> None:
    lines = _summary_lines(result)
    print("\n".join(lines))
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:  # shows on the GitHub Actions run page
        with open(summary_file, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


def _audit(components) -> None:
    """Write the run's token audit report, even when the run stopped early."""
    path = write_report(components.usage) if components.usage is not None else None
    if path:
        print(f"Token audit report: {path}")


def cmd_profiles(args) -> int:
    for name in list_profiles(args.config):
        print(name)
    return 0


def cmd_preview(args) -> int:
    profile = load_profile(args.profile, args.config)
    components = pipeline.Components.from_profile(profile, publish=False, command="preview")
    try:
        _report(pipeline.run(profile, components, publish=False))
    finally:
        _audit(components)
    return 0


def cmd_post(args) -> int:
    profile = load_profile(args.profile, args.config)
    components = pipeline.Components.from_profile(profile, publish=True, command="post")
    try:
        _report(pipeline.run(profile, components, publish=True))
    finally:
        _audit(components)
    return 0


def cmd_plan(args) -> int:
    profile = load_profile(args.profile, args.config)
    components = pipeline.Components.from_profile(profile, publish=False, command="plan")
    try:
        plan = pipeline.plan_days(profile, components, args.days, replan=args.replan, persist_queue=args.replan)
    finally:
        _audit(components)
    names = {p.id: p.name for p in components.source.list_photos()}
    for day, (photo, item) in enumerate(plan, start=1):
        extra = f" + {', '.join(names.get(i, i) for i in item.extra_ids)}" if item.extra_ids else ""
        tags = " · ".join(
            part
            for part in (item.chapter_title, item.style, item.color_grade, item.caption_mode)
            if part
        )
        suffix = f" [{tags}]" if tags else ""
        print(f"Day {day}: {photo.name}{extra}{suffix}\n  Why: {item.reason}\n  Angle: {item.angle}\n")
    print("\n".join(format_table(components.usage.summary())))
    return 0


def cmd_chapters(args) -> int:
    profile = load_profile(args.profile, args.config)
    components = pipeline.Components.from_profile(profile, publish=False, command="chapters")
    try:
        chapters, by_key = pipeline.plan_chapters_view(profile, components, replan=args.replan)
    finally:
        _audit(components)
    if not chapters:
        print(f"No visual chapters queued for profile '{args.profile}'.")
        return 0
    for idx, ch in enumerate(chapters, start=1):
        print(f"Chapter {idx}: {ch.get('title') or 'Untitled'} ({ch.get('color_grade') or 'natural'})")
        for n, it in enumerate(ch.get("items") or [], start=1):
            p = by_key.get(it.get("photo_key") or "")
            name = p.name if p else (it.get("photo_key") or "?")
            extras = [by_key[k].name for k in (it.get("extra_keys") or []) if k in by_key]
            extra_txt = f" + {', '.join(extras)}" if extras else ""
            style_txt = it.get("style") or "single"
            mode_txt = it.get("caption_mode") or "field_note"
            print(f"  {n}. {name}{extra_txt} [{style_txt} · {mode_txt}]")
        print()
    print("\n".join(format_table(components.usage.summary())))
    return 0


def cmd_grid_preview(args) -> int:
    profile = load_profile(args.profile, args.config)
    components = pipeline.Components.from_profile(profile, publish=False, command="grid-preview")
    try:
        out_path = pipeline.build_grid_preview(profile, components)
    finally:
        _audit(components)
    print(f"Saved 3x3 grid preview to {out_path}")
    return 0


def cmd_usage(args) -> int:
    from datetime import date

    month = args.month or date.today().strftime("%Y-%m")
    entries = load_month(args.profile, month)
    if not entries:
        print(f"No AI usage recorded for profile '{args.profile}' in {month}.")
        return 0
    runs = len({e["run_id"] for e in entries})
    failed = sum(1 for e in entries if not e.get("ok", True))
    print(f"AI usage for '{args.profile}' in {month}: {runs} runs, {len(entries)} calls, {failed} failed\n")
    print("\n".join(format_table(summarize(entries))))
    models = sorted({e["model"] for e in entries})
    print(f"\nModels used: {', '.join(models)}. Costs are estimates from ai.pricing in config/profiles.yaml.")
    return 0


def cmd_reset(args) -> int:
    from .state import reset_state

    cleared = reset_state(args.profile, keep_catalog=args.keep_catalog)
    kept = " Photo analyses were kept." if args.keep_catalog else ""
    print(f"Cleared state/{args.profile}/: {', '.join(cleared)}. Every photo is unposted again.{kept}")
    return 0


def cmd_check(args) -> int:
    from .publishers import InstagramPublisher
    from .sources import build_source, source_type
    from .state import ProfileState

    profile = load_profile(args.profile, args.config)
    print(check_ai(profile.ai))
    publisher = InstagramPublisher(profile.instagram)
    account = publisher.account()
    print(f"Instagram account: @{account.get('username')} ({account.get('account_type')})")
    print(f"Publishing quota (last 24h): {publisher.publishing_quota()}")
    kind = source_type(profile.source)
    try:
        photos = build_source(profile.source).list_photos()
    except ConfigError:
        raise
    except Exception as err:
        if kind != "r2":
            raise
        # boto3's message can name the bucket, so only the error type and S3 code are shown
        code = (getattr(err, "response", None) or {}).get("Error", {}).get("Code", "")
        raise ConfigError(
            f"Cloudflare R2 refused the request: {type(err).__name__} {code}".rstrip()
            + ". Check R2_ACCOUNT_ID, the access keys, that the token can read the bucket, and the bucket name."
        ) from None
    state = ProfileState(profile.name)
    label = {"google_drive": "Google Drive", "r2": "Cloudflare R2", "local_folder": "local folder"}[kind]
    print(f"Photo source: {label}")
    print(f"Photos in source: {len(photos)}, not yet posted: {len([p for p in photos if not state.is_posted(p.id)])}")
    print(metadata_report(photos))
    return 0


def check_ai(settings: dict) -> str:
    """Confirms the AI provider's key works and its models exist (on Ollama Cloud, with a one-token call)."""
    from .agents.clients import build_client
    from .agents.providers import PROVIDERS, resolve

    settings = resolve(settings)
    provider = PROVIDERS[settings["provider"]]
    client = build_client(provider.name)
    models = sorted({settings["model"], *((a or {}).get("model") for a in (settings.get("agents") or {}).values())} - {None})
    for model in models:
        try:
            client.check(model)
        except Exception as err:  # the SDK's message can echo part of the key, so only its type and status are shown
            status = getattr(err, "status_code", None) or getattr(err, "code", None) or ""
            if not status and any(word in type(err).__name__ for word in ("Connection", "Timeout")):
                raise ConfigError(f"Could not reach {provider.label} ({type(err).__name__}). Try again later.") from None
            raise ConfigError(
                f"{provider.label} rejected {provider.key_env} or model {model}: {type(err).__name__} {status}".rstrip()
                + ". Check the key, its credit and the model name."
            ) from None
    return f"AI provider: {provider.label}, {provider.key_env} works, model{'s' if len(models) > 1 else ''} {', '.join(models)}"


def metadata_report(photos) -> str:
    """How many photos carry a capture time and GPS, which decides how well photos can be grouped."""
    from .imaging import name_time

    total = len(photos)
    if not total:
        return "Photo metadata: no photos to check."
    timed = sum(1 for p in photos if p.taken_at or name_time(p.name))
    located = sum(1 for p in photos if p.location)
    return (
        f"Photo metadata: {timed} of {total} have a capture time, {located} of {total} have a GPS location "
        "(locations are only counted here, never saved)."
    )


def cmd_cutout(args) -> int:
    """Cuts the main subject out of one photo and says whether a pop-out poster could use it. Posts nothing."""
    from .imaging import focus_from
    from .imaging.layouts import load_photo

    try:
        from .imaging import cutout as cut
    except ImportError:
        raise ConfigError('The cut-out needs numpy and onnxruntime: pip install -e ".[cutout]".') from None
    profile = load_profile(args.profile, args.config)
    try:
        return _cutout(args, profile, cut, focus_from, load_photo)
    except cut.CutoutUnavailable as err:
        raise ConfigError(str(err)) from None


def _cutout(args, profile, cut, focus_from, load_photo) -> int:
    import json

    settings = cut.settings_from(profile.selection)
    if args.model:
        settings["model"] = args.model
    focus, need_box = None, True
    if args.file:
        name, original, need_box = Path(args.file).name, Path(args.file).read_bytes(), False
    else:
        from .sources import build_source
        from .state import ProfileState

        source = build_source(profile.source)
        photo = next((p for p in source.list_photos() if args.photo in (p.id, p.name)), None)
        if photo is None:
            raise ConfigError(f"No photo named {args.photo!r} in the photo source.")
        name, original = photo.name, source.download(photo)
        focus = focus_from(ProfileState(profile.name).analysis_for(photo.id))
        if focus is None:
            print("The analyst hasn't described this photo yet (run forge preview or plan first), so the subject-box check fails.")
    image = load_photo(original)
    result = cut.cut_out(image, focus, settings, cut.MaskMaker(settings["model"]), need_box=need_box)
    out = Path(args.drafts) / f"cutout-{pipeline._safe_name(Path(name).stem)}"
    out.mkdir(parents=True, exist_ok=True)
    result.mask.save(out / "mask.png")
    cut.subject_only(image, result.mask).save(out / "subject.png")
    report = {"photo": name, "model": settings["model"], "ok": result.check.ok, "variants": result.check.variants,
              "reasons": result.check.reasons, "stats": result.check.stats}
    (out / "check.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(result.check.summary())
    print(f"Mask and cut-out saved to {out}/ (mask.png, subject.png, check.json).")
    return 0


def cmd_refresh_token(args) -> int:
    from .publishers.instagram import refresh_long_lived_token

    profile = load_profile(args.profile, args.config)
    var = profile.instagram.get("access_token_env")
    data = refresh_long_lived_token(env_value(var))
    days = int(data.get("expires_in", 0)) // 86400
    if args.token_file:  # used by the refresh-token workflow, so the token never appears in logs
        Path(args.token_file).write_text(data["access_token"], encoding="utf-8")
        print(f"New token for {var} (valid about {days} days) written to {args.token_file}.")
        return 0
    print(f"New token (valid about {days} days). Replace {var} in .env and in your GitHub secrets:")
    print(data["access_token"])
    return 0


def cmd_style_preview(args) -> int:
    from .imaging import COLOR_GRADES, prepare_image

    profile = load_profile(args.profile, args.config)
    raw = args.image.read_bytes()
    out_dir = Path("drafts") / "style-preview" / args.image.stem
    out_dir.mkdir(parents=True, exist_ok=True)
    intensity = float((profile.image.get("color_grading") or {}).get("intensity", 0.65))
    for grade in COLOR_GRADES:
        prepared = prepare_image(raw, profile.image, color_grade=grade, grade_intensity=intensity)
        (out_dir / f"grade_{grade}.jpg").write_bytes(prepared.jpeg)
    print(f"Saved {len(COLOR_GRADES)} colour grades to {out_dir}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="forge", description="Daily Instagram photo poster with an AI workflow.")
    parser.add_argument("--config", default=DEFAULT_CONFIG_PATH, type=Path)
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("profiles", help="List configured profiles").set_defaults(func=cmd_profiles)
    for name, func, help_text in (
        ("preview", cmd_preview, "Run the whole workflow but save the post to drafts/ instead of publishing"),
        ("post", cmd_post, "Run the whole workflow and publish today's post"),
        ("plan", cmd_plan, "Show which photos the planner would post over the next days"),
        ("chapters", cmd_chapters, "Inspect or build the queued visual chapters for a profile"),
        ("grid-preview", cmd_grid_preview, "Render a 3x3 grid contact sheet of last 6 posted + next 3 planned photos"),
        ("check", cmd_check, "Verify the AI key, the Instagram token and quota, and the photo source"),
        ("refresh-token", cmd_refresh_token, "Extend the Instagram access token by 60 days"),
        ("usage", cmd_usage, "Show AI token usage and estimated cost for a month"),
        ("reset", cmd_reset, "Forget a profile's posting history, insights, usage and photo analyses"),
        ("cutout", cmd_cutout, "Cut the main subject out of one photo and check it for a pop-out (posts nothing)"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--profile", "-p", default="main")
        if name == "plan":
            p.add_argument("--days", type=int, default=7)
            p.add_argument("--replan", action="store_true", help="Discard any queued chapter plan and build a fresh one")
        if name == "chapters":
            p.add_argument("--replan", action="store_true", help="Discard any queued chapter plan and build a fresh one")
        if name in ("preview", "post", "plan"):
            p.add_argument("--style", help="Post style for this run: any (the AI picks), single (as shot), palette, details, film, mat, ambient_blur, panorama, notes, popout, grid, story, contact_sheet, seamless or sequence")
            p.add_argument("--mood", help="Only photos of this mood for this run")
            p.add_argument("--category", help="Only photos of this category (genre) for this run")
        if name == "refresh-token":
            p.add_argument("--token-file", help="Write the new token to this file instead of printing it")
        if name == "usage":
            p.add_argument("--month", help="YYYY-MM, default this month")
        if name == "cutout":
            which = p.add_mutually_exclusive_group(required=True)
            which.add_argument("--photo", help="A photo in the profile's source, by file name or ID")
            which.add_argument("--file", help="A local image file instead (skips the analyst's subject-box check)")
            p.add_argument("--model", choices=("birefnet-lite", "isnet"), help="Override selection.style.popout.model")
            p.add_argument("--drafts", default="drafts", help="Where to write the mask and report")
        if name == "reset":
            p.add_argument("--keep-catalog", action="store_true", help="Keep the photo analyses, so no photo is analysed again")
        p.set_defaults(func=func)
    sp = sub.add_parser("style-preview", help="Render every colour grade on one local photo")
    sp.add_argument("image", type=Path, help="Path to a sample JPEG/PNG/HEIC photo")
    sp.add_argument("--profile", "-p", default="main")
    sp.set_defaults(func=cmd_style_preview)
    return parser


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    args = build_parser().parse_args(argv)
    for option, variable in (("style", "POST_STYLE"), ("mood", "POST_MOOD"), ("category", "POST_CATEGORY")):
        if getattr(args, option, None):
            os.environ[variable] = getattr(args, option)  # read by styles.style_request
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s %(message)s")
    try:
        return args.func(args)
    except (ConfigError, pipeline.NothingToPost, pipeline.ReviewRejected) as err:
        print(f"Error: {err}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
