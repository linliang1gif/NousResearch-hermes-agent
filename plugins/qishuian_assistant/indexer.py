"""Offline knowledge-index builder for the Qishuian assistant."""

from __future__ import annotations

import csv
import hashlib
import json
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from PyPDF2 import PdfReader
except Exception:  # pragma: no cover - optional dependency guard
    PdfReader = None  # type: ignore[assignment]

from plugins.qishuian_assistant.service import KnowledgeSearchService

FORMAL_DIR = "00_正式知识库_可检索"
PENDING_DIR = "01_待整理资料_不检索"
MEDIA_DIR = "02_媒体素材_不直接检索"
ARCHIVE_DIR = "03_压缩包归档_不直接检索"
HISTORY_DIR = "04_历史归档_默认不检索"
CONFIG_DIR = "99_索引配置"
INDEX_FILE = "qishuian_kb_index.json"
DOCS_FILE = "qishuian_kb_docs.json"
CHUNKS_FILE = "qishuian_kb_chunks.json"
INVERTED_INDEX_FILE = "qishuian_kb_inverted_index.json"
SYNONYMS_FILE = "qishuian_kb_synonyms.json"
CONFIG_FILE = "qishuian_kb_config.json"
MEDIA_INDEX_FILE = "qishuian_media_index.json"
MANIFEST_FILE = "qishuian_kb_manifest.json"

MANAGED_DIRS = (
    FORMAL_DIR,
    PENDING_DIR,
    MEDIA_DIR,
    ARCHIVE_DIR,
    HISTORY_DIR,
    CONFIG_DIR,
)

ALLOWED_SUFFIXES = {".docx", ".pdf", ".xlsx", ".csv", ".md", ".txt"}
DENIED_SUFFIXES = {
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".bmp",
    ".mp4",
    ".mov",
    ".avi",
    ".mkv",
    ".zip",
    ".rar",
    ".7z",
    ".exe",
    ".dll",
    ".tmp",
    ".bak",
}


