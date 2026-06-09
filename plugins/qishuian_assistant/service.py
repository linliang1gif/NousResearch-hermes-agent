"""Knowledge-base search service for the Qishuian assistant plugin."""

from __future__ import annotations

import hashlib
import json
import math
import os
import posixpath
import re
import time
import uuid
import zipfile
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET


class KnowledgeSearchError(RuntimeError):
    """Raised when the knowledge index cannot be loaded."""


@dataclass(frozen=True)
class KnowledgeSearchResult:
    title: str
    content: str
    source: str
    images: list[str]
    score: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


TEXT_SUFFIXES = {".md", ".txt", ".csv"}
OFFICE_SUFFIXES = {".docx", ".xlsx", ".pdf"}
_SECTION_CACHE: dict[tuple[str, tuple[str, ...]], list[dict[str, Any]]] = {}
DEFAULT_INDEX_VERSION = 2
DEFAULT_CANDIDATE_LIMIT = 200
DEFAULT_MIN_SCORE = 8.0
BM25_K1 = 1.5
BM25_B = 0.75
ENTITY_TERMS = (
    "反向开票申请单",
    "反向开票",
    "财务应付单",
    "开票申请单",
    "采购订单",
    "销售订单",
    "采购入库",
    "订单",
    "供应商",
    "客户",
    "库存",
    "物料",
    "采购",
    "系统",
    "erp",
)
ACTION_TERMS = (
    "删除",
    "新增",
    "修改",
    "查询",
    "审核",
    "提交",
    "作废",
    "撤销",
    "入库",
    "出库",
    "操作",
)
LOW_VALUE_TERMS = {"蓝点新生", "企税安", "启税安", "怎么", "如何", "请问", "一下"}
QUERY_FILLER_TERMS = LOW_VALUE_TERMS | {
    "操作",
    "流程",
    "步骤",
    "说明",
    "教程",
    "问题",
    "请",
    "吗",
    "呢",
    "的",
    "了",
}
QUERY_SYNONYMS = {
    "删除": ("作废", "废止"),
    "作废": ("废止",),
    "废止": ("作废",),
    "新增": ("新建", "创建"),
    "查询": ("查看", "检索"),
    "修改": ("编辑", "变更"),
    "审核": ("审批",),
}
PATH_HINTS = {
    "蓝点新生": ("蓝点", "蓝点新生"),
    "蓝点": ("蓝点", "蓝点新生"),
}


