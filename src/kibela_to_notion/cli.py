from __future__ import annotations

import argparse
import html
import json
import math
import mimetypes
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

NOTION_VERSION = "2026-03-11"
NOTION_API_BASE = "https://api.notion.com/v1"
DEFAULT_STATE_FILE = Path(".cache/kibela_to_notion_state.json")
CHILDREN_CHUNK_SIZE = 40
MAX_RICH_TEXT_CONTENT = 2000
KIBELA_URL_RE = re.compile(r"https://[^/\s]+\.kibe\.la/notes/(?P<note_id>\d+)(?:#[^\s)]+)?")
FRONT_MATTER_RE = re.compile(r"^---\n(.*?)\n---\n(.*)$", re.DOTALL)
HEADING_RE = re.compile(r"^(#{1,3})\s+(.*)$")
ORDERED_LIST_RE = re.compile(r"^(\s*)(\d+)\.\s+(.*)$")
BULLET_LIST_RE = re.compile(r"^(\s*)[-*+]\s+(.*)$")
TODO_LIST_RE = re.compile(r"^(\s*)[-*+]\s+\[([ xX])\]\s+(.*)$")
QUOTE_RE = re.compile(r"^\s*>\s?(.*)$")
CODE_FENCE_RE = re.compile(r"^\s*```([\w#+-]*)\s*$")
DIVIDER_RE = re.compile(r"^\s*([-*_])(?:\s*\1){2,}\s*$")
TABLE_SEPARATOR_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$")
MARKDOWN_IMAGE_ONLY_RE = re.compile(r"^\s*!\[([^\]]*)\]\(([^)]+)\)\s*$")
MARKDOWN_LINK_ONLY_RE = re.compile(r"^\s*\[([^\]]+)\]\(([^)]+)\)\s*$")
HTML_IMAGE_RE = re.compile(r"<img\b[^>]*src=['\"](?P<src>[^'\"]+)['\"][^>]*>", re.IGNORECASE)
HTML_DETAILS_WITH_SUMMARY_RE = re.compile(
    r"^\s*<details>\s*<summary>(?P<summary>.*?)</summary>\s*$", re.IGNORECASE
)
HTML_SUMMARY_RE = re.compile(r"^\s*<summary>(?P<summary>.*?)</summary>\s*$", re.IGNORECASE)
HTML_TAG_RE = re.compile(r"</?span[^>]*>|</?u>")
URL_RE = re.compile(r"https?://[^\s<>\"]+")
UUID_IN_TEXT_RE = re.compile(r"([0-9a-fA-F]{32}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})")


class MigrationError(RuntimeError):
    """Raised for recoverable migration errors."""


