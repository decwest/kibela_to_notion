#!/usr/bin/env python3

from __future__ import annotations

import argparse
import html
import json
import mimetypes
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import requests
import yaml


NOTION_API_BASE = "https://api.notion.com/v1"
NOTION_VERSION = "2026-03-11"
DEFAULT_STATE_FILE = ".kibela_to_notion_state.json"
PLACEHOLDER_RE = re.compile(r"@@KIBELA_ATTACHMENT_(\d+)@@")
BUTTON_TAG_RE = re.compile(r"<button\b[^>]*\bdata-src=['\"](?P<src>[^'\"]+)['\"][^>]*>", re.IGNORECASE)
BUTTON_CLOSE_RE = re.compile(r"</button>", re.IGNORECASE)
IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
SPAN_TAG_RE = re.compile(r"</?span\b[^>]*>", re.IGNORECASE)
MARKDOWN_IMAGE_ATTACHMENT_RE = re.compile(
    r"!\[(?P<label>[^\]]*)\]\((?P<target>\.\./attachments/[^)\s]+(?:/file_preview)?)\)"
)
MARKDOWN_LINK_ATTACHMENT_RE = re.compile(
    r"(?<!!)\[(?P<label>[^\]]+)\]\((?P<target>\.\./attachments/[^)\s]+(?:/file_preview)?)\)"
)
HTML_ATTR_RE = re.compile(r"([A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*(['\"])(.*?)\2")
INTERNAL_NOTE_URL_RE = re.compile(r"https?://[^\s)\]]+/notes/(?P<id>\d+)(?:#[^\s)\]]*)?")
DETAILS_SUMMARY_RE = re.compile(r"<details>\s*<summary>(?P<title>.*?)</summary>", re.IGNORECASE)
DETAILS_OPEN_RE = re.compile(r"<details>", re.IGNORECASE)
SUMMARY_RE = re.compile(r"<summary>(?P<title>.*?)</summary>", re.IGNORECASE)
DETAILS_CLOSE_RE = re.compile(r"</details>", re.IGNORECASE)
BR_TAG_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
CODE_FENCE_RE = re.compile(r"^(```+|~~~+)")
HEADING_RE = re.compile(r"^\s*#\s+(.+?)\s*$")
WHOLE_LINE_ATTACHMENT_LINK_RE = re.compile(
    r"^(?P<indent>\s*)(?P<marker>(?:[-*+]\s+|\d+\.\s+)?)"
    r"(?P<strike_open>~~)?\[(?P<label>[^\]]+)\]"
    r"\((?P<target>\.\./attachments/[^)\s]+(?:/file_preview)?)\)"
    r"(?P<strike_close>~~)?\s*$"
)

IMAGE_EXTENSIONS = {
    ".bmp",
    ".gif",
    ".heic",
    ".jpeg",
    ".jpg",
    ".png",
    ".svg",
    ".tif",
    ".tiff",
    ".webp",
}
VIDEO_EXTENSIONS = {
    ".amv",
    ".asf",
    ".avi",
    ".f4v",
    ".flv",
    ".gifv",
    ".m4v",
    ".mkv",
    ".mov",
    ".mp4",
    ".mpeg",
    ".mpg",
    ".mpv",
    ".qt",
    ".wmv",
}

TITLE_PROPERTY_NAME = "Title"
TAGS_PROPERTY_NAME = "Tags"
GROUPS_PROPERTY_NAME = "Groups"
AUTHOR_PROPERTY_NAME = "Author"
CONTRIBUTORS_PROPERTY_NAME = "Contributors"
CREATED_AT_PROPERTY_NAME = "Created At"
UPDATED_AT_PROPERTY_NAME = "Updated At"
IMPORTED_AT_PROPERTY_NAME = "Imported At"
STATE_TARGET_KIND = "data_source"
LEGACY_REMOVED_PROPERTY_NAMES = {"Archived At", "Kibela ID", "Kibela Path"}


class NotionApiError(RuntimeError):
    def __init__(self, status_code: int, code: str | None, message: str, response_text: str) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        self.response_text = response_text
        super().__init__(f"Notion API error {status_code} ({code or 'unknown'}): {message}")


@dataclass
class KibelaComment:
    author: str
    published_at: str
    updated_at: str
    content: str


@dataclass
class KibelaNote:
    kibela_id: str
    path: str
    title: str
    author: str
    contributors: list[str]
    folders: list[str]
    groups: list[str]
    published_at: str
    updated_at: str
    archived_at: str | None
    comments: list[KibelaComment]
    body: str


