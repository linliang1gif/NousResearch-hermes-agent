"""LLM answer composition for Qishuian knowledge-base replies."""

from __future__ import annotations

import json
import logging
from typing import Any

from plugins.qishuian_assistant.config import QishuianSettings

logger = logging.getLogger(__name__)

call_llm = None


class KnowledgeAnswerComposer:
    """Rewrite retrieved KB snippets into a concise answer body."""

    def __init__(self, settings: QishuianSettings):
        self.settings = settings

    def try_compose(self, query: str, results: list[dict[str, Any]]) -> str | None:
        if not self.settings.kb_llm_rewrite_enabled or not results:
            return None

        evidence = [_compact_evidence_item(item) for item in results[:3]]
        evidence = [item for item in evidence if item.get("content")]
        if not evidence:
            return None

        try:
            llm_call, extractor = _auxiliary_llm_helpers()
            response = llm_call(
                task="qishuian_kb_answer_rewrite",
                model=self.settings.kb_llm_model or None,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "你是蓝点新生企业微信助手的知识库答案编排器。"
                            "只能依据给定证据回答，不得编造。"
                            "操作类问题整理成3到5步；普通问题用简短自然语言回答。"
                            "证据不足时只回答：知识库未找到明确依据。"
                            "不要输出来源行，不要输出MEDIA标记。"
                        ),
                    },
                    {
                        "role": "user",
                        "content": json.dumps(
                            {
                                "query": query,
                                "evidence": evidence,
                            },
                            ensure_ascii=False,
                        ),
                    },
                ],
                temperature=0.2,
                max_tokens=self.settings.kb_llm_max_tokens,
                timeout=self.settings.kb_llm_timeout_seconds,
            )
            content = extractor(response).strip()
        except Exception as exc:
            logger.warning("qishuian KB answer composition failed: %s", exc)
            return None

        content = _clean_model_answer(content)
        if not content:
            logger.warning("qishuian KB answer composition returned empty content")
            return None
        if "MEDIA:" in content.upper():
            logger.warning("qishuian KB answer composition returned MEDIA marker")
            return None
        return content


def _auxiliary_llm_helpers():
    global call_llm
    if call_llm is None:
        from agent.auxiliary_client import call_llm as loaded_call_llm

        call_llm = loaded_call_llm
    from agent.auxiliary_client import extract_content_or_reasoning

    return call_llm, extract_content_or_reasoning


def _compact_evidence_item(item: dict[str, Any]) -> dict[str, Any]:
    images = item.get("images") if isinstance(item.get("images"), list) else []
    return {
        "title": str(item.get("title") or "")[:120],
        "content": _compact_text(str(item.get("content") or ""), 900),
        "source": str(item.get("source") or "")[:260],
        "images": [str(image) for image in images[:3] if str(image or "").strip()],
        "score": _safe_score(item.get("score")),
    }


def _compact_text(text: str, limit: int) -> str:
    compacted = " ".join(str(text or "").split())
    if len(compacted) <= limit:
        return compacted
    return f"{compacted[: limit - 3]}..."


def _safe_score(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _clean_model_answer(content: str) -> str:
    lines: list[str] = []
    for line in str(content or "").splitlines():
        stripped = line.strip()
        if not stripped:
            if lines and lines[-1]:
                lines.append("")
            continue
        if stripped.startswith("来源：") or stripped.lower().startswith("source:"):
            continue
        lines.append(stripped)
    return "\n".join(lines).strip()