class NotionApiError(MigrationError):
    """Raised for Notion API errors."""

    def __init__(self, message: str, status: int | None = None, payload: Any | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.payload = payload


@dataclass
class KibelaComment:
    author: str
    published_at: str
    updated_at: str
    content: str
    path: str | None = None
    comment_id: str | None = None


@dataclass
class KibelaNote:
    note_id: str
    source_path: str
    kibela_path: str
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

    @property
    def canonical_folder(self) -> str:
        if self.folders:
            return self.folders[0]
        if self.groups:
            return self.groups[0]
        return "Uncategorized"


@dataclass(frozen=True)
class TextStyle:
    bold: bool = False
    italic: bool = False
    strikethrough: bool = False
    underline: bool = False
    code: bool = False

    def with_updates(self, **updates: bool) -> "TextStyle":
        return TextStyle(
            bold=updates.get("bold", self.bold),
            italic=updates.get("italic", self.italic),
            strikethrough=updates.get("strikethrough", self.strikethrough),
            underline=updates.get("underline", self.underline),
            code=updates.get("code", self.code),
        )

    def annotations(self) -> dict[str, Any]:
        return {
            "bold": self.bold,
            "italic": self.italic,
            "strikethrough": self.strikethrough,
            "underline": self.underline,
            "code": self.code,
            "color": "default",
        }


def build_plain_rich_text(text: str) -> list[dict[str, Any]]:
    if not text:
        return []
    parts: list[dict[str, Any]] = []
    remaining = html.unescape(text)
    while remaining:
        chunk = remaining[:MAX_RICH_TEXT_CONTENT]
        remaining = remaining[MAX_RICH_TEXT_CONTENT:]
        parts.append(
            {
                "type": "text",
                "text": {"content": chunk, "link": None},
                "annotations": TextStyle().annotations(),
            }
        )
    return parts


@dataclass
class StateStore:
    path: Path
    data: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> "StateStore":
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
        else:
            raw = {}
        raw.setdefault("folders", {})
        raw.setdefault("notes", {})
        raw.setdefault("attachments", {})
        raw.setdefault("errors", {})
        return cls(path=path, data=raw)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")


class KibelaExport:
    def __init__(self, zip_path: Path) -> None:
        self.zip_path = zip_path
        self.archive = zipfile.ZipFile(zip_path)
        self.root_prefix = self._detect_root_prefix()
        self._notes: list[KibelaNote] | None = None

    def _detect_root_prefix(self) -> str:
        for name in self.archive.namelist():
            if "/notes/" in name and name.endswith(".md"):
                return name.split("/notes/", 1)[0] + "/"
        raise MigrationError(f"No Kibela notes found in {self.zip_path}")

    def load_notes(self) -> list[KibelaNote]:
        if self._notes is not None:
            return self._notes
        notes: list[KibelaNote] = []
        for name in sorted(self.archive.namelist()):
            if not name.startswith(f"{self.root_prefix}notes/") or not name.endswith(".md"):
                continue
            text = self.archive.read(name).decode("utf-8")
            notes.append(self._parse_note(name, text))
        notes.sort(key=lambda note: int(note.note_id))
        self._notes = notes
        return notes

    def read_attachment(self, reference: str) -> tuple[str, bytes]:
        normalized = self.normalize_attachment_reference(reference)
        zip_name = f"{self.root_prefix}{normalized}"
        try:
            return normalized, self.archive.read(zip_name)
        except KeyError as exc:
            raise MigrationError(f"Attachment not found in export: {reference}") from exc

    def normalize_attachment_reference(self, reference: str) -> str:
        cleaned = reference.strip().split("#", 1)[0].split("?", 1)[0]
        cleaned = cleaned.removeprefix("./")
        cleaned = cleaned.removeprefix("../")
        cleaned = cleaned.removeprefix("/")
        cleaned = re.sub(r"/file_preview$", "", cleaned)
        if cleaned.startswith(self.root_prefix):
            cleaned = cleaned[len(self.root_prefix) :]
        return cleaned

    def _parse_note(self, source_path: str, text: str) -> KibelaNote:
        match = FRONT_MATTER_RE.match(text)
        if not match:
            raise MigrationError(f"Missing front matter in {source_path}")
        raw_front_matter = match.group(1)
        body = match.group(2).lstrip("\n")
        front_matter = self._parse_front_matter(raw_front_matter)
        note_id = source_path.rsplit("/", 1)[-1].split("-", 1)[0]
        title = self._extract_title(body, source_path)
        return KibelaNote(
            note_id=note_id,
            source_path=source_path,
            kibela_path=front_matter.get("path") or f"/notes/{note_id}",
            title=title,
            author=front_matter.get("author") or "",
            contributors=front_matter.get("contributors", []),
            folders=front_matter.get("folders", []),
            groups=front_matter.get("groups", []),
            published_at=front_matter.get("published_at") or "",
            updated_at=front_matter.get("updated_at") or "",
            archived_at=front_matter.get("archived_at"),
            comments=front_matter.get("comments", []),
            body=body,
        )

    def _parse_front_matter(self, raw: str) -> dict[str, Any]:
        lines = raw.splitlines()
        data: dict[str, Any] = {}
        index = 0
        while index < len(lines):
            line = lines[index]
            if not line or line.startswith(" "):
                index += 1
                continue
            if ":" not in line:
                index += 1
                continue
            key, value = line.split(":", 1)
            key = key.strip()
            value = value.lstrip()
            if key == "comments":
                comments, index = self._parse_comments(lines, index + 1, value)
                data[key] = comments
                continue
            if value == "[]":
                data[key] = []
                index += 1
                continue
            if not value:
                items, new_index = self._parse_string_list(lines, index + 1)
                if items:
                    data[key] = items
                    index = new_index
                    continue
                data[key] = None
                index += 1
                continue
            data[key] = self._clean_scalar(value)
            index += 1
        return data

    def _parse_string_list(self, lines: list[str], start: int) -> tuple[list[str], int]:
        items: list[str] = []
        index = start
        while index < len(lines):
            line = lines[index]
            if line.startswith("- "):
                items.append(self._clean_scalar(line[2:].strip()) or "")
                index += 1
                continue
            if line.startswith("  - "):
                break
            if line and not line.startswith(" "):
                break
            index += 1
        return items, index

    def _parse_comments(self, lines: list[str], start: int, value: str) -> tuple[list[KibelaComment], int]:
        if value == "[]":
            return [], start
        comments: list[KibelaComment] = []
        index = start
        while index < len(lines):
            if not lines[index].startswith("- id:"):
                break
            comment: dict[str, Any] = {"id": self._clean_scalar(lines[index].split(":", 1)[1].strip())}
            index += 1
            while index < len(lines):
                line = lines[index]
                if line.startswith("- id:"):
                    break
                if line and not line.startswith("  "):
                    break
                stripped = line[2:] if line.startswith("  ") else line
                if stripped.startswith("content:"):
                    index += 1
                    content_lines: list[str] = []
                    while index < len(lines):
                        content_line = lines[index]
                        if content_line.startswith("- id:"):
                            break
                        if content_line and not content_line.startswith("    "):
                            break
                        content_lines.append(content_line[4:] if content_line.startswith("    ") else "")
                        index += 1
                    comment["content"] = "\n".join(content_lines).rstrip()
                    continue
                if ":" in stripped:
                    nested_key, nested_value = stripped.split(":", 1)
                    comment[nested_key.strip()] = self._clean_scalar(nested_value.strip())
                index += 1
            comments.append(
                KibelaComment(
                    author=comment.get("author") or "",
                    published_at=comment.get("published_at") or "",
                    updated_at=comment.get("updated_at") or "",
                    content=comment.get("content") or "",
                    path=comment.get("path"),
                    comment_id=comment.get("id"),
                )
            )
        return comments, index

    def _clean_scalar(self, value: str) -> str | None:
        cleaned = value.strip()
        if not cleaned:
            return None
        if cleaned.startswith(("'", '"')) and cleaned.endswith(("'", '"')) and len(cleaned) >= 2:
            cleaned = cleaned[1:-1]
        return cleaned

    def _extract_title(self, body: str, source_path: str) -> str:
        for line in body.splitlines():
            match = HEADING_RE.match(line.strip())
            if match and len(match.group(1)) == 1:
                return self._strip_inline_html(match.group(2).strip())
        stem = Path(source_path).stem
        fallback = stem.split("-", 1)[1] if "-" in stem else stem
        return fallback.replace("_", " ")

    def _strip_inline_html(self, text: str) -> str:
        return html.unescape(HTML_TAG_RE.sub("", text))


class NotionClient:
    def __init__(self, token: str, dry_run: bool = False) -> None:
        self.token = token
        self.dry_run = dry_run

    def create_page(self, parent_page_id: str, title: str) -> dict[str, Any]:
        if self.dry_run:
            fake_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"dry-run-page:{parent_page_id}:{title}"))
            return {"id": fake_id, "url": f"https://www.notion.so/{fake_id.replace('-', '')}"}
        payload = {
            "parent": {"type": "page_id", "page_id": parent_page_id},
            "properties": {
                "title": {
                    "title": [
                        {
                            "type": "text",
                            "text": {"content": title[:MAX_RICH_TEXT_CONTENT]},
                        }
                    ]
                }
            },
        }
        return self._request_json("POST", f"{NOTION_API_BASE}/pages", payload)

    def append_children(self, block_id: str, children: list[dict[str, Any]]) -> dict[str, Any]:
        if self.dry_run:
            return {"results": children}
        payload = {"children": children}
        return self._request_json("PATCH", f"{NOTION_API_BASE}/blocks/{block_id}/children", payload)

    def create_file_upload(
        self,
        filename: str,
        content_type: str,
        mode: str = "single_part",
        number_of_parts: int | None = None,
    ) -> dict[str, Any]:
        if self.dry_run:
            fake_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"dry-run-file:{filename}:{mode}:{number_of_parts or 1}"))
            return {
                "id": fake_id,
                "upload_url": f"{NOTION_API_BASE}/file_uploads/{fake_id}/send",
                "status": "pending",
                "filename": filename,
                "content_type": content_type,
            }
        payload: dict[str, Any] = {
            "mode": mode,
            "filename": filename,
            "content_type": content_type,
        }
        if number_of_parts is not None:
            payload["number_of_parts"] = number_of_parts
        return self._request_json("POST", f"{NOTION_API_BASE}/file_uploads", payload)

    def send_file_upload(
        self,
        file_upload_id: str,
        filename: str,
        content_type: str,
        content: bytes,
        part_number: int | None = None,
    ) -> dict[str, Any]:
        if self.dry_run:
            return {
                "id": file_upload_id,
                "status": "uploaded",
                "filename": filename,
                "content_type": content_type,
                "content_length": len(content),
            }
        fields: dict[str, str] = {}
        if part_number is not None:
            fields["part_number"] = str(part_number)
        return self._request_multipart(
            "POST",
            f"{NOTION_API_BASE}/file_uploads/{file_upload_id}/send",
            fields=fields,
            files=[("file", filename, content_type, content)],
        )

    def complete_file_upload(self, file_upload_id: str) -> dict[str, Any]:
        if self.dry_run:
            return {"id": file_upload_id, "status": "uploaded"}
        return self._request_json("POST", f"{NOTION_API_BASE}/file_uploads/{file_upload_id}/complete", {})

    def _request_json(self, method: str, url: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": "application/json",
        }
        return self._request(method, url, body=body, headers=headers)

    def _request_multipart(
        self,
        method: str,
        url: str,
        fields: dict[str, str],
        files: list[tuple[str, str, str, bytes]],
    ) -> dict[str, Any]:
        boundary = f"----CodexBoundary{uuid.uuid4().hex}"
        body_parts: list[bytes] = []
        for key, value in fields.items():
            body_parts.append(
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
                    f"{value}\r\n"
                ).encode("utf-8")
            )
        for field_name, filename, content_type, content in files:
            safe_filename = filename.replace('"', "")
            body_parts.append(
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{field_name}"; filename="{safe_filename}"\r\n'
                    f"Content-Type: {content_type}\r\n\r\n"
                ).encode("utf-8")
            )
            body_parts.append(content)
            body_parts.append(b"\r\n")
        body_parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        }
        return self._request(method, url, body=b"".join(body_parts), headers=headers)

    def _request(self, method: str, url: str, body: bytes, headers: dict[str, str]) -> dict[str, Any]:
        attempts = 0
        while True:
            attempts += 1
            request = urllib.request.Request(url=url, data=body, headers=headers, method=method)
            try:
                with urllib.request.urlopen(request, timeout=60) as response:
                    raw = response.read().decode("utf-8")
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as exc:
                payload = self._decode_error_payload(exc)
                if exc.code == 429 and attempts <= 8:
                    retry_after = self._retry_after_seconds(exc.headers.get("Retry-After"))
                    time.sleep(retry_after)
                    continue
                if exc.code in {500, 503} and attempts <= 6:
                    time.sleep(min(2**attempts, 20))
                    continue
                message = payload.get("message") or exc.reason or "Notion API request failed"
                raise NotionApiError(message, status=exc.code, payload=payload) from exc
            except urllib.error.URLError as exc:
                if attempts <= 4:
                    time.sleep(min(2**attempts, 10))
                    continue
                raise NotionApiError(str(exc.reason)) from exc

    def _decode_error_payload(self, exc: urllib.error.HTTPError) -> dict[str, Any]:
        try:
            raw = exc.read().decode("utf-8")
        except Exception:
            return {}
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {"message": raw}

    def _retry_after_seconds(self, header_value: str | None) -> int:
        try:
            return max(1, int(header_value or "1"))
        except ValueError:
            return 1


