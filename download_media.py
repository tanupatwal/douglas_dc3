"""Download images, PDFs, text messages, and polls from Telegram channels locally.

Supports both:
  - Interactive mode (arrow-key channel/group picker, date range, content types, folder)
  - CLI mode (`--channel`, `--from-date`, `--to-date`, `--include`, `--output`, etc.)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import mimetypes
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import questionary
from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.errors import FloodWaitError
from telethon.tl.types import DocumentAttributeFilename, Message

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tiff"}
PDF_EXTENSIONS = {".pdf"}
VALID_INCLUDE_TYPES = ("image", "pdf", "text")
SESSION_NAME = "telegram_media_downloader"
DATE_FMT = "%Y-%m-%d"


def get_local_tz():
    return datetime.now().astimezone().tzinfo


def sanitize_name(value: str, fallback: str = "channel") -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", value.strip())
    cleaned = re.sub(r"\s+", "_", cleaned).strip("._")
    return cleaned or fallback


def parse_channel_identifier(raw: str) -> str | int:
    value = raw.strip()
    if re.fullmatch(r"-?\d+", value):
        return int(value)
    return value


def parse_date_input(raw: str | None, *, end_of_day: bool = False) -> datetime | None:
    """Parse YYYY-MM-DD (in local timezone) and return a timezone-aware UTC datetime."""
    if raw is None:
        return None
    value = raw.strip()
    if not value:
        return None
    try:
        parsed = datetime.strptime(value, DATE_FMT)
    except ValueError as exc:
        raise ValueError(f"Invalid date '{value}'. Use YYYY-MM-DD format (e.g. 2026-12-17).") from exc

    local_tz = get_local_tz()
    if end_of_day:
        local_dt = parsed.replace(
            hour=23, minute=59, second=59, microsecond=999999, tzinfo=local_tz
        )
    else:
        local_dt = parsed.replace(
            hour=0, minute=0, second=0, microsecond=0, tzinfo=local_tz
        )
    return local_dt.astimezone(timezone.utc)


def format_local_dt(dt: datetime | None, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    if dt is None:
        return "unknown"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(get_local_tz()).strftime(fmt)


def extract_text_value(value: Any) -> str:
    if value is None:
        return ""
    text = getattr(value, "text", None)
    return str(text if text is not None else value).strip()


def extract_poll(message: Message) -> dict[str, Any] | None:
    media_poll = getattr(message, "poll", None)
    if not media_poll:
        return None

    poll_obj = getattr(media_poll, "poll", None)
    if not poll_obj:
        return None

    question = extract_text_value(getattr(poll_obj, "question", ""))
    options: list[dict[str, Any]] = []
    correct_bytes: set[bytes] = set()

    results = getattr(media_poll, "results", None)
    answer_voters = getattr(results, "results", None) or []
    for res in answer_voters:
        if getattr(res, "correct", False):
            opt_key = getattr(res, "option", None)
            if opt_key is not None:
                correct_bytes.add(opt_key)

    for idx, ans in enumerate(getattr(poll_obj, "answers", None) or [], start=1):
        opt_key = getattr(ans, "option", None)
        options.append(
            {
                "label": chr(64 + idx) if idx <= 26 else str(idx),
                "text": extract_text_value(getattr(ans, "text", "")),
                "correct": opt_key in correct_bytes if opt_key is not None else False,
            }
        )

    return {
        "question": question,
        "options": options,
        "is_quiz": bool(getattr(poll_obj, "quiz", False)),
    }


def format_poll_as_text(poll_data: dict[str, Any]) -> str:
    header = "QUIZ POLL:" if poll_data.get("is_quiz") else "POLL:"
    lines = [f"{header} {poll_data.get('question', '').strip()}"]
    for opt in poll_data.get("options", []):
        marker = " [CORRECT]" if opt.get("correct") else ""
        lines.append(f"  {opt['label']}) {opt['text']}{marker}")
    return "\n".join(lines)


def get_document_filename(message: Message) -> str | None:
    if not message.document:
        return None
    for attr in message.document.attributes:
        if isinstance(attr, DocumentAttributeFilename) and attr.file_name:
            return attr.file_name
    return None


def classify_media(message: Message) -> tuple[str | None, str]:
    """Return (media_kind, extension) where media_kind is 'image', 'pdf', or None."""
    if message.photo:
        return "image", ".jpg"

    if not message.document:
        return None, ""

    mime = (message.document.mime_type or "").lower()
    filename = get_document_filename(message) or ""
    ext = Path(filename).suffix.lower()

    if mime == "application/pdf" or ext in PDF_EXTENSIONS:
        return "pdf", ".pdf"

    if mime.startswith("image/") or ext in IMAGE_EXTENSIONS:
        if not ext:
            guessed = mimetypes.guess_extension(mime) or ".jpg"
            ext = ".jpg" if guessed == ".jpe" else guessed
        return "image", ext

    return None, ""


def build_output_path(
    base_dir: Path,
    kind: str,
    message: Message,
    ext: str,
) -> Path:
    subfolder = "images" if kind == "image" else "pdfs"
    date_part = format_local_dt(message.date, "%Y-%m-%d") if message.date else "unknown-date"
    original_name = get_document_filename(message)
    if original_name:
        stem = sanitize_name(Path(original_name).stem, fallback="file")[:80]
        filename = f"{message.id:06d}_{date_part}_{stem}{ext}"
    else:
        filename = f"{message.id:06d}_{date_part}_photo{ext}"
    return base_dir / subfolder / filename


def load_manifest(manifest_path: Path) -> dict[str, dict[str, Any]]:
    if not manifest_path.exists():
        return {}
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (json.JSONDecodeError, OSError):
        pass
    return {}


def save_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    tmp_path.replace(path)


def export_text_archive(channel_dir: Path, title: str, manifest: dict[str, dict[str, Any]]) -> tuple[Path, Path] | None:
    """Write deterministic text/messages.json and text/messages.md from manifest entries."""
    entries: list[dict[str, Any]] = []
    for item in manifest.values():
        kind = item.get("kind")
        caption = (item.get("caption") or "").strip()
        text_body = (item.get("text") or "").strip()
        poll_data = item.get("poll")
        if kind in ("text", "poll") or caption or poll_data:
            entries.append(item)

    if not entries:
        return None

    entries.sort(key=lambda x: int(x.get("id", 0)))

    text_dir = channel_dir / "text"
    text_dir.mkdir(parents=True, exist_ok=True)

    json_path = text_dir / "messages.json"
    save_json_atomic(json_path, entries)

    md_lines: list[str] = [f"# {title}", ""]
    current_date = ""
    for item in entries:
        date_str = (item.get("local_date") or item.get("date") or "")[:10]
        if date_str and date_str != current_date:
            current_date = date_str
            md_lines.extend([f"## {current_date}", ""])

        msg_id = item.get("id")
        kind = (item.get("kind") or "text").upper()
        timestamp = item.get("local_date") or item.get("date") or ""
        header = f"### Message #{msg_id} [{kind}]"
        if timestamp:
            header += f" — {timestamp}"
        md_lines.append(header)

        if item.get("reply_to_msg_id"):
            md_lines.append(f"*Reply to message #{item['reply_to_msg_id']}*")

        if item.get("path"):
            file_name = Path(item["path"]).name
            md_lines.append(f"*File:* `{file_name}`")

        poll_data = item.get("poll")
        if poll_data:
            md_lines.append("")
            md_lines.append(format_poll_as_text(poll_data))

        body = (item.get("text") or item.get("caption") or "").strip()
        if body:
            md_lines.append("")
            md_lines.append(body)

        md_lines.extend(["", "---", ""])

    md_path = text_dir / "messages.md"
    tmp_md = md_path.with_suffix(".md.tmp")
    tmp_md.write_text("\n".join(md_lines), encoding="utf-8")
    tmp_md.replace(md_path)

    return json_path, md_path


async def fetch_joined_dialogs(client: TelegramClient) -> list[dict[str, Any]]:
    dialogs: list[dict[str, Any]] = []
    async for dialog in client.iter_dialogs():
        if not (dialog.is_channel or dialog.is_group):
            continue
        entity = dialog.entity
        kind = "Channel" if dialog.is_channel and not dialog.is_group else "Group"
        username = getattr(entity, "username", None)
        dialogs.append(
            {
                "id": dialog.id,
                "title": dialog.name or str(dialog.id),
                "kind": kind,
                "username": f"@{username}" if username else "",
                "entity": entity,
            }
        )
    dialogs.sort(key=lambda d: (d["kind"], d["title"].lower()))
    return dialogs


def print_dialogs_table(dialogs: list[dict[str, Any]]) -> None:
    print(f"{'ID':<16} {'Type':<10} {'Username':<26} Title")
    print("-" * 86)
    for d in dialogs:
        uname = d["username"] or "-"
        print(f"{d['id']:<16} {d['kind']:<10} {uname:<26} {d['title']}")


async def download_with_retry(message: Message, target: Path) -> Path | None:
    while True:
        try:
            saved = await message.download_media(file=str(target))
            return Path(saved) if saved else None
        except FloodWaitError as exc:
            wait_seconds = int(exc.seconds) + 2
            print(f"[rate-limit] FloodWaitError: waiting {wait_seconds}s...")
            await asyncio.sleep(wait_seconds)


async def run_download(
    client: TelegramClient,
    channel_ref: str | int | Any,
    output_root: Path,
    *,
    include_types: set[str],
    start_utc: datetime | None = None,
    end_utc: datetime | None = None,
    max_messages: int = 0,
    delay_seconds: float = 0.25,
    flat: bool = False,
) -> None:
    entity = (
        await client.get_entity(channel_ref)
        if isinstance(channel_ref, (str, int))
        else channel_ref
    )
    title = (
        getattr(entity, "title", None)
        or getattr(entity, "username", None)
        or str(channel_ref)
    )
    channel_dir = output_root if flat else output_root / sanitize_name(title)
    channel_dir.mkdir(parents=True, exist_ok=True)

    if "image" in include_types:
        (channel_dir / "images").mkdir(parents=True, exist_ok=True)
    if "pdf" in include_types:
        (channel_dir / "pdfs").mkdir(parents=True, exist_ok=True)
    if "text" in include_types:
        (channel_dir / "text").mkdir(parents=True, exist_ok=True)

    manifest_path = channel_dir / "manifest.json"
    manifest = load_manifest(manifest_path)

    date_range_label = "all dates"
    if start_utc or end_utc:
        start_lbl = format_local_dt(start_utc, "%Y-%m-%d") if start_utc else "beginning"
        end_lbl = format_local_dt(end_utc, "%Y-%m-%d") if end_utc else "latest"
        date_range_label = f"{start_lbl} -> {end_lbl}"

    print("\n" + "=" * 72)
    print(f"Channel : {title}")
    print(f"Saving  : {channel_dir.resolve()}")
    print(f"Types   : {', '.join(sorted(include_types))}")
    print(f"Dates   : {date_range_label} (local timezone)")
    print(f"Already recorded in manifest: {len(manifest)}")
    print("Scanning messages (oldest to newest)...")
    print("=" * 72)

    downloaded_images = 0
    downloaded_pdfs = 0
    saved_texts = 0
    saved_polls = 0
    skipped = 0
    scanned = 0

    iter_kwargs: dict[str, Any] = {"reverse": True}
    if max_messages > 0:
        iter_kwargs["limit"] = max_messages
    if start_utc is not None:
        # Subtract 1 second so messages posted at exact 00:00:00 are never skipped.
        iter_kwargs["offset_date"] = start_utc - timedelta(seconds=1)

    async for message in client.iter_messages(entity, **iter_kwargs):
        msg_utc = message.date
        if msg_utc is not None:
            if msg_utc.tzinfo is None:
                msg_utc = msg_utc.replace(tzinfo=timezone.utc)
            if start_utc is not None and msg_utc < start_utc:
                continue
            if end_utc is not None and msg_utc > end_utc:
                break

        scanned += 1
        msg_key = str(message.id)
        local_date_str = format_local_dt(message.date)
        raw_text = (message.message or "").strip()
        reply_to = getattr(getattr(message, "reply_to", None), "reply_to_msg_id", None)
        grouped_id = getattr(message, "grouped_id", None)

        media_kind, ext = classify_media(message)
        poll_data = extract_poll(message)

        # 1) Images and PDFs
        if media_kind in include_types:
            existing_entry = manifest.get(msg_key)
            if existing_entry:
                existing_path = Path(existing_entry.get("path", ""))
                if existing_path.exists() and existing_path.stat().st_size > 0:
                    # Keep caption/local_date enriched if missing from older manifest runs
                    if raw_text and not existing_entry.get("caption"):
                        existing_entry["caption"] = raw_text
                    if not existing_entry.get("local_date"):
                        existing_entry["local_date"] = local_date_str
                    skipped += 1
                    continue

            target = build_output_path(channel_dir, media_kind, message, ext)
            if target.exists() and target.stat().st_size > 0:
                manifest[msg_key] = {
                    "id": message.id,
                    "kind": media_kind,
                    "date": message.date.isoformat() if message.date else None,
                    "local_date": local_date_str,
                    "path": str(target),
                    "caption": raw_text,
                    "reply_to_msg_id": reply_to,
                    "grouped_id": grouped_id,
                }
                skipped += 1
                continue

            saved_path = await download_with_retry(message, target)
            if saved_path is None:
                print(f"[warn] Failed to download message {message.id}")
                continue

            manifest[msg_key] = {
                "id": message.id,
                "kind": media_kind,
                "date": message.date.isoformat() if message.date else None,
                "local_date": local_date_str,
                "path": str(saved_path),
                "caption": raw_text,
                "reply_to_msg_id": reply_to,
                "grouped_id": grouped_id,
            }
            if media_kind == "image":
                downloaded_images += 1
            else:
                downloaded_pdfs += 1

            total_done = downloaded_images + downloaded_pdfs + saved_texts + saved_polls
            print(f"[{total_done}] Saved {media_kind:<5} msg #{message.id} ({local_date_str}) -> {saved_path.name}")

            if total_done % 10 == 0:
                save_json_atomic(manifest_path, manifest)

            if delay_seconds > 0:
                await asyncio.sleep(delay_seconds)
            continue

        # 2) Polls / quizzes (stored with text)
        if poll_data and "text" in include_types:
            if msg_key in manifest and manifest[msg_key].get("poll"):
                skipped += 1
                continue
            manifest[msg_key] = {
                "id": message.id,
                "kind": "poll",
                "date": message.date.isoformat() if message.date else None,
                "local_date": local_date_str,
                "text": raw_text,
                "poll": poll_data,
                "reply_to_msg_id": reply_to,
                "grouped_id": grouped_id,
            }
            saved_polls += 1
            total_done = downloaded_images + downloaded_pdfs + saved_texts + saved_polls
            preview = poll_data["question"].replace("\n", " ")[:60]
            print(f"[{total_done}] Saved poll  msg #{message.id} ({local_date_str}) -> {preview}")
            if total_done % 25 == 0:
                save_json_atomic(manifest_path, manifest)
            continue

        # 3) Standalone text messages (only if message has no downloaded media)
        if raw_text and media_kind is None and "text" in include_types:
            if msg_key in manifest and manifest[msg_key].get("kind") == "text":
                skipped += 1
                continue
            manifest[msg_key] = {
                "id": message.id,
                "kind": "text",
                "date": message.date.isoformat() if message.date else None,
                "local_date": local_date_str,
                "text": raw_text,
                "reply_to_msg_id": reply_to,
                "grouped_id": grouped_id,
            }
            saved_texts += 1
            total_done = downloaded_images + downloaded_pdfs + saved_texts + saved_polls
            preview = raw_text.replace("\n", " ")[:60]
            print(f"[{total_done}] Saved text  msg #{message.id} ({local_date_str}) -> {preview}")
            if total_done % 25 == 0:
                save_json_atomic(manifest_path, manifest)

    save_json_atomic(manifest_path, manifest)

    text_exports = None
    if "text" in include_types:
        text_exports = export_text_archive(channel_dir, title, manifest)

    print("\nDone!")
    print(f"  Messages scanned   : {scanned}")
    print(f"  Images downloaded  : {downloaded_images}")
    print(f"  PDFs downloaded    : {downloaded_pdfs}")
    print(f"  Text msgs saved    : {saved_texts}")
    print(f"  Polls/quizzes saved: {saved_polls}")
    print(f"  Skipped (existing) : {skipped}")
    print(f"  Manifest           : {manifest_path.resolve()}")
    if text_exports:
        json_path, md_path = text_exports
        print(f"  Text (Markdown)    : {md_path.resolve()}")
        print(f"  Text (JSON)        : {json_path.resolve()}")


def parse_include_types(raw_include: str | None, legacy_only: str | None) -> set[str]:
    if raw_include:
        tokens = [t.strip().lower() for t in raw_include.split(",") if t.strip()]
        if "all" in tokens:
            return set(VALID_INCLUDE_TYPES)
        invalid = [t for t in tokens if t not in VALID_INCLUDE_TYPES]
        if invalid:
            raise ValueError(
                f"Invalid --include value(s): {', '.join(invalid)}. "
                f"Choose from: all, {', '.join(VALID_INCLUDE_TYPES)}"
            )
        return set(tokens)

    if legacy_only and legacy_only != "all":
        return {legacy_only}

    return set(VALID_INCLUDE_TYPES)


def validate_optional_date(text: str) -> bool | str:
    value = text.strip()
    if not value:
        return True
    try:
        datetime.strptime(value, DATE_FMT)
        return True
    except ValueError:
        return "Enter date as YYYY-MM-DD (e.g. 2026-12-17), or leave blank."


async def interactive_wizard(
    client: TelegramClient,
    default_output: str,
    default_delay: float,
    default_limit: int,
) -> None:
    print("Loading your joined Telegram channels and groups...")
    dialogs = await fetch_joined_dialogs(client)
    if not dialogs:
        print("No joined channels or groups found on this account.")
        return

    choices = []
    for d in dialogs:
        uname = f" {d['username']}" if d["username"] else ""
        label = f"[{d['kind']:<7}] {d['title']}{uname}  (ID: {d['id']})"
        choices.append(questionary.Choice(title=label, value=d))

    selected_dialogs = await questionary.checkbox(
        "Select channel(s)/group(s) (Arrow keys to move, Space to toggle, Enter to confirm):",
        choices=choices,
        validate=lambda items: True if items else "Press Space to select at least one channel/group.",
    ).ask_async()
    if not selected_dialogs:
        print("Cancelled.")
        return

    include_selection = await questionary.checkbox(
        "What content do you want to save?",
        choices=[
            questionary.Choice("Images (photos & image files)", value="image", checked=True),
            questionary.Choice("PDFs", value="pdf", checked=True),
            questionary.Choice("Text messages & quiz polls", value="text", checked=True),
        ],
        validate=lambda items: True if items else "Select at least one content type.",
    ).ask_async()
    if not include_selection:
        print("Cancelled.")
        return

    from_date_str = await questionary.text(
        "Start date (YYYY-MM-DD, inclusive) — leave blank for earliest:",
        validate=validate_optional_date,
    ).ask_async()
    if from_date_str is None:
        print("Cancelled.")
        return

    today_str = datetime.now().astimezone().strftime(DATE_FMT)
    to_date_str = await questionary.text(
        f"End date (YYYY-MM-DD, inclusive) — leave blank for latest (today is {today_str}):",
        default=today_str,
        validate=validate_optional_date,
    ).ask_async()
    if to_date_str is None:
        print("Cancelled.")
        return

    start_utc = parse_date_input(from_date_str, end_of_day=False)
    end_utc = parse_date_input(to_date_str, end_of_day=True)
    if start_utc and end_utc and start_utc > end_utc:
        raise SystemExit("Start date cannot be after end date.")

    folder_input = await questionary.text(
        "Output folder path (saves each channel in a subfolder unless you pick flat mode):",
        default=default_output,
    ).ask_async()
    if folder_input is None:
        print("Cancelled.")
        return

    output_root = Path(folder_input.strip() or default_output)
    flat = False
    if len(selected_dialogs) == 1:
        use_subfolder = await questionary.confirm(
            f"Create a subfolder for '{selected_dialogs[0]['title']}' inside '{output_root}'?",
            default=True,
        ).ask_async()
        if use_subfolder is None:
            print("Cancelled.")
            return
        flat = not use_subfolder

    include_types = set(include_selection)
    for d in selected_dialogs:
        await run_download(
            client=client,
            channel_ref=d["entity"],
            output_root=output_root,
            include_types=include_types,
            start_utc=start_utc,
            end_utc=end_utc,
            max_messages=default_limit,
            delay_seconds=default_delay,
            flat=flat,
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Download images, PDFs, text messages, and polls from Telegram channels."
    )
    parser.add_argument(
        "-i",
        "--interactive",
        action="store_true",
        help="Open interactive arrow-key channel selector, date range, and folder wizard.",
    )
    parser.add_argument(
        "--list-dialogs",
        action="store_true",
        help="List all channels and groups your account has joined, then exit.",
    )
    parser.add_argument(
        "--channel",
        action="append",
        help="Channel username (@name), t.me link, or numeric ID. Repeat to download multiple.",
    )
    parser.add_argument(
        "--use-env",
        action="store_true",
        help="Run non-interactively using TELEGRAM_CHANNEL from .env.",
    )
    parser.add_argument(
        "--from-date",
        help="Start date inclusive in local timezone (YYYY-MM-DD, e.g. 2026-12-17).",
    )
    parser.add_argument(
        "--to-date",
        help="End date inclusive in local timezone (YYYY-MM-DD, e.g. 2026-12-27).",
    )
    parser.add_argument(
        "--output",
        help="Base output directory (overrides OUTPUT_DIR, default: output).",
    )
    parser.add_argument(
        "--flat",
        action="store_true",
        help="Save directly into --output without creating a <channel_name> subfolder.",
    )
    parser.add_argument(
        "--include",
        help="Comma-separated content types: image,pdf,text or all (default: all).",
    )
    parser.add_argument(
        "--only",
        choices=["all", "image", "pdf", "text"],
        default="all",
        help="Shortcut to download only one content type (use --include for combinations).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        help="Max number of messages to scan (0 = all; overrides MAX_MESSAGES).",
    )
    parser.add_argument(
        "--delay",
        type=float,
        help="Seconds to pause between media downloads (overrides DELAY_SECONDS).",
    )
    return parser


async def async_main() -> None:
    load_dotenv()
    args = build_parser().parse_args()

    api_id_raw = os.getenv("TELEGRAM_API_ID", "").strip()
    api_hash = os.getenv("TELEGRAM_API_HASH", "").strip()
    if not api_id_raw or not api_hash or api_hash == "your_api_hash_here":
        raise SystemExit(
            "Missing TELEGRAM_API_ID or TELEGRAM_API_HASH. "
            "Copy .env.example to .env and fill in your credentials from https://my.telegram.org"
        )

    try:
        api_id = int(api_id_raw)
    except ValueError as exc:
        raise SystemExit("TELEGRAM_API_ID must be an integer.") from exc

    default_output = os.getenv("OUTPUT_DIR", "output")
    max_messages = (
        args.limit if args.limit is not None else int(os.getenv("MAX_MESSAGES", "0"))
    )
    delay_seconds = (
        args.delay
        if args.delay is not None
        else float(os.getenv("DELAY_SECONDS", "0.25"))
    )

    try:
        start_utc = parse_date_input(args.from_date, end_of_day=False)
        end_utc = parse_date_input(args.to_date, end_of_day=True)
        if start_utc and end_utc and start_utc > end_utc:
            raise ValueError("--from-date cannot be after --to-date.")
        include_types = parse_include_types(args.include, args.only)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc

    async with TelegramClient(SESSION_NAME, api_id, api_hash) as client:
        if args.list_dialogs:
            dialogs = await fetch_joined_dialogs(client)
            print_dialogs_table(dialogs)
            return

        use_interactive = args.interactive or (
            not args.channel and not args.use_env and sys.stdin.isatty()
        )
        if use_interactive:
            await interactive_wizard(
                client=client,
                default_output=args.output or default_output,
                default_delay=delay_seconds,
                default_limit=max_messages,
            )
            return

        channels_raw: list[str] = []
        if args.channel:
            channels_raw = [c.strip() for c in args.channel if c.strip()]
        else:
            env_channel = os.getenv("TELEGRAM_CHANNEL", "").strip()
            if env_channel and env_channel != "@your_channel_here":
                channels_raw = [env_channel]

        if not channels_raw:
            raise SystemExit(
                "Missing channel. Run `python download_media.py` for interactive selection, "
                "pass --channel @name, or set TELEGRAM_CHANNEL in .env with --use-env."
            )

        output_root = Path(args.output or default_output)
        if args.flat and len(channels_raw) > 1:
            raise SystemExit("--flat can only be used with a single channel.")

        for raw in channels_raw:
            await run_download(
                client=client,
                channel_ref=parse_channel_identifier(raw),
                output_root=output_root,
                include_types=include_types,
                start_utc=start_utc,
                end_utc=end_utc,
                max_messages=max_messages,
                delay_seconds=delay_seconds,
                flat=args.flat,
            )


def main() -> None:
    try:
        asyncio.run(async_main())
    except KeyboardInterrupt:
        print("\nInterrupted by user. Progress saved in manifest.json; re-run to resume.")


if __name__ == "__main__":
    main()