@dataclass
class AttachmentRef:
    placeholder_id: int
    raw_source: str
    normalized_path: str
    display_name: str


def canonical_notion_id(value: str) -> str:
    compact = re.sub(r"[^0-9A-Fa-f]", "", value)
    if len(compact) == 32:
        compact = compact.lower()
        return (
            f"{compact[0:8]}-{compact[8:12]}-{compact[12:16]}-"
            f"{compact[16:20]}-{compact[20:32]}"
        )
    return value.strip()


def notion_page_url(page_id: str) -> str:
    return f"https://www.notion.so/{canonical_notion_id(page_id).replace('-', '')}"


def split_frontmatter(raw_text: str) -> tuple[str, str]:
    if not raw_text.startswith("---\n"):
        return "", raw_text
    end = raw_text.find("\n---\n", 4)
    if end < 0:
        return "", raw_text
    return raw_text[4:end], raw_text[end + 5 :]


def fallback_title_from_entry(entry_name: str) -> str:
    name = Path(entry_name).stem
    name = re.sub(r"^\d+-", "", name)
    return html.unescape(name.replace("_", " ").replace("\\", "")).strip() or "Untitled"


def extract_title_and_trim_body(body: str, fallback_title: str) -> tuple[str, str]:
    lines = body.splitlines()
    for index, line in enumerate(lines):
        match = HEADING_RE.match(line)
        if not match:
            continue
        title = html.unescape(match.group(1)).replace("\\", "").strip() or fallback_title
        remaining = lines[:index] + lines[index + 1 :]
        while remaining and not remaining[0].strip():
            remaining.pop(0)
        return title, "\n".join(remaining).strip("\n")
    return fallback_title, body.strip("\n")


def load_notes(zip_path: Path) -> tuple[str, list[KibelaNote]]:
    with ZipFile(zip_path) as archive:
        entries = archive.namelist()
        note_entries = [name for name in entries if "/notes/" in name and name.endswith(".md")]
        if not note_entries:
            raise RuntimeError(f"No note markdown files found in {zip_path}")
        root_prefix = note_entries[0].split("/", 1)[0]
        notes: list[KibelaNote] = []
        for entry_name in sorted(note_entries):
            raw_text = archive.read(entry_name).decode("utf-8")
            frontmatter_text, body = split_frontmatter(raw_text)
            metadata = yaml.safe_load(frontmatter_text) or {}
            title, trimmed_body = extract_title_and_trim_body(body, fallback_title_from_entry(entry_name))
            comments = [
                KibelaComment(
                    author=str(comment.get("author", "")),
                    published_at=str(comment.get("published_at", "")),
                    updated_at=str(comment.get("updated_at", "")),
                    content=str(comment.get("content", "")),
                )
                for comment in (metadata.get("comments") or [])
                if isinstance(comment, dict)
            ]
            notes.append(
                KibelaNote(
                    kibela_id=str(metadata.get("id", "")),
                    path=str(metadata.get("path", "")).strip(),
                    title=title,
                    author=str(metadata.get("author", "")),
                    contributors=[str(item) for item in (metadata.get("contributors") or [])],
                    folders=[str(item) for item in (metadata.get("folders") or [])],
                    groups=[str(item) for item in (metadata.get("groups") or [])],
                    published_at=str(metadata.get("published_at", "")),
                    updated_at=str(metadata.get("updated_at", "")),
                    archived_at=str(metadata.get("archived_at") or "").strip() or None,
                    comments=comments,
                    body=trimmed_body,
                )
            )
    notes.sort(key=lambda note: (note.published_at or "", note.path or "", note.title))
    return root_prefix, notes


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"meta": {}, "folders": {}, "notes": {}}
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp_path.replace(path)


def validate_state(
    state: dict[str, Any],
    zip_path: Path,
    parent_page_id: str | None,
    state_path: Path,
    data_source_id: str | None = None,
) -> None:
    zip_stat = zip_path.stat()
    current_meta = {
        "zip_path": str(zip_path.resolve()),
        "zip_size": zip_stat.st_size,
        "zip_mtime": int(zip_stat.st_mtime),
        "target_kind": STATE_TARGET_KIND,
    }
    if parent_page_id:
        current_meta["parent_page_id"] = canonical_notion_id(parent_page_id)
    if data_source_id:
        current_meta["data_source_id"] = canonical_notion_id(data_source_id)
    meta = state.setdefault("meta", {})
    old_folder_state = bool(state.get("folders")) or any(
        isinstance(entry, dict) and "target_folder" in entry for entry in state.get("notes", {}).values()
    )
    if old_folder_state and meta.get("target_kind") != STATE_TARGET_KIND:
        raise RuntimeError(
            f"State file {state_path} appears to come from the older folder-page import mode. "
            "Remove the state file or choose a different one before using the data-source importer."
        )
    for key, value in current_meta.items():
        existing = meta.get(key)
        if existing is not None and existing != value:
            raise RuntimeError(
                f"State file {state_path} does not match the current ZIP or target page/data source. "
                "Remove the state file or choose a different one."
            )
    meta.update(current_meta)
    state.setdefault("folders", {})
    state.setdefault("notes", {})