class MarkdownToNotionParser:
    def __init__(
        self,
        note_url_map: dict[str, str],
        note_title_map: dict[str, str],
        attachment_block_builder,
    ) -> None:
        self.note_url_map = note_url_map
        self.note_title_map = note_title_map
        self.attachment_block_builder = attachment_block_builder

    def parse(self, note: KibelaNote, include_comments: bool = True) -> list[dict[str, Any]]:
        blocks = self._build_metadata_blocks(note)
        lines = self._remove_redundant_title_heading(note.title, self._normalize_body(note.body).splitlines())
        blocks.extend(self._parse_lines(lines))
        if include_comments and note.comments:
            blocks.extend(self._build_comment_blocks(note.comments))
        return blocks

    def _build_metadata_blocks(self, note: KibelaNote) -> list[dict[str, Any]]:
        metadata_lines = [
            f"Migrated from Kibela {note.kibela_path}",
            f"Author: {note.author or 'unknown'}",
            f"Contributors: {', '.join(note.contributors) if note.contributors else 'none'}",
            f"Published: {note.published_at or 'unknown'}",
            f"Updated: {note.updated_at or 'unknown'}",
            f"Folders: {', '.join(note.folders) if note.folders else 'none'}",
            f"Groups: {', '.join(note.groups) if note.groups else 'none'}",
        ]
        if note.archived_at:
            metadata_lines.append(f"Archived at: {note.archived_at}")
        return [self._paragraph_block("\n".join(metadata_lines))]

    def _build_comment_blocks(self, comments: list[KibelaComment]) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = [self._heading_block("Comments", level=2)]
        for comment in comments:
            header = f"{comment.author} ({comment.published_at})"
            blocks.append(self._quote_block(header))
            if comment.content:
                blocks.extend(self._split_paragraph_text(comment.content))
        return blocks

    def _normalize_body(self, body: str) -> str:
        cleaned = body.replace("\r\n", "\n").replace("\r", "\n")
        cleaned = cleaned.replace("<br>", "\n").replace("<br/>", "\n").replace("<br />", "\n")
        cleaned = HTML_TAG_RE.sub("", cleaned)
        cleaned = cleaned.replace("\\[", "[").replace("\\]", "]")
        cleaned = cleaned.replace("\\(", "(").replace("\\)", ")")
        return cleaned

    def _remove_redundant_title_heading(self, title: str, lines: list[str]) -> list[str]:
        normalized_title = self._strip_inline_markup(title).strip()
        for index, line in enumerate(lines):
            stripped = line.strip()
            if not stripped:
                continue
            match = HEADING_RE.match(stripped)
            if match and len(match.group(1)) == 1:
                heading_text = self._strip_inline_markup(match.group(2)).strip()
                if heading_text == normalized_title:
                    return lines[:index] + lines[index + 1 :]
            break
        return lines

    def _parse_lines(self, lines: list[str], stop_at_details_end: bool = False) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        index = 0
        while index < len(lines):
            line = lines[index]
            stripped = line.strip()
            if not stripped:
                index += 1
                continue
            if stop_at_details_end and stripped.lower() == "</details>":
                break
            if details_match := HTML_DETAILS_WITH_SUMMARY_RE.match(stripped):
                child_lines, next_index = self._collect_details_body(lines, index + 1)
                children = self._parse_lines(child_lines, stop_at_details_end=False)
                blocks.append(self._toggle_block(details_match.group("summary"), children))
                index = next_index
                continue
            if stripped.lower() == "<details>":
                summary, summary_index = self._read_details_summary(lines, index + 1)
                child_lines, next_index = self._collect_details_body(lines, summary_index)
                children = self._parse_lines(child_lines, stop_at_details_end=False)
                blocks.append(self._toggle_block(summary, children))
                index = next_index
                continue
            if CODE_FENCE_RE.match(line):
                block, index = self._parse_code_block(lines, index)
                blocks.extend(block)
                continue
            if heading_match := HEADING_RE.match(stripped):
                level = min(len(heading_match.group(1)), 3)
                blocks.append(self._heading_block(heading_match.group(2), level))
                index += 1
                continue
            if DIVIDER_RE.match(stripped):
                blocks.append({"type": "divider", "divider": {}})
                index += 1
                continue
            if self._is_table_start(lines, index):
                table_block, index = self._parse_table(lines, index)
                blocks.append(table_block)
                continue
            if QUOTE_RE.match(line):
                quote_lines, index = self._collect_quote_lines(lines, index)
                blocks.append(self._quote_block("\n".join(quote_lines)))
                continue
            if self._is_list_line(line):
                list_blocks, index = self._parse_list(lines, index)
                blocks.extend(list_blocks)
                continue
            standalone_media = self._parse_standalone_media_line(stripped)
            if standalone_media:
                blocks.append(standalone_media)
                index += 1
                continue
            paragraph_lines, index = self._collect_paragraph_lines(lines, index)
            paragraph_text = "\n".join(paragraph_lines).strip()
            blocks.extend(self._split_paragraph_text(paragraph_text))
        return blocks

    def _read_details_summary(self, lines: list[str], index: int) -> tuple[str, int]:
        while index < len(lines):
            stripped = lines[index].strip()
            if not stripped:
                index += 1
                continue
            if match := HTML_SUMMARY_RE.match(stripped):
                return match.group("summary"), index + 1
            return "Details", index
        return "Details", index

    def _collect_details_body(self, lines: list[str], index: int) -> tuple[list[str], int]:
        body_lines: list[str] = []
        depth = 1
        while index < len(lines):
            stripped = lines[index].strip().lower()
            if stripped.startswith("<details"):
                depth += 1
            elif stripped == "</details>":
                depth -= 1
                if depth == 0:
                    return body_lines, index + 1
            body_lines.append(lines[index])
            index += 1
        return body_lines, index

    def _parse_code_block(self, lines: list[str], start: int) -> tuple[list[dict[str, Any]], int]:
        opening = lines[start].strip()
        language = CODE_FENCE_RE.match(opening).group(1) if CODE_FENCE_RE.match(opening) else ""
        language = self._normalize_code_language(language)
        index = start + 1
        content_lines: list[str] = []
        while index < len(lines):
            if CODE_FENCE_RE.match(lines[index]):
                index += 1
                break
            content_lines.append(lines[index])
            index += 1
        code = "\n".join(content_lines).rstrip("\n")
        return [self._code_block(code, language)], index

    def _normalize_code_language(self, language: str) -> str:
        if not language:
            return "plain text"
        aliases = {
            "shell": "shell",
            "bash": "shell",
            "sh": "shell",
            "python": "python",
            "python3": "python",
            "js": "javascript",
            "javascript": "javascript",
            "json": "json",
            "yaml": "yaml",
            "yml": "yaml",
            "cpp": "c++",
            "c++": "c++",
            "text": "plain text",
        }
        return aliases.get(language.lower(), "plain text")

    def _is_table_start(self, lines: list[str], index: int) -> bool:
        if index + 1 >= len(lines):
            return False
        return bool(lines[index].strip().startswith("|") and TABLE_SEPARATOR_RE.match(lines[index + 1].strip()))

    def _parse_table(self, lines: list[str], start: int) -> tuple[dict[str, Any], int]:
        rows: list[list[str]] = []
        index = start
        while index < len(lines) and lines[index].strip().startswith("|"):
            if TABLE_SEPARATOR_RE.match(lines[index].strip()):
                index += 1
                continue
            rows.append(self._split_table_row(lines[index]))
            index += 1
        width = max((len(row) for row in rows), default=1)
        padded_rows = [row + [""] * (width - len(row)) for row in rows]
        row_blocks = []
        for row in padded_rows:
            row_blocks.append(
                {
                    "type": "table_row",
                    "table_row": {
                        "cells": [self._rich_text_or_empty(cell) for cell in row],
                    },
                }
            )
        return (
            {
                "type": "table",
                "table": {
                    "table_width": width,
                    "has_column_header": True,
                    "has_row_header": False,
                    "children": row_blocks,
                },
            },
            index,
        )

    def _split_table_row(self, line: str) -> list[str]:
        stripped = line.strip().strip("|")
        return [cell.strip() for cell in stripped.split("|")]

    def _collect_quote_lines(self, lines: list[str], start: int) -> tuple[list[str], int]:
        collected: list[str] = []
        index = start
        while index < len(lines):
            match = QUOTE_RE.match(lines[index])
            if not match:
                break
            collected.append(match.group(1))
            index += 1
        return collected, index

    def _is_list_line(self, line: str) -> bool:
        return bool(TODO_LIST_RE.match(line) or ORDERED_LIST_RE.match(line) or BULLET_LIST_RE.match(line))

    def _parse_list(self, lines: list[str], start: int) -> tuple[list[dict[str, Any]], int]:
        blocks: list[dict[str, Any]] = []
        index = start
        while index < len(lines):
            line = lines[index]
            if not line.strip():
                lookahead = index + 1
                while lookahead < len(lines) and not lines[lookahead].strip():
                    lookahead += 1
                if lookahead < len(lines) and self._is_list_line(lines[lookahead]):
                    index = lookahead
                    continue
                break
            todo_match = TODO_LIST_RE.match(line)
            ordered_match = ORDERED_LIST_RE.match(line)
            bullet_match = BULLET_LIST_RE.match(line)
            if not any([todo_match, ordered_match, bullet_match]):
                break
            raw_text = (
                todo_match.group(3)
                if todo_match
                else ordered_match.group(3)
                if ordered_match
                else bullet_match.group(2)
            )
            index += 1
            continuation: list[str] = []
            while index < len(lines):
                candidate = lines[index]
                if not candidate.strip():
                    break
                if self._is_list_line(candidate):
                    break
                if self._is_block_boundary(candidate):
                    break
                continuation.append(candidate.strip())
                index += 1
            item_text = "\n".join([raw_text] + continuation).strip()
            attachment_blocks, list_text = self._extract_attachment_blocks(item_text)
            if todo_match:
                checked = todo_match.group(2).lower() == "x"
                blocks.append(self._to_do_block(list_text or item_text, checked=checked))
            elif ordered_match:
                blocks.append(self._numbered_list_block(list_text or item_text))
            else:
                blocks.append(self._bulleted_list_block(list_text or item_text))
            blocks.extend(attachment_blocks)
        return blocks, index

    def _is_block_boundary(self, line: str) -> bool:
        stripped = line.strip()
        return bool(
            stripped
            and (
                HEADING_RE.match(stripped)
                or DIVIDER_RE.match(stripped)
                or CODE_FENCE_RE.match(stripped)
                or stripped.lower() in {"</details>", "<details>"}
                or HTML_DETAILS_WITH_SUMMARY_RE.match(stripped)
                or self._parse_standalone_media_line(stripped)
                or stripped.startswith("|")
            )
        )

    def _collect_paragraph_lines(self, lines: list[str], start: int) -> tuple[list[str], int]:
        collected: list[str] = []
        index = start
        while index < len(lines):
            line = lines[index]
            stripped = line.strip()
            if not stripped:
                break
            if collected and (
                HEADING_RE.match(stripped)
                or DIVIDER_RE.match(stripped)
                or CODE_FENCE_RE.match(line)
                or HTML_DETAILS_WITH_SUMMARY_RE.match(stripped)
                or stripped.lower() in {"<details>", "</details>"}
                or self._is_list_line(line)
                or self._parse_standalone_media_line(stripped)
                or self._is_table_start(lines, index)
                or QUOTE_RE.match(line)
            ):
                break
            collected.append(line)
            index += 1
        return collected, index

    def _split_paragraph_text(self, text: str) -> list[dict[str, Any]]:
        if not text:
            return []
        normalized = text.strip()
        chunks: list[str] = []
        buffer = ""
        for part in normalized.split("\n"):
            candidate = part if not buffer else f"{buffer}\n{part}"
            if len(candidate) <= MAX_RICH_TEXT_CONTENT:
                buffer = candidate
                continue
            if buffer:
                chunks.append(buffer)
            while len(part) > MAX_RICH_TEXT_CONTENT:
                chunks.append(part[:MAX_RICH_TEXT_CONTENT])
                part = part[MAX_RICH_TEXT_CONTENT:]
            buffer = part
        if buffer:
            chunks.append(buffer)
        return [self._paragraph_block(chunk) for chunk in chunks]

    def _parse_standalone_media_line(self, stripped: str) -> dict[str, Any] | None:
        sanitized = stripped
        sanitized = re.sub(r"^\s*-\s*", "", sanitized)
        if html_match := HTML_IMAGE_RE.search(sanitized):
            src = html_match.group("src")
            caption = self._extract_img_caption(sanitized)
            return self._build_media_block(src, caption)
        if image_match := MARKDOWN_IMAGE_ONLY_RE.match(sanitized):
            return self._build_media_block(image_match.group(2), image_match.group(1))
        if link_match := MARKDOWN_LINK_ONLY_RE.match(sanitized):
            target = link_match.group(2)
            if self._is_local_attachment(target):
                return self._build_media_block(target, link_match.group(1))
        return None

    def _extract_attachment_blocks(self, text: str) -> tuple[list[dict[str, Any]], str]:
        stripped = text.strip()
        match = re.fullmatch(r"~~\s*\[([^\]]+)\]\(([^)]+)\)\s*~~", stripped)
        if match and self._is_local_attachment(match.group(2)):
            label = f"~~{match.group(1)}~~"
            return [self._build_media_block(match.group(2), match.group(1))], label
        match = MARKDOWN_IMAGE_ONLY_RE.match(stripped)
        if match and self._is_local_attachment(match.group(2)):
            return [self._build_media_block(match.group(2), match.group(1))], match.group(1)
        match = MARKDOWN_LINK_ONLY_RE.match(stripped)
        if match and self._is_local_attachment(match.group(2)):
            return [self._build_media_block(match.group(2), match.group(1))], match.group(1)
        return [], text

    def _extract_img_caption(self, tag: str) -> str:
        for attribute in ("title", "alt"):
            match = re.search(rf"{attribute}=['\"]([^'\"]+)['\"]", tag)
            if match:
                return match.group(1)
        return ""

    def _build_media_block(self, source: str, caption: str) -> dict[str, Any]:
        kind = self._classify_media(source)
        if self._is_local_attachment(source):
            return self.attachment_block_builder(source, caption, kind)
        resolved_url = self._resolve_url(source)
        rich_caption = self._rich_text_or_empty(caption)
        if kind == "image":
            return {"type": "image", "image": {"type": "external", "external": {"url": resolved_url}, "caption": rich_caption}}
        if kind == "pdf":
            return {"type": "pdf", "pdf": {"type": "external", "external": {"url": resolved_url}, "caption": rich_caption}}
        if kind == "video":
            return {"type": "video", "video": {"type": "external", "external": {"url": resolved_url}, "caption": rich_caption}}
        return {"type": "file", "file": {"type": "external", "external": {"url": resolved_url}, "caption": rich_caption}}

    def _classify_media(self, source: str) -> str:
        path = source.split("?", 1)[0].split("#", 1)[0]
        extension = Path(path).suffix.lower()
        if extension in {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".svg"}:
            return "image"
        if extension == ".pdf":
            return "pdf"
        if extension in {".mp4", ".webm", ".ogv"}:
            return "video"
        return "file"

    def _is_local_attachment(self, source: str) -> bool:
        return "attachments/" in source and not source.startswith(("http://", "https://"))

    def _resolve_url(self, url: str) -> str:
        match = KIBELA_URL_RE.search(url)
        if not match:
            return url
        return self.note_url_map.get(match.group("note_id"), url.split("#", 1)[0])

    def _rich_text_or_empty(self, text: str) -> list[dict[str, Any]]:
        return self._parse_inline(text)

    def _parse_inline(self, text: str, style: TextStyle | None = None, link_url: str | None = None) -> list[dict[str, Any]]:
        base_style = style or TextStyle()
        normalized = html.unescape(text)
        segments: list[dict[str, Any]] = []
        index = 0
        while index < len(normalized):
            if normalized.startswith("**", index):
                end = normalized.find("**", index + 2)
                if end != -1:
                    segments.extend(self._parse_inline(normalized[index + 2 : end], base_style.with_updates(bold=True), link_url))
                    index = end + 2
                    continue
            if normalized.startswith("~~", index):
                end = normalized.find("~~", index + 2)
                if end != -1:
                    segments.extend(
                        self._parse_inline(
                            normalized[index + 2 : end],
                            base_style.with_updates(strikethrough=True),
                            link_url,
                        )
                    )
                    index = end + 2
                    continue
            if normalized[index] == "`":
                end = normalized.find("`", index + 1)
                if end != -1:
                    segments.extend(self._make_text_objects(normalized[index + 1 : end], base_style.with_updates(code=True), link_url))
                    index = end + 1
                    continue
            if normalized[index] == "*" and not normalized.startswith("**", index):
                end = normalized.find("*", index + 1)
                if end != -1:
                    segments.extend(self._parse_inline(normalized[index + 1 : end], base_style.with_updates(italic=True), link_url))
                    index = end + 1
                    continue
            if normalized[index] == "[":
                link = self._consume_markdown_link(normalized, index)
                if link:
                    label, url, next_index = link
                    segments.extend(self._parse_inline(label, base_style, self._resolve_url(url)))
                    index = next_index
                    continue
            url_match = URL_RE.match(normalized, index)
            if url_match:
                raw_url = url_match.group(0).rstrip(").,")
                segments.extend(self._make_text_objects(raw_url, base_style, self._resolve_url(raw_url)))
                index += len(raw_url)
                continue
            next_special = self._find_next_special(normalized, index)
            if next_special == index:
                next_special = index + 1
            plain = normalized[index:next_special]
            segments.extend(self._make_text_objects(plain, base_style, link_url))
            index = next_special
        return [segment for segment in segments if segment["text"]["content"]]

    def _consume_markdown_link(self, text: str, start: int) -> tuple[str, str, int] | None:
        close_bracket = text.find("]", start + 1)
        if close_bracket == -1 or close_bracket + 1 >= len(text) or text[close_bracket + 1] != "(":
            return None
        close_paren = text.find(")", close_bracket + 2)
        if close_paren == -1:
            return None
        return text[start + 1 : close_bracket], text[close_bracket + 2 : close_paren], close_paren + 1

    def _find_next_special(self, text: str, start: int) -> int:
        special_positions = [len(text)]
        for needle in ("**", "~~", "`", "*", "[", "http://", "https://"):
            position = text.find(needle, start)
            if position != -1:
                special_positions.append(position)
        return min(special_positions)

    def _make_text_objects(self, text: str, style: TextStyle, link_url: str | None) -> list[dict[str, Any]]:
        if not text:
            return []
        parts: list[dict[str, Any]] = []
        remaining = text
        while remaining:
            chunk = remaining[:MAX_RICH_TEXT_CONTENT]
            remaining = remaining[MAX_RICH_TEXT_CONTENT:]
            parts.append(
                {
                    "type": "text",
                    "text": {
                        "content": chunk,
                        "link": {"url": link_url[:MAX_RICH_TEXT_CONTENT]} if link_url else None,
                    },
                    "annotations": style.annotations(),
                }
            )
        return parts

    def _paragraph_block(self, text: str) -> dict[str, Any]:
        return {"type": "paragraph", "paragraph": {"rich_text": self._parse_inline(text), "color": "default"}}

    def _heading_block(self, text: str, level: int) -> dict[str, Any]:
        block_type = f"heading_{level}"
        return {
            "type": block_type,
            block_type: {
                "rich_text": self._parse_inline(self._strip_inline_markup(text)),
                "color": "default",
                "is_toggleable": False,
            },
        }

    def _quote_block(self, text: str) -> dict[str, Any]:
        return {"type": "quote", "quote": {"rich_text": self._parse_inline(text), "color": "default"}}

    def _code_block(self, text: str, language: str) -> dict[str, Any]:
        return {
            "type": "code",
            "code": {
                "rich_text": self._make_text_objects(text or "", TextStyle(code=True), None),
                "caption": [],
                "language": language,
            },
        }

    def _bulleted_list_block(self, text: str) -> dict[str, Any]:
        return {
            "type": "bulleted_list_item",
            "bulleted_list_item": {"rich_text": self._parse_inline(text), "color": "default"},
        }

    def _numbered_list_block(self, text: str) -> dict[str, Any]:
        return {
            "type": "numbered_list_item",
            "numbered_list_item": {"rich_text": self._parse_inline(text), "color": "default"},
        }

    def _to_do_block(self, text: str, checked: bool) -> dict[str, Any]:
        return {
            "type": "to_do",
            "to_do": {"rich_text": self._parse_inline(text), "checked": checked, "color": "default"},
        }

    def _toggle_block(self, text: str, children: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "type": "toggle",
            "toggle": {"rich_text": self._parse_inline(text), "color": "default", "children": children},
        }

    def _strip_inline_markup(self, text: str) -> str:
        return html.unescape(HTML_TAG_RE.sub("", text))