class KnowledgeIndexBuilder:
    def __init__(self, kb_root: Path):
        self.kb_root = Path(kb_root)
        self.formal_root = self.kb_root / FORMAL_DIR
        self.media_root = self.kb_root / MEDIA_DIR
        self.config_root = self.kb_root / CONFIG_DIR
        self.index_path = self.config_root / INDEX_FILE
        self.manifest_path = self.config_root / MANIFEST_FILE

    def ensure_layout(self) -> None:
        for name in MANAGED_DIRS:
            (self.kb_root / name).mkdir(parents=True, exist_ok=True)

    def build(self) -> dict[str, int | str]:
        self.ensure_layout()
        existing_by_file = self._load_existing_sections_by_file()
        chunks: list[dict[str, Any]] = []
        skipped = 0
        indexed_files = 0
        reused_files = 0

        if self.formal_root.exists():
            for path in sorted(self.formal_root.rglob("*")):
                if not path.is_file():
                    continue
                suffix = path.suffix.lower()
                if suffix not in ALLOWED_SUFFIXES or suffix in DENIED_SUFFIXES:
                    skipped += 1
                    continue
                content_hash = self._content_hash(path)
                file_chunks = self._reuse_existing_sections(
                    path,
                    content_hash,
                    existing_by_file,
                )
                if file_chunks:
                    reused_files += 1
                else:
                    file_chunks = self._index_file(path, content_hash=content_hash)
                    if file_chunks:
                        indexed_files += 1
                if not file_chunks:
                    skipped += 1
                    continue
                chunks.extend(file_chunks)

        docs = self._build_docs(chunks)
        inverted_index = KnowledgeSearchService._build_inverted_index(chunks)
        config = self._build_config(chunks)
        synonyms = {
            key: list(value)
            for key, value in KnowledgeSearchService._active_synonyms({}).items()
        }
        media_index = self._build_media_index(chunks)
        build_time = datetime.now(timezone.utc).isoformat()
        payload = {
            "index_version": 2,
            "build_time": build_time,
            "docs": docs,
            "chunks": chunks,
            "inverted_index": inverted_index,
            "synonyms": synonyms,
            "config": config,
        }
        self.index_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self._write_json(DOCS_FILE, docs)
        self._write_json(CHUNKS_FILE, chunks)
        self._write_json(INVERTED_INDEX_FILE, inverted_index)
        self._write_json(SYNONYMS_FILE, synonyms)
        self._write_json(CONFIG_FILE, config)
        self._write_json(MEDIA_INDEX_FILE, media_index)
        summary: dict[str, int | str] = {
            "index_version": 2,
            "indexed_files": indexed_files,
            "reused_files": reused_files,
            "indexed_chunks": len(chunks),
            "skipped_files": skipped,
            "index_path": str(self.index_path),
            "first_chunk_id": str(chunks[0]["chunk_id"]) if chunks else "",
        }
        self.manifest_path.write_text(
            json.dumps(
                {
                    **summary,
                    "formal_root": str(self.formal_root),
                    "updated_at": build_time,
                    "allowed_suffixes": sorted(ALLOWED_SUFFIXES),
                    "denied_suffixes": sorted(DENIED_SUFFIXES),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        return summary

    def _load_existing_sections_by_file(self) -> dict[str, list[dict[str, Any]]]:
        if not self.index_path.exists():
            return {}
        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        if isinstance(raw, dict):
            raw_sections = raw.get("chunks")
        else:
            raw_sections = raw
        if not isinstance(raw_sections, list):
            return {}
        grouped: dict[str, list[dict[str, Any]]] = {}
        for section in raw_sections:
            if not isinstance(section, dict):
                continue
            metadata = section.get("metadata")
            if not isinstance(metadata, dict):
                metadata = section
            file_path = str(
                metadata.get("file_path")
                or section.get("file_path")
                or section.get("source")
                or ""
            )
            if not file_path:
                continue
            grouped.setdefault(file_path, []).append(section)
        return grouped

    def _reuse_existing_sections(
        self,
        path: Path,
        content_hash: str,
        existing_by_file: dict[str, list[dict[str, Any]]],
    ) -> list[dict[str, Any]]:
        existing = existing_by_file.get(str(path))
        if not existing:
            return []
        reused: list[dict[str, Any]] = []
        for section in existing:
            metadata = section.get("metadata")
            if not isinstance(metadata, dict):
                metadata = section
            if metadata.get("content_hash") != content_hash:
                return []
            if path.suffix.lower() == ".docx" and metadata.get("docx_media_index_version") != "1":
                return []
            reused.append(self._normalize_existing_chunk(section, path=path))
        return reused

    def _index_file(
        self,
        path: Path,
        *,
        content_hash: str | None = None,
    ) -> list[dict[str, Any]]:
        content_hash = content_hash or self._content_hash(path)
        chunks = self._extract_chunk_items(path, content_hash=content_hash)
        sections: list[dict[str, Any]] = []
        for index, chunk in enumerate(chunks, start=1):
            cleaned = " ".join(str(chunk.get("content") or "").split())
            if not cleaned:
                continue
            chunk_id = f"{content_hash[:12]}-{index:04d}"
            metadata = self._metadata(path, content_hash, chunk_id)
            doc_id = self._doc_id(content_hash)
            title_path = self._title_path(path)
            text_for_terms = f"{title_path} {cleaned}"
            item = {
                "chunk_id": chunk_id,
                "doc_id": doc_id,
                "file_name": metadata["file_name"],
                "file_path": metadata["file_path"],
                "file_type": metadata["file_type"],
                "department": metadata["department"],
                "category": metadata["category"],
                "version": metadata["version"],
                "title_path": title_path,
                "content": cleaned,
                "keywords": KnowledgeSearchService._terms_for_index(text_for_terms),
                "entities": KnowledgeSearchService._entities_in_text(text_for_terms),
                "actions": KnowledgeSearchService._actions_in_text(text_for_terms),
                "media_paths": chunk.get("images") or [],
                "page_no": None,
                "sheet_name": None,
                "authority_level": metadata["authority_level"],
                "updated_at": metadata["updated_at"],
                "content_hash": metadata["content_hash"],
                "token_count": len(KnowledgeSearchService._tokenize_for_index(cleaned)),
                "metadata": {**metadata, "doc_id": doc_id},
            }
            sections.append(item)
        return sections

    def _write_json(self, filename: str, payload: Any) -> None:
        (self.config_root / filename).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    @staticmethod
    def _doc_id(content_hash: str) -> str:
        return content_hash[:16]

    def _title_path(self, path: Path) -> str:
        try:
            return str(path.relative_to(self.formal_root))
        except ValueError:
            return path.name

    def _build_docs(self, chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        docs: dict[str, dict[str, Any]] = {}
        for chunk in chunks:
            doc_id = str(chunk.get("doc_id") or "")
            if not doc_id:
                continue
            docs.setdefault(
                doc_id,
                {
                    "doc_id": doc_id,
                    "file_name": chunk.get("file_name"),
                    "file_path": chunk.get("file_path"),
                    "file_type": chunk.get("file_type"),
                    "department": chunk.get("department"),
                    "category": chunk.get("category"),
                    "version": chunk.get("version"),
                    "authority_level": chunk.get("authority_level"),
                    "updated_at": chunk.get("updated_at"),
                    "content_hash": chunk.get("content_hash"),
                },
            )
        return list(docs.values())

    @staticmethod
    def _build_config(chunks: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "candidate_limit": 200,
            "top_k_default": 3,
            "top_k_max": 10,
            "min_score": 8.0,
            "avgdl": KnowledgeSearchService._average_chunk_length(chunks),
            "chunk_count": len(chunks),
            "single_char_terms": [],
            "allowed_suffixes": sorted(ALLOWED_SUFFIXES),
            "denied_suffixes": sorted(DENIED_SUFFIXES),
        }

    def _build_media_index(self, chunks: list[dict[str, Any]]) -> dict[str, Any]:
        media: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for chunk in chunks:
            chunk_id = str(chunk.get("chunk_id") or "")
            doc_id = str(chunk.get("doc_id") or "")
            nearby_text = self._media_nearby_text(str(chunk.get("content") or ""))
            tags = list(
                dict.fromkeys(
                    [
                        str(item)
                        for item in (chunk.get("entities") or []) + (chunk.get("actions") or [])
                        if str(item or "").strip()
                    ]
                )
            )
            for media_path in chunk.get("media_paths") or []:
                file_path = str(media_path or "").strip()
                if not file_path:
                    continue
                key = (chunk_id, file_path)
                if key in seen:
                    continue
                seen.add(key)
                media.append(
                    {
                        "media_id": hashlib.sha256(
                            f"{chunk_id}|{file_path}".encode("utf-8")
                        ).hexdigest()[:16],
                        "media_type": "image",
                        "file_path": file_path,
                        "source_doc_id": doc_id,
                        "source_chunk_id": chunk_id,
                        "nearby_text": nearby_text,
                        "caption": nearby_text,
                        "ocr_text": "",
                        "tags": tags,
                    }
                )
        return {
            "index_version": 1,
            "build_time": datetime.now(timezone.utc).isoformat(),
            "media": media,
        }

    @staticmethod
    def _media_nearby_text(content: str) -> str:
        compacted = " ".join(str(content or "").split())
        return compacted[:300]

    def _normalize_existing_chunk(
        self,
        section: dict[str, Any],
        *,
        path: Path,
    ) -> dict[str, Any]:
        if "chunk_id" in section and "file_path" in section and "media_paths" in section:
            chunk = dict(section)
            metadata = chunk.get("metadata")
            if not isinstance(metadata, dict):
                metadata = self._metadata(
                    path,
                    str(chunk.get("content_hash") or self._content_hash(path)),
                    str(chunk.get("chunk_id") or ""),
                )
            chunk["metadata"] = metadata
            if not chunk.get("token_count"):
                chunk["token_count"] = len(
                    KnowledgeSearchService._tokenize_for_index(
                        str(chunk.get("content") or "")
                    )
                )
            return chunk

        metadata = section.get("metadata")
        if not isinstance(metadata, dict):
            metadata = self._metadata(
                path,
                str(section.get("content_hash") or self._content_hash(path)),
                str(section.get("chunk_id") or ""),
            )
        content = " ".join(str(section.get("content") or "").split())
        chunk_id = str(metadata.get("chunk_id") or section.get("chunk_id") or "")
        content_hash = str(metadata.get("content_hash") or self._content_hash(path))
        if not chunk_id:
            chunk_id = f"{content_hash[:12]}-0001"
        doc_id = str(metadata.get("doc_id") or self._doc_id(content_hash))
        title_path = self._title_path(path)
        text_for_terms = f"{title_path} {content}"
        return {
            "chunk_id": chunk_id,
            "doc_id": doc_id,
            "file_name": str(metadata.get("file_name") or path.name),
            "file_path": str(metadata.get("file_path") or path),
            "file_type": str(metadata.get("file_type") or path.suffix.lower()),
            "department": str(metadata.get("department") or "未分类"),
            "category": str(metadata.get("category") or "未分类"),
            "version": str(metadata.get("version") or "unknown"),
            "title_path": title_path,
            "content": content,
            "keywords": KnowledgeSearchService._terms_for_index(text_for_terms),
            "entities": KnowledgeSearchService._entities_in_text(text_for_terms),
            "actions": KnowledgeSearchService._actions_in_text(text_for_terms),
            "media_paths": list(section.get("images") or []),
            "page_no": None,
            "sheet_name": None,
            "authority_level": str(metadata.get("authority_level") or "internal"),
            "updated_at": str(metadata.get("updated_at") or ""),
            "content_hash": content_hash,
            "token_count": len(KnowledgeSearchService._tokenize_for_index(content)),
            "metadata": {**metadata, "doc_id": doc_id},
        }

    def _extract_chunk_items(
        self,
        path: Path,
        *,
        content_hash: str,
    ) -> list[dict[str, Any]]:
        if path.suffix.lower() == ".docx":
            return self._extract_docx_chunk_items(path, content_hash=content_hash)
        return [{"content": chunk, "images": []} for chunk in self._extract_chunks(path)]

    def _extract_docx_chunk_items(
        self,
        path: Path,
        *,
        content_hash: str,
    ) -> list[dict[str, Any]]:
        media_by_member = self._extract_docx_media(path, content_hash=content_hash)
        paragraph_items = [
            item
            for item in KnowledgeSearchService._read_docx_paragraph_items(path)
            if item.get("images")
            or not KnowledgeSearchService._should_skip_docx_paragraph(
                str(item.get("text") or "")
            )
        ]

        chunks: list[dict[str, Any]] = []
        current_text: list[str] = []
        current_images: list[str] = []
        current_len = 0

        def flush() -> None:
            nonlocal current_text, current_images, current_len
            if current_text:
                chunks.append(
                    {
                        "content": " ".join(current_text),
                        "images": list(dict.fromkeys(current_images)),
                    }
                )
            elif current_images and chunks:
                prior_images = chunks[-1].setdefault("images", [])
                prior_images.extend(
                    image for image in current_images if image not in prior_images
                )
            current_text = []
            current_images = []
            current_len = 0

        for item in paragraph_items:
            text = " ".join(str(item.get("text") or "").split())
            images = [
                media_by_member[member]
                for member in item.get("images") or []
                if member in media_by_member
            ]

            if not text:
                if chunks and not current_text:
                    prior_images = chunks[-1].setdefault("images", [])
                    prior_images.extend(
                        image for image in images if image not in prior_images
                    )
                else:
                    current_images.extend(image for image in images if image not in current_images)
                continue

            starts_new = KnowledgeSearchService._looks_like_heading(text)
            if current_text and (starts_new or current_len + len(text) + 1 > 900):
                flush()

            if len(text) > 900:
                for piece in KnowledgeSearchService._chunk_text(text, limit=900):
                    chunks.append({"content": piece, "images": []})
                if images:
                    chunks[-1]["images"] = list(dict.fromkeys(images))
                continue

            current_text.append(text)
            current_images.extend(image for image in images if image not in current_images)
            current_len += len(text) + 1

        flush()
        return chunks

    def _extract_docx_media(self, path: Path, *, content_hash: str) -> dict[str, str]:
        output_dir = self.media_root / "docx_images" / content_hash[:12]
        extracted: dict[str, str] = {}
        try:
            with zipfile.ZipFile(path) as archive:
                members = {
                    name
                    for name in archive.namelist()
                    if name.startswith("word/media/") and not name.endswith("/")
                }
                for member in members:
                    filename = Path(member).name
                    output_dir.mkdir(parents=True, exist_ok=True)
                    output_path = output_dir / filename
                    if not output_path.exists():
                        output_path.write_bytes(archive.read(member))
                    extracted[member] = str(output_path)
        except Exception:
            return {}
        return extracted

    def _extract_chunks(self, path: Path) -> list[str]:
        suffix = path.suffix.lower()
        if suffix == ".docx":
            return KnowledgeSearchService._read_docx_chunks(path)
        if suffix == ".xlsx":
            return KnowledgeSearchService._chunk_text(
                KnowledgeSearchService._read_xlsx(path)
            )
        if suffix in {".md", ".txt"}:
            return KnowledgeSearchService._chunk_text(
                KnowledgeSearchService._read_text_file(path)
            )
        if suffix == ".csv":
            return KnowledgeSearchService._chunk_text(self._read_csv(path))
        if suffix == ".pdf":
            return KnowledgeSearchService._chunk_text(self._read_pdf(path))
        return []

    @staticmethod
    def _read_csv(path: Path) -> str:
        raw = path.read_bytes()
        for encoding in ("utf-8", "utf-8-sig", "gb18030"):
            try:
                text = raw.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        else:
            text = raw.decode("utf-8", errors="replace")
        rows: list[str] = []
        for row in csv.reader(text.splitlines()):
            rows.append(" ".join(cell.strip() for cell in row if cell.strip()))
        return " ".join(rows)

    @staticmethod
    def _read_pdf(path: Path) -> str:
        if PdfReader is None:
            return ""
        reader = PdfReader(str(path))
        texts: list[str] = []
        for page in reader.pages[:200]:
            try:
                text = page.extract_text() or ""
            except Exception:
                text = ""
            if text:
                texts.append(text)
        return " ".join(texts)

    def _metadata(self, path: Path, content_hash: str, chunk_id: str) -> dict[str, str]:
        try:
            relative = path.relative_to(self.formal_root)
        except ValueError:
            relative = path.name
        parts = relative.parts if isinstance(relative, Path) else (str(relative),)
        department = parts[0] if len(parts) >= 3 else "未分类"
        category = parts[1] if len(parts) >= 3 else (parts[0] if len(parts) >= 2 else "未分类")
        return {
            "file_name": path.name,
            "file_path": str(path),
            "file_type": path.suffix.lower(),
            "department": department,
            "category": category,
            "version": self._version_from_name(path.name),
            "authority_level": "internal",
            "docx_media_index_version": "1" if path.suffix.lower() == ".docx" else "",
            "updated_at": datetime.fromtimestamp(
                path.stat().st_mtime,
                tz=timezone.utc,
            ).isoformat(),
            "content_hash": content_hash,
            "chunk_id": chunk_id,
        }

    @staticmethod
    def _version_from_name(name: str) -> str:
        match = re.search(r"(?i)(?<![a-z0-9])v\d+(?:\.\d+)*", name)
        return match.group(0) if match else "unknown"

    @staticmethod
    def _content_hash(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
