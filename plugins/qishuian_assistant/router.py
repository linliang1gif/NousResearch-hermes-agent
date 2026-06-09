"""Lightweight message routing for the Qishuian WeCom assistant."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from plugins.qishuian_assistant.composer import KnowledgeAnswerComposer
from plugins.qishuian_assistant.config import QishuianSettingsError, load_settings
from plugins.qishuian_assistant.service import KnowledgeSearchService
from plugins.qishuian_assistant.tools import (
    extract_purchase_order_number,
    handle_qishuian_kb_search,
    handle_qishuian_purchase_order_query,
)

logger = logging.getLogger(__name__)

HELP_MESSAGES = {
    "提示语",
    "帮助",
    "help",
    "在吗",
    "你好",
    "您好",
    "hi",
    "hello",
}

KB_KEYWORDS = (
    "怎么",
    "如何",
    "流程",
    "操作",
    "说明",
    "教程",
    "步骤",
    "删除",
    "新增",
    "修改",
    "查询",
    "入库",
    "出库",
    "采购",
    "erp",
    "系统",
    "订单",
    "客户",
    "供应商",
    "库存",
)

HELP_REPLY = (
    "蓝点新生助手已在线。\n"
    "你可以这样问：\n"
    "1. POA20260428005订单重量是多少\n"
    "2. 采购入库怎么操作\n"
    "3. 删除怎么操作\n"
    "当前支持知识库问答和采购订单只读查询。"
)


def handle_wecom_fast_path(text: str, *, user_id: str | None = None) -> str | None:
    """Return a direct WeCom reply when a message can skip the LLM path."""
    message = str(text or "").strip()
    if not message:
        return None

    if _is_help_message(message):
        return HELP_REPLY

    order_number = extract_purchase_order_number(message)
    if order_number:
        raw = handle_qishuian_purchase_order_query(
            {
                "purchase_order_number": order_number,
                "query": message,
                "user_id": user_id or "",
            }
        )
        return _format_purchase_order_reply(raw)

    if _looks_like_purchase_order_query(message):
        return "未识别到采购订单号，请发送类似 POA20260428005订单重量是多少。"

    if _looks_like_kb_query(message):
        raw = handle_qishuian_kb_search(
            {
                "query": message,
                "user_id": user_id or "",
                "top_k": 3,
            }
        )
        return _format_kb_reply(raw, message)

    return None


def _is_help_message(message: str) -> bool:
    normalized = message.strip().lower()
    return normalized in {item.lower() for item in HELP_MESSAGES}


def _looks_like_kb_query(message: str) -> bool:
    normalized = message.strip().lower()
    if len(normalized) < 2:
        return False
    return any(keyword in normalized for keyword in KB_KEYWORDS)


def _looks_like_purchase_order_query(message: str) -> bool:
    normalized = message.strip().lower()
    if "订单" not in normalized:
        return False
    fields = ("重量", "状态", "供应商", "货主", "明细", "交期", "下单人")
    return any(field in normalized for field in fields)


def _load_tool_payload(raw: str) -> dict[str, Any]:
    try:
        payload = json.loads(raw)
    except Exception as exc:
        logger.warning("qishuian fast path returned invalid JSON: %s", exc)
        return {"error": "插件返回结果无法解析"}
    return payload if isinstance(payload, dict) else {"error": "插件返回结果格式异常"}


def _format_purchase_order_reply(raw: str) -> str:
    payload = _load_tool_payload(raw)
    if payload.get("error"):
        return _format_tool_error(str(payload["error"]))

    order_number = str(payload.get("purchase_order_number") or "").strip()
    order = payload.get("order") if isinstance(payload.get("order"), dict) else {}
    details = payload.get("details") if isinstance(payload.get("details"), list) else []

    lines = [
        f"采购订单：{order_number or _value(order, 'purchaseOrderNumber', '-')}",
        f"采购重量：{_value(order, 'purchaseWeight', '-')} KG",
        f"状态：{_first_value(order, ('status', 'statusKey'), '-')}",
        f"供应商：{_value(order, 'supplierName', '-')}",
        f"货主：{_value(order, 'shipperName', '-')}",
        f"下单人：{_value(order, 'submitterName', '-')}",
    ]

    if details:
        lines.append("")
        lines.append("明细：")
        for index, detail in enumerate(details[:10], start=1):
            if not isinstance(detail, dict):
                continue
            material = _join_values(
                detail.get("materiel"),
                detail.get("materielName"),
                fallback="-",
            )
            weight = _value(detail, "purchaseWeight", "-")
            delivery = _value(detail, "deliveryDate", "-")
            demand = _join_values(
                detail.get("demandNumber"),
                detail.get("taskNumber"),
                fallback="-",
            )
            lines.append(
                f"{index}. {material}，重量 {weight} KG，交期 {delivery}，需求/任务 {demand}"
            )
    else:
        lines.append("明细：暂无明细数据")

    warning = str(payload.get("detail_warning") or "").strip()
    if warning:
        lines.append(f"提示：{warning}")

    lines.append("数据来源：业务系统接口")
    return "\n".join(lines)


def _format_kb_reply(raw: str, query: str) -> str:
    payload = _load_tool_payload(raw)
    if payload.get("error"):
        return _format_tool_error(str(payload["error"]))

    results = payload.get("results") if isinstance(payload.get("results"), list) else []
    if not results:
        message = str(payload.get("message") or "").strip()
        return message or "知识库未找到明确依据。"

    selected_results = _select_kb_results_for_reply(results)
    result = selected_results[0]
    content = _compose_kb_answer(query, selected_results)
    if not content:
        content = _answer_text_from_kb_result(query, result)
    source = str(result.get("source") or "").strip()

    lines = ["知识库答案："]
    if content and _is_purchase_order_delete_query(query, content):
        lines.append("蓝点新生采购订单：草稿状态可以删除；已提交或进行中的单据通常走作废/废止。")
    if content:
        lines.append(content)
    if source:
        lines.append(f"来源：{source}")
    for image in _kb_result_images_from_results(selected_results):
        lines.append(f"MEDIA:{image}")
    return "\n".join(lines)


def _compose_kb_answer(query: str, results: list[dict[str, Any]]) -> str | None:
    try:
        settings = load_settings(require_kb=False)
        return KnowledgeAnswerComposer(settings).try_compose(
            query,
            [_composer_evidence_item(result) for result in results[:3]],
        )
    except QishuianSettingsError as exc:
        logger.warning("qishuian KB answer composition config unavailable: %s", exc)
    except Exception as exc:
        logger.warning("qishuian KB answer composition skipped: %s", exc)
    return None


def _composer_evidence_item(result: dict[str, Any]) -> dict[str, Any]:
    return {
        "title": result.get("title") or "",
        "content": result.get("content") or "",
        "source": result.get("source") or "",
        "images": _kb_result_images(result),
        "score": _result_score(result),
    }


def _kb_result_images(result: dict[str, Any]) -> list[str]:
    raw_images = result.get("images")
    if not isinstance(raw_images, list):
        return []
    images: list[str] = []
    for image in raw_images:
        path = str(image or "").strip()
        if not path or path in images:
            continue
        images.append(path)
        if len(images) >= 3:
            break
    return images


def _kb_result_images_from_results(results: list[dict[str, Any]]) -> list[str]:
    images: list[str] = []
    for result in results:
        for image in _kb_result_images(result):
            if image in images:
                continue
            images.append(image)
            if len(images) >= 3:
                return images
    return images


def _select_kb_results_for_reply(results: list[Any]) -> list[Any]:
    dict_results = [result for result in results[:3] if isinstance(result, dict)]
    if len(dict_results) <= 1:
        return dict_results

    top_score = _result_score(dict_results[0])
    next_score = _result_score(dict_results[1])
    if top_score >= 80 and top_score - next_score >= 20:
        return dict_results[:1]
    return dict_results


def _result_score(result: dict[str, Any]) -> float:
    try:
        return float(result.get("score") or 0)
    except (TypeError, ValueError):
        return 0.0


def _answer_text_from_kb_result(query: str, result: dict[str, Any]) -> str:
    content = _compact_text(str(result.get("content") or ""), 420, query=query)
    sentences = _split_sentences(content)
    action_terms = KnowledgeSearchService._important_action_terms(query)
    primary_action_terms = [term for term in action_terms if term != "操作"] or action_terms
    query_terms = KnowledgeSearchService._important_query_terms(query)
    preferred_action_terms = _preferred_action_terms(query, primary_action_terms)
    action_term_groups = [preferred_action_terms]
    if primary_action_terms != preferred_action_terms:
        action_term_groups.append(primary_action_terms)

    for current_action_terms in action_term_groups:
        if not current_action_terms:
            continue
        for index, sentence in enumerate(sentences):
            lowered = sentence.lower()
            if not any(term in lowered for term in current_action_terms):
                continue
            selected_sentences = [sentence]
            for next_sentence in sentences[index + 1 :]:
                next_lowered = next_sentence.lower()
                if _should_stop_kb_answer_sentence(query, next_sentence, current_action_terms):
                    break
                if not (
                    any(term in next_lowered for term in current_action_terms)
                    or any(term in next_lowered for term in query_terms)
                    or "采购订单" in next_sentence
                ):
                    break
                candidate = "".join(selected_sentences + [next_sentence])
                if len(candidate) > 420:
                    break
                selected_sentences.append(next_sentence)
            return _clean_kb_answer_text("".join(selected_sentences))
    return _clean_kb_answer_text(content)


def _preferred_action_terms(query: str, action_terms: list[str]) -> list[str]:
    lowered_query = str(query or "").lower()
    explicit_terms = [
        term
        for term in action_terms
        if term != "操作" and str(term or "").lower() in lowered_query
    ]
    return explicit_terms or action_terms


def _should_stop_kb_answer_sentence(
    query: str,
    sentence: str,
    action_terms: list[str],
) -> bool:
    text = str(sentence or "")
    lowered = text.lower()
    if any(term in lowered for term in action_terms):
        return False
    if any(term in action_terms for term in ("新增", "新建", "创建")):
        return any(marker in text for marker in ("编辑和作废", "作废", "废止", "导出"))
    return False


def _clean_kb_answer_text(text: str) -> str:
    cleaned = str(text or "").strip()
    cleaned = re.sub(r"^\s*\d+(?:\.\d+)*\.?\s*", "", cleaned)
    cleaned = re.sub(r"^\s*(?:操作|新增|查询|编辑|删除)\s+", "", cleaned)
    cleaned = re.sub(r"(?<!\d)\b\d+[)）]\s*", "", cleaned)
    return cleaned.strip()


def _split_sentences(text: str) -> list[str]:
    return [
        sentence.strip()
        for sentence in re.findall(r"[^。！？!?]+[。！？!?]?", str(text or ""))
        if sentence.strip()
    ]


def _is_purchase_order_delete_query(query: str, content: str) -> bool:
    text = f"{query} {content}"
    return "采购订单" in text and "删除" in query and ("作废" in text or "废止" in text)


def _format_tool_error(error: str) -> str:
    if "access denied" in error.lower():
        return "你当前没有蓝点新生助手权限，请联系管理员开通。"
    if "QISHUIAN_SYSTEM_API_BASE_URL" in error or "QISHUIAN_SYSTEM_API_TOKEN" in error:
        return "采购订单查询暂不可用：业务系统接口地址或 Token 未配置。"
    if "QISHUIAN_KB_INDEX_PATH" in error or "QISHUIAN_KB_ROOT" in error:
        return "知识库查询暂不可用：知识库路径未配置。"
    if "Knowledge index not found" in error:
        return "知识库查询暂不可用：知识库索引文件未找到，请先重建索引。"
    return f"查询失败：{error}"


def _value(mapping: dict[str, Any], key: str, fallback: str) -> str:
    value = mapping.get(key)
    if value is None or value == "":
        return fallback
    return str(value)


def _first_value(mapping: dict[str, Any], keys: tuple[str, ...], fallback: str) -> str:
    for key in keys:
        value = mapping.get(key)
        if value is not None and value != "":
            return str(value)
    return fallback


def _join_values(*values: Any, fallback: str) -> str:
    parts = [str(value).strip() for value in values if value is not None and str(value).strip()]
    return " ".join(parts) if parts else fallback


def _compact_text(text: str, limit: int, *, query: str = "") -> str:
    compacted = " ".join(str(text or "").split())
    if len(compacted) <= limit:
        return compacted

    match_index = _compact_match_index(query, compacted)
    if match_index < 0:
        return f"{compacted[:limit - 3]}..."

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


def _compact_match_index(query: str, content: str) -> int:
    lowered_content = content.lower()
    lowered_query = str(query or "").strip().lower()
    if not lowered_query:
        return -1

    for term in KnowledgeSearchService._important_action_terms(lowered_query):
        index = lowered_content.find(term)
        if index >= 0:
            return index
    for term in KnowledgeSearchService._important_query_terms(lowered_query):
        index = lowered_content.find(term)
        if index >= 0:
            return index
    direct_index = lowered_content.find(lowered_query)
    if direct_index >= 0:
        return direct_index
    return -1