def build_full_markdown(note: KibelaNote) -> str:
    sections: list[str] = []
    if note.body.strip():
        sections.append(note.body.strip())

    if note.comments:
        comment_lines = ["## Imported Comments", ""]
        for index, comment in enumerate(note.comments, start=1):
            comment_lines.extend(
                [
                    f"### Comment {index}",
                    "",
                    f"- Author: {comment.author or '(missing)'}",
                    f"- Published at: {comment.published_at or '(missing)'}",
                    f"- Updated at: {comment.updated_at or '(missing)'}",
                    "",
                    comment.content.strip() or "(empty comment)",
                    "",
                ]
            )
        sections.append("\n".join(comment_lines).rstrip())

    return "\n\n---\n\n".join(section for section in sections if section.strip())


def trim_blank_lines(text: str) -> str:
    lines = text.splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines)


def normalize_attachment_ref(raw_ref: str) -> str:
    cleaned = raw_ref.strip()
    cleaned = cleaned.split("?", 1)[0].split("#", 1)[0]
    cleaned = cleaned.replace("\\)", ")")
    cleaned = cleaned.removeprefix("../")
    cleaned = cleaned.split("/file_preview", 1)[0]
    return cleaned


def parse_html_attributes(tag: str) -> dict[str, str]:
    attributes: dict[str, str] = {}
    for name, _, value in HTML_ATTR_RE.findall(tag):
        attributes[name.lower()] = html.unescape(value)
    return attributes


def make_placeholder(
    raw_source: str,
    display_name: str | None,
    placeholders: list[AttachmentRef],
) -> str:
    normalized_path = normalize_attachment_ref(raw_source)
    if not display_name:
        display_name = Path(normalized_path).name
    attachment = AttachmentRef(
        placeholder_id=len(placeholders) + 1,
        raw_source=raw_source,
        normalized_path=normalized_path,
        display_name=display_name,
    )
    placeholders.append(attachment)
    return f"@@KIBELA_ATTACHMENT_{attachment.placeholder_id}@@"


def rewrite_internal_note_urls(line: str, note_url_map: dict[str, str]) -> str:
    def replace_url(match: re.Match[str]) -> str:
        path = f"/notes/{match.group('id')}"
        return note_url_map.get(path, match.group(0))

    line = INTERNAL_NOTE_URL_RE.sub(replace_url, line)
    return line