class KibelaToNotionMigrator:
    def __init__(
        self,
        export: KibelaExport,
        notion: NotionClient,
        state: StateStore,
        parent_page_id: str,
        include_comments: bool = True,
    ) -> None:
        self.export = export
        self.notion = notion
        self.state = state
        self.parent_page_id = parent_page_id
        self.include_comments = include_comments

    def run(self, limit: int | None = None) -> int:
        notes = self.export.load_notes()
        if limit is not None:
            notes = notes[:limit]
        self._log(f"Loaded {len(notes)} Kibela notes from {self.export.zip_path}")
        self._ensure_all_pages(notes)
        note_url_map = {note.note_id: self.state.data["notes"][note.note_id]["url"] for note in notes}
        note_title_map = {note.note_id: note.title for note in notes}
        parser = MarkdownToNotionParser(note_url_map, note_title_map, self._build_attachment_block)
        failures = 0
        for index, note in enumerate(notes, start=1):
            note_state = self.state.data["notes"][note.note_id]
            if note_state.get("children_appended"):
                self._log(f"[{index}/{len(notes)}] Skipping content for note {note.note_id}; already migrated")
                continue
            try:
                self._log(f"[{index}/{len(notes)}] Migrating content for note {note.note_id} {note.title}")
                blocks = parser.parse(note, include_comments=self.include_comments)
                self._append_blocks(note_state["page_id"], blocks)
                note_state["children_appended"] = True
                note_state.pop("error", None)
                self.state.data["errors"].pop(note.note_id, None)
                self.state.save()
            except Exception as exc:  # noqa: BLE001
                failures += 1
                message = str(exc)
                note_state["error"] = message
                self.state.data["errors"][note.note_id] = message
                self.state.save()
                self._log(f"Failed to migrate note {note.note_id}: {message}")
        return failures

    def _ensure_all_pages(self, notes: list[KibelaNote]) -> None:
        for note in notes:
            folder_parent_id = self._ensure_folder_path(note.canonical_folder.split(" / "))
            existing = self.state.data["notes"].get(note.note_id)
            if existing and existing.get("page_id"):
                continue
            self._log(f"Creating Notion page for note {note.note_id} {note.title}")
            page = self.notion.create_page(folder_parent_id, note.title)
            self.state.data["notes"][note.note_id] = {
                "page_id": page["id"],
                "url": page["url"],
                "title": note.title,
                "kibela_path": note.kibela_path,
                "canonical_folder": note.canonical_folder,
                "children_appended": False,
            }
            self.state.save()

    def _ensure_folder_path(self, segments: list[str]) -> str:
        current_parent = self.parent_page_id
        path_parts: list[str] = []
        for segment in [segment.strip() for segment in segments if segment.strip()]:
            path_parts.append(segment)
            folder_key = " / ".join(path_parts)
            folder_state = self.state.data["folders"].get(folder_key)
            if folder_state and folder_state.get("page_id"):
                current_parent = folder_state["page_id"]
                continue
            self._log(f"Creating folder page {folder_key}")
            page = self.notion.create_page(current_parent, segment)
            self.state.data["folders"][folder_key] = {"page_id": page["id"], "url": page["url"]}
            self.state.save()
            current_parent = page["id"]
        return current_parent

    def _append_blocks(self, page_id: str, blocks: list[dict[str, Any]]) -> None:
        for start in range(0, len(blocks), CHILDREN_CHUNK_SIZE):
            chunk = blocks[start : start + CHILDREN_CHUNK_SIZE]
            self.notion.append_children(page_id, chunk)

    def _build_attachment_block(self, source: str, caption: str, kind: str) -> dict[str, Any]:
        normalized, content = self.export.read_attachment(source)
        try:
            cached = self.state.data["attachments"].get(normalized)
            upload_id: str | None = None
            if cached and cached.get("file_upload_id"):
                upload_id = cached["file_upload_id"]
            if upload_id is None:
                filename = self._derive_attachment_filename(normalized, caption)
                content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
                size = len(content)
                number_of_parts = math.ceil(size / (10 * 1024 * 1024))
                mode = "multi_part" if size > 20 * 1024 * 1024 else "single_part"
                upload = self.notion.create_file_upload(
                    filename=filename,
                    content_type=content_type,
                    mode=mode,
                    number_of_parts=number_of_parts if mode == "multi_part" else None,
                )
                upload_id = upload["id"]
                if mode == "multi_part":
                    chunk_size = 10 * 1024 * 1024
                    for part_number, offset in enumerate(range(0, size, chunk_size), start=1):
                        self.notion.send_file_upload(
                            file_upload_id=upload_id,
                            filename=filename,
                            content_type=content_type,
                            content=content[offset : offset + chunk_size],
                            part_number=part_number,
                        )
                    self.notion.complete_file_upload(upload_id)
                else:
                    self.notion.send_file_upload(
                        file_upload_id=upload_id,
                        filename=filename,
                        content_type=content_type,
                        content=content,
                    )
                self.state.data["attachments"][normalized] = {
                    "file_upload_id": upload_id,
                    "filename": filename,
                    "content_type": content_type,
                }
                self.state.save()
        except Exception as exc:  # noqa: BLE001
            placeholder = caption or Path(normalized).name
            message = f"Attachment not uploaded: {placeholder} ({exc})"
            return {"type": "paragraph", "paragraph": {"rich_text": build_plain_rich_text(message), "color": "default"}}
        caption_rich_text = build_plain_rich_text(caption)
        if kind == "image":
            return {"type": "image", "image": {"type": "file_upload", "file_upload": {"id": upload_id}, "caption": caption_rich_text}}
        if kind == "pdf":
            return {"type": "pdf", "pdf": {"type": "file_upload", "file_upload": {"id": upload_id}, "caption": caption_rich_text}}
        if kind == "video":
            return {"type": "video", "video": {"type": "file_upload", "file_upload": {"id": upload_id}, "caption": caption_rich_text}}
        return {"type": "file", "file": {"type": "file_upload", "file_upload": {"id": upload_id}, "caption": caption_rich_text}}

    def _derive_attachment_filename(self, normalized_path: str, caption: str) -> str:
        candidate = caption.strip()
        if candidate and "." in candidate:
            return candidate.replace("/", "_")
        return Path(normalized_path).name

    def _log(self, message: str) -> None:
        print(message, file=sys.stderr)