class KnowledgeSearchService:
    def __init__(
        self,
        kb_path: Path,
        image_dir: Path | None = None,
        extra_roots: list[Path] | tuple[Path, ...] = (),
    ):
        self.kb_path = Path(kb_path)
        self.image_dir = Path(image_dir) if image_dir else None
        self.extra_roots = tuple(Path(root) for root in extra_roots)
        self._index_cache: dict[str, Any] | None = None
        self._index_mtime_ns: int | None = None

    def search(self, query: str, top_k: int = 3) -> list[KnowledgeSearchResult]:
        cleaned_query = str(query or "").strip()
        if not cleaned_query:
            return []

        started = time.perf_counter()
        query_id = str(uuid.uuid4())
        index = self._load_index()
        parsed = self.query_parse(cleaned_query)
        candidate_ids, fallback_used = self._recall_candidates(parsed, index)
        chunks_by_id = index.get("chunks_by_id") or {}
        if not isinstance(chunks_by_id, dict):
            chunks_by_id = {}

        scored: list[dict[str, Any]] = []
        for chunk_id in candidate_ids:
            chunk = chunks_by_id.get(chunk_id)
            if not isinstance(chunk, dict):
                continue
            if not self._passes_entity_action_gate(parsed, chunk):
                continue
            score, breakdown = self._score_chunk(parsed, chunk, index)
            if score < self._min_score(index):
                continue
            summary, selected_sentences = self._summarize_chunk(parsed, chunk)
            scored.append(
                {
                    "chunk": chunk,
                    "score": score,
                    "score_breakdown": breakdown,
                    "summary": summary,
                    "selected_sentences": selected_sentences,
                }
            )

        scored.sort(
            key=lambda item: (
                item["score"],
                self._source_preference(str(item["chunk"].get("file_path") or "")),
            ),
            reverse=True,
        )

        results: list[KnowledgeSearchResult] = []
        for item in scored:
            chunk = item["chunk"]
            results.append(
                KnowledgeSearchResult(
                    title=str(chunk.get("title_path") or chunk.get("file_name") or ""),
                    content=str(item["summary"] or ""),
                    source=str(chunk.get("file_path") or chunk.get("source") or ""),
                    images=self._resolve_images(chunk.get("media_paths") or chunk.get("images") or []),
                    score=float(item["score"]),
                )
            )

        results = self._dedupe_results(results)[: self._coerce_top_k(top_k)]
        self._write_search_log(
            query_id=query_id,
            query=cleaned_query,
            parsed=parsed,
            candidate_count=len(candidate_ids),
            fallback_used=fallback_used,
            scored=scored[: self._coerce_top_k(top_k)],
            results=results,
            total_ms=round((time.perf_counter() - started) * 1000, 3),
        )
        return results

    def query_parse(self, query: str) -> dict[str, Any]:
        normalized = str(query or "").strip().lower()
        try:
            index = self._load_index()
        except KnowledgeSearchError:
            index = {}
        config = index.get("config") if isinstance(index.get("config"), dict) else {}
        single_char_terms = {
            str(term).lower()
            for term in config.get("single_char_terms", [])
            if str(term or "").strip()
        }
        synonyms = self._active_synonyms(index)

        entities: list[str] = []
        for term in sorted(ENTITY_TERMS, key=len, reverse=True):
            lowered = term.lower()
            if (
                lowered in normalized
                and lowered not in entities
                and not any(lowered in existing for existing in entities)
            ):
                entities.append(lowered)

        actions: list[str] = []
        expanded_synonyms: list[str] = []
        for term in sorted(ACTION_TERMS, key=len, reverse=True):
            lowered = term.lower()
            if lowered not in normalized:
                continue
            if lowered not in actions:
                actions.append(lowered)
            for synonym in synonyms.get(term, ()) + synonyms.get(lowered, ()):
                lowered_synonym = str(synonym).lower()
                if lowered_synonym and lowered_synonym not in expanded_synonyms:
                    expanded_synonyms.append(lowered_synonym)

        tokens: list[str] = []

        def add_token(value: str) -> None:
            token = str(value or "").strip().lower()
            if not token:
                return
            if len(token) < 2 and token not in single_char_terms:
                return
            if token in QUERY_FILLER_TERMS:
                return
            if token not in tokens:
                tokens.append(token)

        for phrase in self._specific_query_phrases(normalized):
            add_token(phrase)
        for term in entities + actions + expanded_synonyms:
            add_token(term)
        for term in self._query_terms(normalized):
            add_token(term)

        return {
            "query": str(query or "").strip(),
            "tokens": tokens,
            "entities": entities,
            "actions": actions,
            "expanded_synonyms": expanded_synonyms,
        }

    def _load_sections(self, query: str = "") -> list[dict[str, Any]]:
        index = self._load_index()
        sections: list[dict[str, Any]] = []
        for chunk in index.get("chunks", []):
            if not isinstance(chunk, dict):
                continue
            sections.append(
                {
                    "title": chunk.get("title_path") or chunk.get("file_name") or "",
                    "content": chunk.get("content") or "",
                    "source": chunk.get("file_path") or "",
                    "images": chunk.get("media_paths") or [],
                    "metadata": {
                        key: chunk.get(key)
                        for key in (
                            "file_name",
                            "file_path",
                            "file_type",
                            "department",
                            "category",
                            "version",
                            "authority_level",
                            "updated_at",
                            "content_hash",
                            "chunk_id",
                        )
                    },
                }
            )
        return sections

    def _load_index(self) -> dict[str, Any]:
        if not self.kb_path.exists():
            raise KnowledgeSearchError(f"Knowledge index not found: {self.kb_path}")
        if self.kb_path.is_dir():
            raise KnowledgeSearchError(
                "Knowledge directory scanning is disabled; build the offline index first"
            )

        try:
            mtime_ns = self.kb_path.stat().st_mtime_ns
        except OSError as exc:
            raise KnowledgeSearchError(
                f"Failed to stat knowledge index {self.kb_path}: {exc}"
            ) from exc

        if self._index_cache is not None and self._index_mtime_ns == mtime_ns:
            return self._index_cache

        try:
            raw = json.loads(self.kb_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise KnowledgeSearchError(
                f"Failed to load knowledge index {self.kb_path}: {exc}"
            ) from exc

        index = self._normalize_index(raw)
        self._index_cache = index
        self._index_mtime_ns = mtime_ns
        return index

    def _normalize_index(self, raw: Any) -> dict[str, Any]:
        if isinstance(raw, list):
            return self._legacy_sections_to_index(raw)
        if not isinstance(raw, dict):
            raise KnowledgeSearchError("Knowledge index must be a JSON object or list")

        chunks = [chunk for chunk in raw.get("chunks", []) if isinstance(chunk, dict)]
        if not chunks and isinstance(raw.get("sections"), list):
            return self._legacy_sections_to_index(raw["sections"])

        normalized_chunks: list[dict[str, Any]] = []
        for index, chunk in enumerate(chunks, start=1):
            normalized_chunks.append(self._normalize_chunk(chunk, index=index))

        inverted_index = raw.get("inverted_index")
        if not isinstance(inverted_index, dict) or not inverted_index:
            inverted_index = self._build_inverted_index(normalized_chunks)

        config = raw.get("config") if isinstance(raw.get("config"), dict) else {}
        avgdl = config.get("avgdl") or self._average_chunk_length(normalized_chunks)
        config = {
            "candidate_limit": int(config.get("candidate_limit") or DEFAULT_CANDIDATE_LIMIT),
            "min_score": float(config.get("min_score") or DEFAULT_MIN_SCORE),
            "avgdl": float(avgdl or 1),
            "chunk_count": int(config.get("chunk_count") or len(normalized_chunks)),
            "single_char_terms": list(config.get("single_char_terms") or []),
        }

        synonyms = raw.get("synonyms") if isinstance(raw.get("synonyms"), dict) else {}
        merged_synonyms = {
            key: list(value)
            for key, value in QUERY_SYNONYMS.items()
        }
        for key, value in synonyms.items():
            values = value if isinstance(value, list) else [value]
            merged_synonyms[str(key)] = [str(item) for item in values if str(item or "").strip()]

        chunks_by_id = {
            str(chunk.get("chunk_id")): chunk
            for chunk in normalized_chunks
            if chunk.get("chunk_id")
        }
        postings_by_term = self._posting_maps(inverted_index)
        return {
            "index_version": int(raw.get("index_version") or DEFAULT_INDEX_VERSION),
            "build_time": raw.get("build_time") or "",
            "docs": raw.get("docs") or [],
            "chunks": normalized_chunks,
            "chunks_by_id": chunks_by_id,
            "inverted_index": inverted_index,
            "postings_by_term": postings_by_term,
            "synonyms": merged_synonyms,
            "config": config,
        }

    def _legacy_sections_to_index(self, sections: list[Any]) -> dict[str, Any]:
        chunks: list[dict[str, Any]] = []
        docs_by_id: dict[str, dict[str, Any]] = {}
        for index, section in enumerate(sections, start=1):
            if not isinstance(section, dict):
                continue
            content = " ".join(str(section.get("content") or "").split())
            if not content:
                continue
            source = str(section.get("source") or section.get("path") or "")
            title = str(section.get("title") or Path(source).name or f"chunk-{index}")
            metadata = section.get("metadata") if isinstance(section.get("metadata"), dict) else {}
            file_path = str(metadata.get("file_path") or source)
            content_hash = str(metadata.get("content_hash") or self._hash_text(file_path + content))
            doc_id = str(metadata.get("doc_id") or self._hash_text(file_path or title)[:16])
            chunk_id = str(metadata.get("chunk_id") or f"{content_hash[:12]}-{index:04d}")
            text_for_terms = f"{title} {content}"
            chunk = {
                "chunk_id": chunk_id,
                "doc_id": doc_id,
                "file_name": str(metadata.get("file_name") or title),
                "file_path": file_path,
                "file_type": str(metadata.get("file_type") or Path(file_path).suffix.lower()),
                "department": str(metadata.get("department") or "未分类"),
                "category": str(metadata.get("category") or "未分类"),
                "version": str(metadata.get("version") or "unknown"),
                "title_path": title,
                "content": content,
                "keywords": self._terms_for_index(text_for_terms),
                "entities": self._entities_in_text(text_for_terms),
                "actions": self._actions_in_text(text_for_terms),
                "media_paths": list(section.get("images") or []),
                "page_no": None,
                "sheet_name": None,
                "authority_level": str(metadata.get("authority_level") or "internal"),
                "updated_at": str(metadata.get("updated_at") or ""),
                "content_hash": content_hash,
                "token_count": len(self._tokenize_for_index(content)),
            }
            chunks.append(chunk)
            docs_by_id.setdefault(
                doc_id,
                {
                    "doc_id": doc_id,
                    "file_name": chunk["file_name"],
                    "file_path": file_path,
                    "file_type": chunk["file_type"],
                    "department": chunk["department"],
                    "category": chunk["category"],
                    "version": chunk["version"],
                    "authority_level": chunk["authority_level"],
                    "updated_at": chunk["updated_at"],
                    "content_hash": content_hash,
                },
            )

        inverted_index = self._build_inverted_index(chunks)
        config = {
            "candidate_limit": DEFAULT_CANDIDATE_LIMIT,
            "min_score": DEFAULT_MIN_SCORE,
            "avgdl": self._average_chunk_length(chunks),
            "chunk_count": len(chunks),
            "single_char_terms": [],
        }
        return {
            "index_version": DEFAULT_INDEX_VERSION,
            "build_time": "",
            "docs": list(docs_by_id.values()),
            "chunks": chunks,
            "chunks_by_id": {str(chunk["chunk_id"]): chunk for chunk in chunks},
            "inverted_index": inverted_index,
            "postings_by_term": self._posting_maps(inverted_index),
            "synonyms": {key: list(value) for key, value in QUERY_SYNONYMS.items()},
            "config": config,
        }

    def _normalize_chunk(self, chunk: dict[str, Any], *, index: int) -> dict[str, Any]:
        content = " ".join(str(chunk.get("content") or "").split())
        file_path = str(chunk.get("file_path") or chunk.get("source") or "")
        file_name = str(chunk.get("file_name") or Path(file_path).name or chunk.get("title") or "")
        content_hash = str(chunk.get("content_hash") or self._hash_text(file_path + content))
        chunk_id = str(chunk.get("chunk_id") or f"{content_hash[:12]}-{index:04d}")
        title_path = str(chunk.get("title_path") or chunk.get("title") or file_name)
        keywords = chunk.get("keywords")
        entities = chunk.get("entities")
        actions = chunk.get("actions")
        return {
            **chunk,
            "chunk_id": chunk_id,
            "doc_id": str(chunk.get("doc_id") or self._hash_text(file_path or file_name)[:16]),
            "file_name": file_name,
            "file_path": file_path,
            "file_type": str(chunk.get("file_type") or Path(file_path).suffix.lower()),
            "department": str(chunk.get("department") or "未分类"),
            "category": str(chunk.get("category") or "未分类"),
            "version": str(chunk.get("version") or "unknown"),
            "title_path": title_path,
            "content": content,
            "keywords": [str(item) for item in keywords] if isinstance(keywords, list) else self._terms_for_index(f"{title_path} {content}"),
            "entities": [str(item) for item in entities] if isinstance(entities, list) else self._entities_in_text(f"{title_path} {content}"),
            "actions": [str(item) for item in actions] if isinstance(actions, list) else self._actions_in_text(f"{title_path} {content}"),
            "media_paths": list(chunk.get("media_paths") or chunk.get("images") or []),
            "page_no": chunk.get("page_no"),
            "sheet_name": chunk.get("sheet_name"),
            "authority_level": str(chunk.get("authority_level") or "internal"),
            "updated_at": str(chunk.get("updated_at") or ""),
            "content_hash": content_hash,
            "token_count": int(chunk.get("token_count") or len(self._tokenize_for_index(content)) or 1),
        }

    def _recall_candidates(
        self,
        parsed: dict[str, Any],
        index: dict[str, Any],
    ) -> tuple[list[str], bool]:
        postings_by_term = index.get("postings_by_term")
        if not isinstance(postings_by_term, dict):
            postings_by_term = {}
        config = index.get("config") if isinstance(index.get("config"), dict) else {}
        candidate_limit = int(config.get("candidate_limit") or DEFAULT_CANDIDATE_LIMIT)

        scores: Counter[str] = Counter()
        tokens = self._query_scoring_terms(parsed)
        for term in tokens:
            postings = postings_by_term.get(term)
            if not isinstance(postings, dict):
                continue
            weight = 3 if term in parsed.get("entities", []) else 1
            if term in parsed.get("actions", []) or term in parsed.get("expanded_synonyms", []):
                weight = max(weight, 2)
            for chunk_id, frequency in postings.items():
                try:
                    scores[str(chunk_id)] += weight * max(1, int(frequency))
                except Exception:
                    scores[str(chunk_id)] += weight

        if scores:
            return [chunk_id for chunk_id, _ in scores.most_common(candidate_limit)], False

        chunks = index.get("chunks") if isinstance(index.get("chunks"), list) else []
        fallback_scores: list[tuple[str, float]] = []
        for chunk in chunks:
            if not isinstance(chunk, dict) or not chunk.get("chunk_id"):
                continue
            legacy_score = self._score_section(
                str(parsed.get("query") or ""),
                {
                    "title": chunk.get("title_path") or chunk.get("file_name") or "",
                    "content": chunk.get("content") or "",
                },
            )
            if legacy_score > 2:
                fallback_scores.append((str(chunk["chunk_id"]), legacy_score))
        fallback_scores.sort(key=lambda item: item[1], reverse=True)
        if fallback_scores:
            return [chunk_id for chunk_id, _ in fallback_scores[:candidate_limit]], True
        return [], True

    def _score_chunk(
        self,
        parsed: dict[str, Any],
        chunk: dict[str, Any],
        index: dict[str, Any],
    ) -> tuple[float, dict[str, float]]:
        title = str(chunk.get("title_path") or chunk.get("file_name") or "").lower()
        filename = str(chunk.get("file_name") or "").lower()
        content = str(chunk.get("content") or "").lower()
        combined = f"{title} {content}"

        bm25_score = self._bm25_score(parsed, chunk, index)
        entity_hits = [term for term in parsed.get("entities", []) if term in combined]
        action_terms = list(parsed.get("actions", [])) + list(parsed.get("expanded_synonyms", []))
        action_hits = [term for term in action_terms if term in combined]

        title_score = sum(18.0 for term in entity_hits if term in title)
        title_score += sum(8.0 for term in action_hits if term in title)
        filename_score = sum(8.0 for term in entity_hits if term in filename)
        entity_score = sum(34.0 + min(len(term), 10) for term in entity_hits)
        action_score = sum(18.0 for term in action_hits)
        synonym_score = sum(16.0 for term in parsed.get("expanded_synonyms", []) if term in combined)
        authority_score = 1.0 if str(chunk.get("authority_level") or "") == "internal" else 0.0
        source_preference_score = float(self._source_preference(str(chunk.get("file_path") or "")) * 2)
        recency_score = self._recency_score(str(chunk.get("updated_at") or ""))

        same_sentence_score = 0.0
        if entity_hits and action_hits:
            for sentence in self._split_sentences(content):
                lowered = sentence.lower()
                if any(entity in lowered for entity in entity_hits) and any(
                    action in lowered for action in action_hits
                ):
                    same_sentence_score += 35.0
                    break
            if not same_sentence_score and any(entity in title for entity in entity_hits):
                same_sentence_score += 18.0

        action_only_penalty = -20.0 if action_hits and not entity_hits and parsed.get("entities") else 0.0
        missing_action_penalty = -25.0 if parsed.get("actions") and entity_hits and not action_hits else 0.0
        operation_step_score = 0.0
        if action_hits and (
            "点击" in content
            or "进入" in content
            or "按钮" in content
            or "步骤" in content
            or "操作" in content
        ):
            operation_step_score += 90.0

        overview_penalty = 0.0
        if parsed.get("actions") and action_hits and (
            "功能概述" in content
            and ("页签" in content or "显示所有" in content)
        ):
            overview_penalty = -140.0

        breakdown = {
            "bm25_score": round(bm25_score, 4),
            "title_score": round(title_score, 4),
            "filename_score": round(filename_score, 4),
            "entity_score": round(entity_score, 4),
            "action_score": round(action_score, 4),
            "synonym_score": round(synonym_score, 4),
            "authority_score": round(authority_score, 4),
            "source_preference_score": round(source_preference_score, 4),
            "recency_score": round(recency_score, 4),
            "same_sentence_score": round(same_sentence_score, 4),
            "operation_step_score": round(operation_step_score, 4),
            "overview_penalty": round(overview_penalty, 4),
            "action_only_penalty": round(action_only_penalty, 4),
            "missing_action_penalty": round(missing_action_penalty, 4),
        }
        total = sum(breakdown.values())
        return total, breakdown

    def _bm25_score(
        self,
        parsed: dict[str, Any],
        chunk: dict[str, Any],
        index: dict[str, Any],
    ) -> float:
        postings_by_term = index.get("postings_by_term")
        if not isinstance(postings_by_term, dict):
            postings_by_term = {}
        config = index.get("config") if isinstance(index.get("config"), dict) else {}
        chunk_count = max(1, int(config.get("chunk_count") or len(index.get("chunks") or []) or 1))
        avgdl = max(1.0, float(config.get("avgdl") or 1))
        doc_len = max(1.0, float(chunk.get("token_count") or len(self._tokenize_for_index(str(chunk.get("content") or ""))) or 1))
        chunk_id = str(chunk.get("chunk_id") or "")

        score = 0.0
        for term in self._query_scoring_terms(parsed):
            postings = postings_by_term.get(term)
            if not isinstance(postings, dict):
                continue
            try:
                tf = float(postings.get(chunk_id) or 0)
            except Exception:
                tf = 0.0
            if tf <= 0:
                continue
            df = max(1, len(postings))
            idf = math.log(1 + (chunk_count - df + 0.5) / (df + 0.5))
            numerator = tf * (BM25_K1 + 1)
            denominator = tf + BM25_K1 * (1 - BM25_B + BM25_B * doc_len / avgdl)
            score += idf * numerator / max(denominator, 0.0001)
        return score * 10.0

    def _summarize_chunk(
        self,
        parsed: dict[str, Any],
        chunk: dict[str, Any],
    ) -> tuple[str, list[str]]:
        content = " ".join(str(chunk.get("content") or "").split())
        if not content:
            return "", []

        sentences = self._split_sentences(content)
        entities = list(parsed.get("entities", []))
        actions = list(parsed.get("actions", [])) + list(parsed.get("expanded_synonyms", []))
        selected_indexes: list[int] = []

        def add_with_context(index: int) -> None:
            context_indexes = [index]
            for prior_index in (index - 2, index - 1):
                if prior_index < 0:
                    continue
                prior = sentences[prior_index]
                lowered_prior = prior.lower()
                if any(action in lowered_prior for action in actions):
                    context_indexes.insert(0, prior_index)
            if index + 1 < len(sentences) and self._sentence_has_relevant_context(
                sentences[index + 1],
                entities=entities,
                actions=actions,
            ):
                context_indexes.append(index + 1)
            for item in context_indexes:
                if item not in selected_indexes:
                    selected_indexes.append(item)

        for index, sentence in enumerate(sentences):
            lowered = sentence.lower()
            if entities and actions and any(entity in lowered for entity in entities) and any(
                action in lowered for action in actions
            ):
                add_with_context(index)
        if not selected_indexes:
            for index, sentence in enumerate(sentences):
                lowered = sentence.lower()
                if actions and any(action in lowered for action in actions):
                    add_with_context(index)
        if not selected_indexes:
            snippet = self._build_snippet(str(parsed.get("query") or ""), content, limit=500)
            return snippet, [snippet] if snippet else []

        selected_indexes.sort()
        selected = [sentences[index] for index in selected_indexes[:7]]
        text = "".join(selected).strip()
        if len(text) > 500:
            text = self._build_snippet(str(parsed.get("query") or ""), text, limit=500)
        return text, selected[:5]

    def _write_search_log(
        self,
        *,
        query_id: str,
        query: str,
        parsed: dict[str, Any],
        candidate_count: int,
        fallback_used: bool,
        scored: list[dict[str, Any]],
        results: list[KnowledgeSearchResult],
        total_ms: float,
    ) -> None:
        log_path = self.kb_path.parent / "search_logs.jsonl"
        detailed = str(os.getenv("DEBUG_KB_SEARCH") or "").lower() in {"1", "true", "yes", "on"}
        entry: dict[str, Any] = {
            "query_id": query_id,
            "query": query,
            "parsed_entities": parsed.get("entities", []),
            "parsed_actions": parsed.get("actions", []),
            "expanded_synonyms": parsed.get("expanded_synonyms", []),
            "candidate_count": candidate_count,
            "fallback_used": fallback_used,
            "top_results": [],
            "selected_sentences": [],
            "media_paths": [],
            "total_ms": total_ms,
        }
        for item in scored[:10]:
            chunk = item.get("chunk") if isinstance(item, dict) else {}
            if not isinstance(chunk, dict):
                continue
            result_entry: dict[str, Any] = {
                "chunk_id": chunk.get("chunk_id"),
                "file_name": chunk.get("file_name"),
                "file_path": chunk.get("file_path"),
                "score": round(float(item.get("score") or 0), 4),
            }
            if detailed:
                result_entry["score_breakdown"] = item.get("score_breakdown") or {}
            else:
                result_entry["score_breakdown"] = item.get("score_breakdown") or {}
            entry["top_results"].append(result_entry)
            for sentence in item.get("selected_sentences") or []:
                if sentence not in entry["selected_sentences"]:
                    entry["selected_sentences"].append(sentence)
            for media in chunk.get("media_paths") or []:
                media_text = str(media)
                if media_text and media_text not in entry["media_paths"]:
                    entry["media_paths"].append(media_text)
        if results and not entry["media_paths"]:
            entry["media_paths"] = [image for result in results for image in result.images]
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:
            return

    @classmethod
    def _build_inverted_index(cls, chunks: list[dict[str, Any]]) -> dict[str, list[list[Any]]]:
        postings: dict[str, dict[str, int]] = {}
        capped_terms = {term.lower() for term in ENTITY_TERMS + ACTION_TERMS}
        for values in QUERY_SYNONYMS.values():
            capped_terms.update(str(value).lower() for value in values)
        for chunk in chunks:
            chunk_id = str(chunk.get("chunk_id") or "")
            if not chunk_id:
                continue
            content = str(chunk.get("content") or "").lower()
            frequencies = Counter(cls._tokenize_for_index(content))
            for term in chunk.get("keywords") or []:
                term_text = str(term or "").lower()
                if not term_text:
                    continue
                content_count = content.count(term_text)
                if content_count:
                    frequencies[term_text] = max(frequencies.get(term_text, 0), content_count)
                elif term_text in capped_terms:
                    frequencies.setdefault(term_text, 1)
            for term, frequency in frequencies.items():
                if not term:
                    continue
                value = int(frequency)
                if term in capped_terms:
                    value = min(value, 2)
                postings.setdefault(term, {})[chunk_id] = value
        return {
            term: [[chunk_id, frequency] for chunk_id, frequency in chunk_postings.items()]
            for term, chunk_postings in postings.items()
        }

    @staticmethod
    def _posting_maps(inverted_index: dict[Any, Any]) -> dict[str, dict[str, int]]:
        postings_by_term: dict[str, dict[str, int]] = {}
        for raw_term, raw_postings in inverted_index.items():
            term = str(raw_term).lower()
            postings: dict[str, int] = {}
            if isinstance(raw_postings, dict):
                for chunk_id, frequency in raw_postings.items():
                    try:
                        postings[str(chunk_id)] = int(frequency)
                    except Exception:
                        postings[str(chunk_id)] = 1
            elif isinstance(raw_postings, list):
                for item in raw_postings:
                    if isinstance(item, (list, tuple)) and item:
                        chunk_id = str(item[0])
                        try:
                            postings[chunk_id] = int(item[1]) if len(item) > 1 else 1
                        except Exception:
                            postings[chunk_id] = 1
            if postings:
                postings_by_term[term] = postings
        return postings_by_term

    @classmethod
    def _terms_for_index(cls, text: str) -> list[str]:
        tokens = cls._tokenize_for_index(text)
        return list(dict.fromkeys(tokens))

    @staticmethod
    def _entities_in_text(text: str) -> list[str]:
        lowered = str(text or "").lower()
        entities: list[str] = []
        for term in sorted(ENTITY_TERMS, key=len, reverse=True):
            value = term.lower()
            if value in lowered and not any(value in existing for existing in entities):
                entities.append(value)
        return entities

    @staticmethod
    def _actions_in_text(text: str) -> list[str]:
        lowered = str(text or "").lower()
        return [
            term.lower()
            for term in sorted(ACTION_TERMS, key=len, reverse=True)
            if term.lower() in lowered
        ]

    @classmethod
    def _tokenize_for_index(cls, text: str) -> list[str]:
        normalized = str(text or "").lower()
        tokens: list[str] = []
        base_terms = {
            term.lower()
            for term in ENTITY_TERMS + ACTION_TERMS
        }
        known_terms = {
            term.lower()
            for term in ENTITY_TERMS + ACTION_TERMS
        }
        for values in QUERY_SYNONYMS.values():
            known_terms.update(str(value).lower() for value in values)
        added_synonyms: set[str] = set()

        def add(value: str) -> None:
            token = str(value or "").strip().lower()
            if len(token) < 2:
                return
            if token in QUERY_FILLER_TERMS:
                return
            tokens.append(token)

        for term in sorted(ENTITY_TERMS + ACTION_TERMS, key=len, reverse=True):
            lowered = term.lower()
            count = normalized.count(lowered)
            for _ in range(count):
                add(lowered)
            for synonym in QUERY_SYNONYMS.get(term, ()):
                lowered_synonym = synonym.lower()
                if lowered_synonym in base_terms or lowered_synonym in added_synonyms:
                    continue
                count = normalized.count(lowered_synonym)
                for _ in range(count):
                    add(lowered_synonym)
                if count:
                    added_synonyms.add(lowered_synonym)

        for part in re.split(r"[\s,，。！？?；;：:、/\\|()\[\]{}<>]+", normalized):
            part = part.strip()
            if len(part) < 2:
                continue
            if re.fullmatch(r"[a-z0-9_.-]+", part):
                add(part)
                continue
            max_size = min(8, len(part))
            for size in range(max_size, 1, -1):
                for start in range(0, len(part) - size + 1):
                    term = part[start : start + size]
                    if term in known_terms:
                        continue
                    add(term)
        return tokens

    @staticmethod
    def _average_chunk_length(chunks: list[dict[str, Any]]) -> float:
        if not chunks:
            return 1.0
        total = 0
        for chunk in chunks:
            try:
                total += int(chunk.get("token_count") or 0)
            except Exception:
                total += 0
        if total <= 0:
            total = sum(len(str(chunk.get("content") or "")) for chunk in chunks)
        return max(1.0, total / max(1, len(chunks)))

    @staticmethod
    def _hash_text(text: str) -> str:
        return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()

    @staticmethod
    def _active_synonyms(index: dict[str, Any]) -> dict[str, tuple[str, ...]]:
        raw = index.get("synonyms") if isinstance(index.get("synonyms"), dict) else {}
        merged: dict[str, list[str]] = {key: list(value) for key, value in QUERY_SYNONYMS.items()}
        for key, value in raw.items():
            values = value if isinstance(value, list) else [value]
            merged[str(key)] = [str(item) for item in values if str(item or "").strip()]
        return {key: tuple(values) for key, values in merged.items()}

    @staticmethod
    def _query_scoring_terms(parsed: dict[str, Any]) -> list[str]:
        terms: list[str] = []
        for value in (
            list(parsed.get("entities", []))
            + list(parsed.get("actions", []))
            + list(parsed.get("expanded_synonyms", []))
            + list(parsed.get("tokens", []))
        ):
            term = str(value or "").lower()
            if len(term) < 2 or term in QUERY_FILLER_TERMS:
                continue
            if term not in terms:
                terms.append(term)
        return terms

    @classmethod
    def _passes_entity_action_gate(
        cls,
        parsed: dict[str, Any],
        chunk: dict[str, Any],
    ) -> bool:
        entities = [str(term).lower() for term in parsed.get("entities", []) if str(term).strip()]
        if not entities:
            return True

        action_terms = cls._required_action_terms(parsed)
        if not action_terms:
            return True

        text = (
            f"{chunk.get('title_path') or chunk.get('file_name') or ''} "
            f"{chunk.get('content') or ''}"
        ).lower()
        return any(entity in text for entity in entities) and any(
            action in text for action in action_terms
        )

    @staticmethod
    def _required_action_terms(parsed: dict[str, Any]) -> list[str]:
        terms: list[str] = []
        for value in list(parsed.get("actions", [])) + list(parsed.get("expanded_synonyms", [])):
            term = str(value or "").lower().strip()
            if not term or term == "操作":
                continue
            if term not in terms:
                terms.append(term)
        return terms

    @staticmethod
    def _min_score(index: dict[str, Any]) -> float:
        config = index.get("config") if isinstance(index.get("config"), dict) else {}
        try:
            return float(config.get("min_score") or DEFAULT_MIN_SCORE)
        except Exception:
            return DEFAULT_MIN_SCORE

    @staticmethod
    def _recency_score(updated_at: str) -> float:
        match = re.search(r"^(20\d{2})", str(updated_at or ""))
        if not match:
            return 0.0
        year = int(match.group(1))
        return max(0.0, min(3.0, (year - 2020) * 0.5))

    @staticmethod
    def _split_sentences(content: str) -> list[str]:
        sentences = [
            sentence.strip()
            for sentence in re.findall(r"[^。！？!?]+[。！？!?]?", str(content or ""))
            if sentence.strip()
        ]
        return sentences or ([str(content or "").strip()] if str(content or "").strip() else [])

    @staticmethod
    def _sentence_has_relevant_context(
        sentence: str,
        *,
        entities: list[str],
        actions: list[str],
    ) -> bool:
        lowered = str(sentence or "").lower()
        if actions and any(action in lowered for action in actions):
            return True
        if entities and actions and any(entity in lowered for entity in entities) and any(
            word in lowered for word in ("点击", "进入", "填写", "保存", "按钮", "界面")
        ):
            return True
        return False

    def _load_directory_sections(
        self, root: Path, path_hints: tuple[str, ...] = ()
    ) -> list[dict[str, Any]]:
        sections: list[dict[str, Any]] = []
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            if path_hints and not self._path_matches_hints(root, path, path_hints):
                continue
            if self._should_skip_file(path):
                continue
            sections.extend(self._extract_file_sections(path))
        return sections

    @staticmethod
    def _path_filter_hints(query: str) -> tuple[str, ...]:
        normalized = str(query or "").lower()
        hints: list[str] = []
        for trigger, values in PATH_HINTS.items():
            if trigger.lower() not in normalized:
                continue
            for value in values:
                lowered = value.lower()
                if lowered not in hints:
                    hints.append(lowered)
        return tuple(hints)

    @staticmethod
    def _path_matches_hints(root: Path, path: Path, hints: tuple[str, ...]) -> bool:
        try:
            relative = str(path.relative_to(root))
        except ValueError:
            relative = str(path)
        lowered = relative.lower()
        return any(hint in lowered for hint in hints)

    @staticmethod
    def _should_skip_file(path: Path) -> bool:
        suffix = path.suffix.lower()
        if suffix in TEXT_SUFFIXES or suffix in OFFICE_SUFFIXES:
            return False
        return True

    def _extract_file_text(self, path: Path) -> str:
        suffix = path.suffix.lower()
        try:
            if suffix in TEXT_SUFFIXES:
                return self._read_text_file(path)
            if suffix == ".docx":
                return self._read_docx(path)
            if suffix == ".xlsx":
                return self._read_xlsx(path)
            if suffix == ".pdf":
                return path.name
        except Exception:
            return path.name
        return ""

    def _extract_file_sections(self, path: Path) -> list[dict[str, Any]]:
        suffix = path.suffix.lower()
        try:
            if suffix == ".docx":
                chunks = self._read_docx_chunks(path)
            elif suffix in TEXT_SUFFIXES:
                chunks = self._chunk_text(self._read_text_file(path))
            else:
                content = self._extract_file_text(path)
                chunks = self._chunk_text(content) if content else [path.name]
        except Exception:
            chunks = [path.name]

        sections: list[dict[str, Any]] = []
        for chunk in chunks:
            cleaned = " ".join(str(chunk or "").split())
            if not cleaned:
                continue
            sections.append(
                {
                    "title": path.name,
                    "content": cleaned,
                    "source": str(path),
                    "images": [],
                }
            )
        return sections

    @staticmethod
    def _read_text_file(path: Path) -> str:
        raw = path.read_bytes()
        if len(raw) > 1_000_000:
            raw = raw[:1_000_000]
        for encoding in ("utf-8", "utf-8-sig", "gb18030"):
            try:
                return raw.decode(encoding, errors="strict")
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", errors="replace")

    @staticmethod
    def _read_docx(path: Path) -> str:
        return " ".join(KnowledgeSearchService._read_docx_paragraphs(path))[:1_000_000]

    @staticmethod
    def _read_docx_paragraphs(path: Path) -> list[str]:
        return [
            str(item.get("text") or "")
            for item in KnowledgeSearchService._read_docx_paragraph_items(path)
            if str(item.get("text") or "").strip()
        ]

    @staticmethod
    def _read_docx_paragraph_items(path: Path) -> list[dict[str, Any]]:
        with zipfile.ZipFile(path) as archive:
            xml_text = archive.read("word/document.xml")
            relationships = KnowledgeSearchService._read_docx_relationships(archive)
        root = ET.fromstring(xml_text)
        paragraphs: list[dict[str, Any]] = []
        for paragraph in root.iter():
            if paragraph.tag.rsplit("}", 1)[-1] != "p":
                continue
            texts: list[str] = []
            images: list[str] = []
            for node in paragraph.iter():
                if node.tag.rsplit("}", 1)[-1] in {"t", "delText"} and node.text:
                    texts.append(node.text)
                for attr_name, attr_value in node.attrib.items():
                    if attr_name.rsplit("}", 1)[-1] != "embed":
                        continue
                    target = relationships.get(attr_value)
                    if target:
                        images.append(target)
            text = "".join(texts).strip()
            if text or images:
                paragraphs.append({"text": text, "images": images})
        return paragraphs

    @staticmethod
    def _read_docx_relationships(archive: zipfile.ZipFile) -> dict[str, str]:
        try:
            rels_xml = archive.read("word/_rels/document.xml.rels")
        except KeyError:
            return {}

        root = ET.fromstring(rels_xml)
        relationships: dict[str, str] = {}
        for rel in root.iter():
            if rel.tag.rsplit("}", 1)[-1] != "Relationship":
                continue
            rel_id = str(rel.attrib.get("Id") or "").strip()
            rel_type = str(rel.attrib.get("Type") or "")
            target = str(rel.attrib.get("Target") or "").strip()
            if not rel_id or not target or not rel_type.endswith("/image"):
                continue
            if target.startswith("/"):
                member = target.lstrip("/")
            else:
                member = posixpath.normpath(posixpath.join("word", target))
            relationships[rel_id] = member
        return relationships

    @classmethod
    def _read_docx_chunks(cls, path: Path) -> list[str]:
        paragraphs = [
            paragraph
            for paragraph in cls._read_docx_paragraphs(path)
            if not cls._should_skip_docx_paragraph(paragraph)
        ]
        return cls._chunk_paragraphs(paragraphs, limit=900)

    @staticmethod
    def _read_xlsx(path: Path) -> str:
        texts: list[str] = []
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
            if "xl/sharedStrings.xml" in names:
                root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
                for node in root.iter():
                    if node.tag.rsplit("}", 1)[-1] == "t" and node.text:
                        texts.append(node.text)
            worksheet_names = sorted(
                name for name in names if name.startswith("xl/worksheets/sheet")
            )
            for sheet_name in worksheet_names[:5]:
                root = ET.fromstring(archive.read(sheet_name))
                for node in root.iter():
                    if node.tag.rsplit("}", 1)[-1] in {"v", "t"} and node.text:
                        texts.append(node.text)
        return " ".join(texts)[:1_000_000]

    @classmethod
    def _chunk_text(cls, text: str, limit: int = 900) -> list[str]:
        compacted = " ".join(str(text or "").split())
        if not compacted:
            return []
        if len(compacted) <= limit:
            return [compacted]

        chunks: list[str] = []
        start = 0
        while start < len(compacted):
            end = min(len(compacted), start + limit)
            chunks.append(compacted[start:end].strip())
            start = end
        return chunks

    @classmethod
    def _chunk_paragraphs(cls, paragraphs: list[str], limit: int) -> list[str]:
        chunks: list[str] = []
        current: list[str] = []
        current_len = 0
        for paragraph in paragraphs:
            cleaned = " ".join(str(paragraph or "").split())
            if not cleaned:
                continue

            starts_new = cls._looks_like_heading(cleaned)
            if current and (starts_new or current_len + len(cleaned) + 1 > limit):
                chunks.append(" ".join(current))
                current = []
                current_len = 0

            if len(cleaned) > limit:
                chunks.extend(cls._chunk_text(cleaned, limit=limit))
                continue

            current.append(cleaned)
            current_len += len(cleaned) + 1

        if current:
            chunks.append(" ".join(current))
        return chunks

    @staticmethod
    def _should_skip_docx_paragraph(paragraph: str) -> bool:
        text = " ".join(str(paragraph or "").split())
        if text in {"目录", "目 录"}:
            return True
        return bool(
            re.match(r"^\d+(?:\.\d+)*\.?\s+.{1,80}\s+\d{1,4}$", text)
        )

    @staticmethod
    def _looks_like_heading(paragraph: str) -> bool:
        return bool(re.match(r"^\d+(?:\.\d+)*\.?\s+", paragraph.strip()))

    @staticmethod
    def _score_section(query: str, section: dict[str, Any]) -> float:
        title = str(section.get("title") or "")
        content = str(section.get("content") or "")
        score = 0.0
        if query in title:
            score += 100
        if query in content:
            score += 30
        for word in query:
            if word.isspace():
                continue
            if word in title:
                score += 2
            if word in content:
                score += 0.1
        score += KnowledgeSearchService._score_important_terms(query, title, content)
        return score

    @staticmethod
    def _score_important_terms(query: str, title: str, content: str) -> float:
        terms = KnowledgeSearchService._important_query_terms(query)
        if not terms:
            return 0.0

        score = 0.0
        content_hits = 0
        for term in terms:
            length_bonus = min(len(term), 10)
            if term in title.lower():
                score += 3 + length_bonus * 0.5
            if term in content.lower():
                score += 12 + min(len(term), 6)
                if len(term) >= 4:
                    score += 50 + length_bonus * 3
                content_hits += 1
        if content_hits >= 2:
            score += 20
        return score

    @staticmethod
    def _source_preference(source: str) -> int:
        normalized = str(source or "").replace("\\", "/").lower()
        if "/蓝点/" in normalized:
            return 2
        if "/rag demo/" in normalized:
            return 0
        return 1

    @staticmethod
    def _dedupe_results(
        results: list[KnowledgeSearchResult],
    ) -> list[KnowledgeSearchResult]:
        deduped: list[KnowledgeSearchResult] = []
        seen: set[tuple[str, str]] = set()
        for result in results:
            key = (
                " ".join(result.title.split()).lower(),
                " ".join(result.content.split()).lower(),
            )
            if key in seen:
                continue
            seen.add(key)
            deduped.append(result)
        return deduped

    @classmethod
    def _build_snippet(cls, query: str, content: str, limit: int) -> str:
        compacted = " ".join(str(content or "").split())
        focused = cls._action_sentence_snippet(query, compacted, limit)
        if focused:
            return focused
        if len(compacted) <= limit:
            return compacted

        match_index = cls._best_match_index(query, compacted)
        if match_index < 0:
            return compacted[:limit]

        start = max(0, match_index - limit // 3)
        end = min(len(compacted), start + limit)
        if end - start < limit:
            start = max(0, end - limit)

        snippet = compacted[start:end].strip()
        if start > 0:
            snippet = f"...{snippet}"
        if end < len(compacted):
            snippet = f"{snippet}..."
        return snippet

    @classmethod
    def _action_sentence_snippet(cls, query: str, content: str, limit: int) -> str:
        action_terms = cls._important_action_terms(query)
        if not action_terms:
            return ""

        sentences = [
            sentence.strip()
            for sentence in re.findall(r"[^。！？!?]+[。！？!?]?", content)
            if sentence.strip()
        ]
        if len(sentences) <= 1:
            return ""

        query_terms = cls._important_query_terms(query)
        for index, sentence in enumerate(sentences):
            lowered = sentence.lower()
            if not any(term in lowered for term in action_terms):
                continue

            selected = [sentence]
            for next_sentence in sentences[index + 1 :]:
                next_lowered = next_sentence.lower()
                if not any(term in next_lowered for term in action_terms):
                    break
                candidate = "".join(selected + [next_sentence])
                if len(candidate) > limit:
                    break
                selected.append(next_sentence)

            if len(selected) == 1:
                for next_sentence in sentences[index + 1 :]:
                    next_lowered = next_sentence.lower()
                    if not any(term in next_lowered for term in query_terms):
                        break
                    candidate = "".join(selected + [next_sentence])
                    if len(candidate) > limit:
                        break
                    selected.append(next_sentence)

            return "".join(selected).strip()
        return ""

    @classmethod
    def _best_match_index(cls, query: str, content: str) -> int:
        lowered_content = content.lower()
        lowered_query = str(query or "").strip().lower()
        if not lowered_query:
            return -1
        for term in cls._important_action_terms(lowered_query):
            index = lowered_content.find(term)
            if index >= 0:
                return index

        for term in cls._important_query_terms(lowered_query):
            index = lowered_content.find(term)
            if index >= 0:
                return index

        direct_index = lowered_content.find(lowered_query)
        if direct_index >= 0:
            return direct_index

        for term in cls._query_terms(lowered_query):
            if term in LOW_VALUE_TERMS:
                continue
            index = lowered_content.find(term)
            if index >= 0:
                return index
        return -1

    @staticmethod
    def _important_query_terms(query: str) -> list[str]:
        normalized = str(query or "").lower()
        terms: list[str] = []
        for phrase in KnowledgeSearchService._specific_query_phrases(normalized):
            if phrase not in terms:
                terms.append(phrase)
        for term in ENTITY_TERMS + ACTION_TERMS:
            lowered = term.lower()
            if lowered in normalized and lowered not in terms:
                terms.append(lowered)
                for synonym in QUERY_SYNONYMS.get(term, ()):
                    lowered_synonym = synonym.lower()
                    if lowered_synonym not in terms:
                        terms.append(lowered_synonym)
        terms.sort(key=len, reverse=True)
        return terms

    @staticmethod
    def _specific_query_phrases(query: str) -> list[str]:
        phrases: list[str] = []
        for part in re.split(r"[\s,，。！？?；;：:、/\\|()\[\]{}<>]+", query):
            cleaned = str(part or "").strip().lower()
            if not cleaned:
                continue
            for filler in sorted(QUERY_FILLER_TERMS | set(ACTION_TERMS), key=len, reverse=True):
                cleaned = cleaned.replace(filler.lower(), " ")
            for phrase in re.split(r"\s+", cleaned):
                phrase = phrase.strip()
                if len(phrase) >= 4 and phrase not in phrases:
                    phrases.append(phrase)
        return phrases

    @staticmethod
    def _important_action_terms(query: str) -> list[str]:
        normalized = str(query or "").lower()
        terms: list[str] = []
        for term in ACTION_TERMS:
            lowered = term.lower()
            if lowered not in normalized:
                continue
            if lowered not in terms:
                terms.append(lowered)
            for synonym in QUERY_SYNONYMS.get(term, ()):
                lowered_synonym = synonym.lower()
                if lowered_synonym not in terms:
                    terms.append(lowered_synonym)
        return terms

    @staticmethod
    def _query_terms(query: str) -> list[str]:
        terms: list[str] = []
        seen: set[str] = set()
        for part in re.split(r"[\s,，。！？?；;：:、/\\|()\[\]{}<>]+", query):
            if len(part) < 2:
                continue
            max_size = min(8, len(part))
            for size in range(max_size, 1, -1):
                for start in range(0, len(part) - size + 1):
                    term = part[start : start + size]
                    if term in seen:
                        continue
                    seen.add(term)
                    terms.append(term)
        return terms

    def _resolve_images(self, images: list[Any]) -> list[str]:
        resolved: list[str] = []
        for image in images:
            name = str(image or "").strip()
            if not name:
                continue
            direct_path = Path(name)
            if direct_path.is_absolute():
                resolved.append(name)
                continue
            if not self.image_dir:
                continue
            path = self.image_dir / name
            if path.exists():
                resolved.append(str(path))
                continue
            base = path.with_suffix("")
            for suffix in (".png", ".jpeg", ".jpg"):
                alternative = base.with_suffix(suffix)
                if alternative.exists():
                    resolved.append(str(alternative))
                    break
        return resolved

    @staticmethod
    def _coerce_top_k(raw: Any) -> int:
        try:
            value = int(raw)
        except Exception:
            value = 3
        return max(1, min(10, value))