def preprocess_markdown(
    markdown: str,
    note_url_map: dict[str, str],
) -> tuple[str, list[AttachmentRef]]:
    placeholders: list[AttachmentRef] = []
    processed_lines: list[str] = []
    in_fence = False
    active_fence = ""

    for raw_line in markdown.splitlines():
        stripped = raw_line.lstrip()
        fence_match = CODE_FENCE_RE.match(stripped)
        if fence_match:
            fence_token = fence_match.group(1)
            if not in_fence:
                in_fence = True
                active_fence = fence_token
            elif stripped.startswith(active_fence):
                in_fence = False
                active_fence = ""
            processed_lines.append(raw_line)
            continue

        if in_fence:
            processed_lines.append(raw_line)
            continue

        line = raw_line
        line = DETAILS_SUMMARY_RE.sub(lambda match: f"### {html.unescape(match.group('title')).strip()}", line)
        line = DETAILS_OPEN_RE.sub("", line)
        line = SUMMARY_RE.sub(lambda match: f"### {html.unescape(match.group('title')).strip()}", line)
        line = DETAILS_CLOSE_RE.sub("", line)
        line = BR_TAG_RE.sub("  \n", line)

        if "<img" in line:
            def replace_img(match: re.Match[str]) -> str:
                attrs = parse_html_attributes(match.group(0))
                src = attrs.get("src")
                if not src:
                    return ""
                display_name = attrs.get("alt") or attrs.get("title") or attrs.get("data-name")
                return f"\n\n{make_placeholder(src, display_name, placeholders)}\n\n"

            line = IMG_TAG_RE.sub(replace_img, line)
            line = BUTTON_TAG_RE.sub("", line)
        else:
            def replace_button(match: re.Match[str]) -> str:
                display_name = None
                attrs = parse_html_attributes(match.group(0))
                if attrs.get("data-name"):
                    display_name = attrs["data-name"]
                return f"\n\n{make_placeholder(match.group('src'), display_name, placeholders)}\n\n"

            line = BUTTON_TAG_RE.sub(replace_button, line)

        line = line.replace("</img>", "")
        line = BUTTON_CLOSE_RE.sub("", line)
        line = SPAN_TAG_RE.sub("", line)
        line = rewrite_internal_note_urls(line, note_url_map)

        whole_line_attachment = WHOLE_LINE_ATTACHMENT_LINK_RE.match(line)
        if whole_line_attachment:
            label_text = html.unescape(whole_line_attachment.group("label")).strip() or Path(
                normalize_attachment_ref(whole_line_attachment.group("target"))
            ).name
            placeholder = make_placeholder(whole_line_attachment.group("target"), label_text, placeholders)
            prefix = (
                f"{whole_line_attachment.group('indent')}"
                f"{whole_line_attachment.group('marker')}"
                f"{whole_line_attachment.group('strike_open') or ''}"
                f"{label_text}"
                f"{whole_line_attachment.group('strike_close') or ''}"
            )
            processed_lines.append(f"{prefix}\n\n{placeholder}")
            continue

        def replace_markdown_image(match: re.Match[str]) -> str:
            label = html.unescape(match.group("label")).strip() or None
            return f"\n\n{make_placeholder(match.group('target'), label, placeholders)}\n\n"

        line = MARKDOWN_IMAGE_ATTACHMENT_RE.sub(replace_markdown_image, line)

        def replace_markdown_link(match: re.Match[str]) -> str:
            label = html.unescape(match.group("label")).strip() or None
            label_text = label or Path(normalize_attachment_ref(match.group("target"))).name
            placeholder = make_placeholder(match.group("target"), label_text, placeholders)
            return f"{label_text}\n\n{placeholder}"

        line = MARKDOWN_LINK_ATTACHMENT_RE.sub(replace_markdown_link, line)
        processed_lines.append(line)

    transformed = "\n".join(processed_lines)
    return transformed, placeholders


def iter_content_parts(markdown: str, attachments: list[AttachmentRef]) -> list[tuple[str, str | AttachmentRef]]:
    parts: list[tuple[str, str | AttachmentRef]] = []
    position = 0
    for match in PLACEHOLDER_RE.finditer(markdown):
        text_segment = markdown[position : match.start()]
        if text_segment:
            parts.append(("markdown", text_segment))
        attachment = attachments[int(match.group(1)) - 1]
        parts.append(("attachment", attachment))
        position = match.end()
    remainder = markdown[position:]
    if remainder:
        parts.append(("markdown", remainder))
    return parts


def rich_text_plain(text: str) -> list[dict[str, Any]]:
    if not text:
        return []
    chunks = [text[index : index + 2000] for index in range(0, len(text), 2000)]
    if len(chunks) > 100:
        raise ValueError("Notion rich_text limit exceeded")
    return [{"type": "text", "text": {"content": chunk}} for chunk in chunks]


def detect_content_type(filename: str, data: bytes) -> str:
    guessed, _ = mimetypes.guess_type(filename)
    if guessed:
        return guessed
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"%PDF"):
        return "application/pdf"
    if data.startswith(b"PK\x03\x04"):
        return "application/zip"
    return "application/octet-stream"


def infer_upload_filename(filename: str, content_type: str) -> str:
    path = Path(filename)
    if path.suffix:
        return path.name
    extension = mimetypes.guess_extension(content_type) or ""
    return f"{path.name}{extension}"


def media_block_type(filename: str, content_type: str) -> str:
    suffix = Path(filename).suffix.lower()
    if suffix in IMAGE_EXTENSIONS or content_type.startswith("image/"):
        return "image"
    if suffix in VIDEO_EXTENSIONS or content_type.startswith("video/"):
        return "video"
    if suffix == ".pdf" or content_type == "application/pdf":
        return "pdf"
    return "file"


def sanitize_option_name(value: str) -> str:
    sanitized = " ".join(value.split()).replace(",", " /")
    return sanitized.strip()


def sanitize_option_values(values: list[str]) -> list[str]:
    sanitized_values: list[str] = []
    seen: set[str] = set()
    for candidate in values:
        cleaned = sanitize_option_name(candidate)
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        sanitized_values.append(cleaned)
    return sanitized_values