def normalize_parent_page_id(raw: str) -> str:
    match = UUID_IN_TEXT_RE.search(raw)
    if not match:
        return raw.strip()
    value = match.group(1).replace("-", "")
    return f"{value[0:8]}-{value[8:12]}-{value[12:16]}-{value[16:20]}-{value[20:32]}"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Migrate a Kibela export ZIP into Notion pages")
    parser.add_argument("--zip-path", required=True, type=Path, help="Path to the Kibela export ZIP")
    parser.add_argument(
        "--parent-page-id",
        required=True,
        help="Parent Notion page ID or URL under which folder pages and notes will be created",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=DEFAULT_STATE_FILE,
        help=f"Path to the JSON state file used for resume support (default: {DEFAULT_STATE_FILE})",
    )
    parser.add_argument(
        "--notion-token",
        default=os.environ.get("NOTION_TOKEN") or os.environ.get("NOTION_API_KEY"),
        help="Notion integration token. Defaults to NOTION_TOKEN or NOTION_API_KEY",
    )
    parser.add_argument("--dry-run", action="store_true", help="Parse the export and simulate Notion writes")
    parser.add_argument("--skip-comments", action="store_true", help="Do not append Kibela comments to the page")
    parser.add_argument("--limit", type=int, default=None, help="Only migrate the first N notes")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.zip_path.exists():
        parser.error(f"ZIP file does not exist: {args.zip_path}")
    if not args.dry_run and not args.notion_token:
        parser.error("A Notion token is required. Set --notion-token or NOTION_TOKEN.")
    export = KibelaExport(args.zip_path)
    state = StateStore.load(args.state_file)
    notion = NotionClient(token=args.notion_token or "dry-run-token", dry_run=args.dry_run)
    migrator = KibelaToNotionMigrator(
        export=export,
        notion=notion,
        state=state,
        parent_page_id=normalize_parent_page_id(args.parent_page_id),
        include_comments=not args.skip_comments,
    )
    failures = migrator.run(limit=args.limit)
    if failures:
        print(f"Migration finished with {failures} failed notes.", file=sys.stderr)
        return 1
    print("Migration finished successfully.", file=sys.stderr)
    return 0