def note_tags(note: KibelaNote) -> list[str]:
    group_values = set(note_groups(note))
    tag_values: list[str] = []
    seen: set[str] = set()

    for folder in note.folders:
        for part in folder.split(" / "):
            cleaned = sanitize_option_name(part)
            if not cleaned or cleaned in group_values or cleaned in seen:
                continue
            seen.add(cleaned)
            tag_values.append(cleaned)

    return tag_values


def note_groups(note: KibelaNote) -> list[str]:
    return sanitize_option_values(note.groups)


def parse_kibela_datetime(value: str | None) -> str | None:
    if not value:
        return None
    cleaned = value.strip().strip("'")
    if not cleaned:
        return None
    try:
        return datetime.strptime(cleaned, "%Y-%m-%d %H:%M:%S %z").isoformat()
    except ValueError:
        return None


def build_data_source_schema() -> dict[str, Any]:
    return {
        TITLE_PROPERTY_NAME: {"type": "title", "title": {}},
        TAGS_PROPERTY_NAME: {"type": "multi_select", "multi_select": {}},
        GROUPS_PROPERTY_NAME: {"type": "multi_select", "multi_select": {}},
        AUTHOR_PROPERTY_NAME: {"type": "select", "select": {}},
        CONTRIBUTORS_PROPERTY_NAME: {"type": "multi_select", "multi_select": {}},
        CREATED_AT_PROPERTY_NAME: {"type": "date", "date": {}},
        UPDATED_AT_PROPERTY_NAME: {"type": "date", "date": {}},
        IMPORTED_AT_PROPERTY_NAME: {"type": "created_time", "created_time": {}},
    }


def build_data_source_schema_patch(existing_properties: dict[str, Any]) -> dict[str, Any]:
    title_property_ref: str | None = None
    title_property_name: str | None = None
    for key, property_schema in existing_properties.items():
        if property_schema.get("type") != "title":
            continue
        title_property_ref = property_schema.get("id") or key
        title_property_name = property_schema.get("name") or key
        break

    if title_property_ref is None:
        raise RuntimeError("The target data source does not expose a title property")

    if (
        title_property_name != TITLE_PROPERTY_NAME
        and TITLE_PROPERTY_NAME in existing_properties
        and existing_properties[TITLE_PROPERTY_NAME].get("type") != "title"
    ):
        raise RuntimeError(
            f"The target data source already has a non-title property named '{TITLE_PROPERTY_NAME}'. "
            "Use an empty or dedicated data source for this import."
        )

    patch = build_data_source_schema()
    title_patch = patch.pop(TITLE_PROPERTY_NAME)
    title_patch["name"] = TITLE_PROPERTY_NAME
    patch[title_property_ref] = title_patch
    for key, property_schema in existing_properties.items():
        property_name = property_schema.get("name") or key
        if property_name in LEGACY_REMOVED_PROPERTY_NAMES:
            patch[property_schema.get("id") or key] = None
    return patch


def data_source_title_property_ref(properties: dict[str, Any]) -> str:
    for key, property_schema in properties.items():
        if property_schema.get("type") == "title":
            return property_schema.get("id") or key
    raise RuntimeError("The target data source does not expose a title property")


def build_data_source_page_properties(
    note: KibelaNote,
    title_property_ref: str = TITLE_PROPERTY_NAME,
) -> dict[str, Any]:
    properties: dict[str, Any] = {
        title_property_ref: {"title": rich_text_plain(note.title)},
    }

    tags = note_tags(note)
    if tags:
        properties[TAGS_PROPERTY_NAME] = {
            "multi_select": [{"name": tag} for tag in tags],
        }

    groups = note_groups(note)
    if groups:
        properties[GROUPS_PROPERTY_NAME] = {
            "multi_select": [{"name": group} for group in groups],
        }

    author = sanitize_option_name(note.author)
    if author:
        properties[AUTHOR_PROPERTY_NAME] = {
            "select": {"name": author},
        }

    contributors = [sanitize_option_name(item) for item in note.contributors]
    contributors = [item for item in contributors if item]
    if contributors:
        properties[CONTRIBUTORS_PROPERTY_NAME] = {
            "multi_select": [{"name": item} for item in contributors],
        }

    created_at = parse_kibela_datetime(note.published_at)
    if created_at:
        properties[CREATED_AT_PROPERTY_NAME] = {
            "date": {"start": created_at},
        }

    updated_at = parse_kibela_datetime(note.updated_at)
    if updated_at:
        properties[UPDATED_AT_PROPERTY_NAME] = {
            "date": {"start": updated_at},
        }

    return properties


class NotionClient:
    def __init__(self, token: str) -> None:
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bearer {token}",
                "Notion-Version": NOTION_VERSION,
            }
        )

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
    ) -> Any:
        url = path if path.startswith("http") else f"{NOTION_API_BASE}{path}"
        for attempt in range(6):
            headers = {}
            if json_body is not None:
                headers["Content-Type"] = "application/json"
            response = self.session.request(
                method,
                url,
                headers=headers,
                json=json_body,
                files=files,
                timeout=60,
            )
            if response.status_code < 400:
                if not response.content:
                    return None
                return response.json()
            if response.status_code in {429, 500, 502, 503, 504} and attempt < 5:
                retry_after = response.headers.get("Retry-After")
                if retry_after:
                    sleep_seconds = float(retry_after)
                else:
                    sleep_seconds = min(2**attempt, 30)
                time.sleep(sleep_seconds)
                continue
            payload = {}
            try:
                payload = response.json()
            except ValueError:
                payload = {}
            raise NotionApiError(
                status_code=response.status_code,
                code=payload.get("code"),
                message=payload.get("message", response.text.strip() or "request failed"),
                response_text=response.text,
            )
        raise RuntimeError("Request retry loop terminated unexpectedly")

    def create_database(
        self,
        parent_page_id: str,
        title: str,
        description: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "parent": {"type": "page_id", "page_id": parent_page_id},
            "title": rich_text_plain(title),
            "initial_data_source": {
                "title": rich_text_plain(title),
                "properties": build_data_source_schema(),
            },
        }
        if description:
            payload["description"] = rich_text_plain(description)
        return self.request("POST", "/databases", json_body=payload)

    def retrieve_database(self, database_id: str) -> dict[str, Any]:
        return self.request("GET", f"/databases/{database_id}")

    def retrieve_data_source(self, data_source_id: str) -> dict[str, Any]:
        return self.request("GET", f"/data_sources/{data_source_id}")

    def update_data_source(self, data_source_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request("PATCH", f"/data_sources/{data_source_id}", json_body=payload)

    def create_data_source_page(self, data_source_id: str, properties: dict[str, Any]) -> dict[str, Any]:
        return self.request(
            "POST",
            "/pages",
            json_body={
                "parent": {"type": "data_source_id", "data_source_id": data_source_id},
                "properties": properties,
            },
        )

    def update_page(self, page_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request("PATCH", f"/pages/{page_id}", json_body=payload)

    def erase_page_content(self, page_id: str) -> dict[str, Any]:
        return self.update_page(page_id, {"erase_content": True})

    def append_markdown(self, page_id: str, markdown: str) -> dict[str, Any] | None:
        cleaned = trim_blank_lines(markdown)
        if not cleaned:
            return None
        return self.request(
            "PATCH",
            f"/pages/{page_id}/markdown",
            json_body={
                "type": "insert_content",
                "insert_content": {
                    "content": cleaned,
                },
            },
        )

    def append_block_children(self, block_id: str, children: list[dict[str, Any]]) -> dict[str, Any]:
        return self.request(
            "PATCH",
            f"/blocks/{block_id}/children",
            json_body={"children": children},
        )

    def create_file_upload(self, filename: str, content_type: str) -> dict[str, Any]:
        return self.request(
            "POST",
            "/file_uploads",
            json_body={
                "mode": "single_part",
                "filename": filename,
                "content_type": content_type,
            },
        )

    def send_file_upload(self, file_upload_id: str, filename: str, content: bytes, content_type: str) -> dict[str, Any]:
        return self.request(
            "POST",
            f"/file_uploads/{file_upload_id}/send",
            files={"file": (filename, content, content_type)},
        )


class AttachmentUploader:
    def __init__(self, archive: ZipFile, root_prefix: str, notion: NotionClient) -> None:
        self.archive = archive
        self.root_prefix = root_prefix
        self.notion = notion
        self.upload_cache: dict[str, tuple[str, str, str]] = {}

    def upload(self, attachment: AttachmentRef) -> tuple[str, str, str]:
        cached = self.upload_cache.get(attachment.normalized_path)
        if cached:
            return cached

        zip_entry_name = f"{self.root_prefix}/{attachment.normalized_path}"
        try:
            content = self.archive.read(zip_entry_name)
        except KeyError as exc:
            raise RuntimeError(f"Attachment not found in ZIP: {attachment.normalized_path}") from exc

        original_name = Path(zip_entry_name).name
        content_type = detect_content_type(original_name, content)
        upload_name = infer_upload_filename(original_name, content_type)
        upload = self.notion.create_file_upload(upload_name, content_type)
        self.notion.send_file_upload(upload["id"], upload_name, content, content_type)
        result = (upload["id"], upload_name, content_type)
        self.upload_cache[attachment.normalized_path] = result
        return result

    def build_block(self, attachment: AttachmentRef) -> dict[str, Any]:
        file_upload_id, upload_name, content_type = self.upload(attachment)
        block_type = media_block_type(upload_name, content_type)
        payload: dict[str, Any] = {
            "type": block_type,
            block_type: {
                "type": "file_upload",
                "file_upload": {"id": file_upload_id},
            },
        }
        caption = attachment.display_name.strip()
        if caption:
            payload[block_type]["caption"] = rich_text_plain(caption)
        return payload
def ensure_note_page(
    notion: NotionClient,
    state: dict[str, Any],
    state_path: Path,
    note: KibelaNote,
    data_source_id: str,
    title_property_ref: str,
) -> dict[str, Any]:
    properties = build_data_source_page_properties(note, title_property_ref)
    existing = state["notes"].get(note.path)
    if existing and existing.get("page_id"):
        notion.update_page(existing["page_id"], {"properties": properties})
        existing["title"] = note.title
        existing["tags"] = note_tags(note)
        save_state(state_path, state)
        return existing
    page = notion.create_data_source_page(data_source_id, properties)
    entry = {
        "page_id": page["id"],
        "url": page.get("url") or notion_page_url(page["id"]),
        "title": note.title,
        "tags": note_tags(note),
        "content_complete": False,
    }
    state["notes"][note.path] = entry
    save_state(state_path, state)
    return entry


def ensure_target_data_source(
    notion: NotionClient,
    state: dict[str, Any],
    state_path: Path,
    parent_page_id: str | None,
    data_source_id: str | None,
    database_title: str,
    database_description: str | None,
) -> tuple[str, str]:
    meta = state["meta"]
    if data_source_id:
        meta["data_source_id"] = canonical_notion_id(data_source_id)
    elif meta.get("data_source_id"):
        meta["data_source_id"] = canonical_notion_id(meta["data_source_id"])
    else:
        if not parent_page_id:
            raise RuntimeError("--parent-page-id is required when --data-source-id is not provided")
        if not meta.get("database_id"):
            database = notion.create_database(parent_page_id, database_title, database_description)
            meta["database_id"] = canonical_notion_id(database["id"])
            meta["database_title"] = database_title
            meta["parent_page_id"] = canonical_notion_id(parent_page_id)
            save_state(state_path, state)
        database = notion.retrieve_database(meta["database_id"])
        data_sources = database.get("data_sources") or []
        if not data_sources:
            raise RuntimeError(f"No data source found under database {meta['database_id']}")
        meta["data_source_id"] = canonical_notion_id(data_sources[0]["id"])

    data_source = notion.retrieve_data_source(meta["data_source_id"])
    notion.update_data_source(
        meta["data_source_id"],
        {
            "properties": build_data_source_schema_patch(data_source.get("properties") or {}),
        },
    )
    data_source = notion.retrieve_data_source(meta["data_source_id"])
    title_property_ref = data_source_title_property_ref(data_source.get("properties") or {})
    meta["title_property_ref"] = title_property_ref
    save_state(state_path, state)
    return meta["data_source_id"], title_property_ref


def note_url_map_from_state(state: dict[str, Any]) -> dict[str, str]:
    result: dict[str, str] = {}
    for note_path, entry in state.get("notes", {}).items():
        if not entry.get("page_id"):
            continue
        result[note_path] = entry.get("url") or notion_page_url(entry["page_id"])
    return result


def summarize_dry_run(notes: list[KibelaNote]) -> None:
    tag_values: set[str] = set()
    group_values: set[str] = set()
    contributor_values: set[str] = set()
    note_url_map = {note.path: f"<placeholder:{note.path}>" for note in notes if note.path}
    attachment_refs: set[str] = set()
    comments_count = sum(len(note.comments) for note in notes)
    for note in notes:
        markdown = build_full_markdown(note)
        _, attachments = preprocess_markdown(markdown, note_url_map)
        attachment_refs.update(attachment.normalized_path for attachment in attachments)
        tag_values.update(note_tags(note))
        group_values.update(note_groups(note))
        contributor_values.update(sanitize_option_name(item) for item in note.contributors if item)

    print(f"Notes: {len(notes)}")
    print(f"Distinct tags: {len(tag_values)}")
    print(f"Distinct groups: {len(group_values)}")
    print(f"Distinct contributors: {len([item for item in contributor_values if item])}")
    print(f"Referenced attachments: {len(attachment_refs)}")
    print(f"Imported comments: {comments_count}")
    sample_titles = ", ".join(note.title for note in notes[:5])
    if sample_titles:
        print(f"Sample titles: {sample_titles}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Migrate a Kibela export ZIP into Notion")
    parser.add_argument("--zip", dest="zip_path", type=Path, required=True, help="Path to a Kibela export ZIP")
    parser.add_argument("--parent-page-id", help="Parent Notion page id used when creating a new database")
    parser.add_argument("--data-source-id", help="Existing Notion data source id to import into")
    parser.add_argument("--notion-token", default=os.getenv("NOTION_TOKEN"), help="Notion integration token")
    parser.add_argument("--state-file", type=Path, default=Path(DEFAULT_STATE_FILE), help="Path to the resume state file")
    parser.add_argument("--note-limit", type=int, help="Import only the first N notes after sorting")
    parser.add_argument("--database-title", default="Kibela Import", help="Database title when creating a new Notion database")
    parser.add_argument(
        "--database-description",
        default="Imported from a Kibela markdown export",
        help="Database description when creating a new Notion database",
    )
    parser.add_argument("--dry-run", action="store_true", help="Inspect the export without calling the Notion API")
    parser.add_argument("--skip-attachments", action="store_true", help="Import text only and skip file uploads")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if not args.zip_path.exists():
        raise SystemExit(f"ZIP not found: {args.zip_path}")

    root_prefix, notes = load_notes(args.zip_path)
    if args.note_limit is not None:
        notes = notes[: args.note_limit]

    if args.dry_run:
        summarize_dry_run(notes)
        return 0

    if not args.parent_page_id and not args.data_source_id:
        raise SystemExit("Pass --data-source-id or --parent-page-id")
    if not args.notion_token:
        raise SystemExit("Set NOTION_TOKEN or pass --notion-token")

    parent_page_id = canonical_notion_id(args.parent_page_id) if args.parent_page_id else None
    data_source_id = canonical_notion_id(args.data_source_id) if args.data_source_id else None
    state = load_state(args.state_file)
    validate_state(state, args.zip_path, parent_page_id, args.state_file, data_source_id=data_source_id)
    save_state(args.state_file, state)

    notion = NotionClient(args.notion_token)
    resolved_data_source_id, title_property_ref = ensure_target_data_source(
        notion,
        state,
        args.state_file,
        parent_page_id,
        data_source_id,
        args.database_title,
        args.database_description,
    )

    print(f"Creating data source rows under {resolved_data_source_id}")
    for note in notes:
        ensure_note_page(
            notion,
            state,
            args.state_file,
            note,
            resolved_data_source_id,
            title_property_ref,
        )

    note_url_map = note_url_map_from_state(state)

    with ZipFile(args.zip_path) as archive:
        uploader = AttachmentUploader(archive, root_prefix, notion)
        for index, note in enumerate(notes, start=1):
            note_state = state["notes"][note.path]
            page_id = note_state["page_id"]
            print(f"[{index}/{len(notes)}] Importing {note.title}")
            if not note_state.get("content_complete"):
                notion.erase_page_content(page_id)

            markdown = build_full_markdown(note)
            transformed, attachments = preprocess_markdown(markdown, note_url_map)
            content_parts = iter_content_parts(transformed, attachments)

            for part_type, payload in content_parts:
                if part_type == "markdown":
                    notion.append_markdown(page_id, str(payload))
                    continue

                attachment = payload
                assert isinstance(attachment, AttachmentRef)
                if args.skip_attachments:
                    notion.append_markdown(
                        page_id,
                        f"*Attachment omitted during import: {attachment.display_name}*",
                    )
                    continue

                try:
                    block = uploader.build_block(attachment)
                except Exception as exc:  # noqa: BLE001
                    print(
                        f"  [warn] Failed to upload {attachment.normalized_path}: {exc}",
                        file=sys.stderr,
                    )
                    notion.append_markdown(
                        page_id,
                        f"*Attachment could not be uploaded: {attachment.display_name}*",
                    )
                    continue

                notion.append_block_children(page_id, [block])

            note_state["content_complete"] = True
            save_state(args.state_file, state)

    print("Migration completed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
