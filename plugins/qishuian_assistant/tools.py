"""Agent-facing tools for the Qishuian assistant plugin."""

from __future__ import annotations

import logging
import re
from typing import Any

from plugins.qishuian_assistant.business_api import (
    BusinessSystemAPIError,
    BusinessSystemClient,
    BusinessSystemNotConfigured,
    BusinessSystemNotFound,
    PurchaseOrderQueryResult,
)
from plugins.qishuian_assistant.config import QishuianSettingsError, load_settings
from plugins.qishuian_assistant.permissions import PermissionPolicy
from plugins.qishuian_assistant.service import (
    KnowledgeSearchError,
    KnowledgeSearchService,
)
from tools.registry import tool_error, tool_result

logger = logging.getLogger(__name__)

PURCHASE_ORDER_PATTERN = re.compile(r"(?<![A-Z0-9])POA\d{8,}(?![A-Z0-9])", re.IGNORECASE)


QISHUIAN_KB_SEARCH_SCHEMA: dict[str, Any] = {
    "name": "qishuian_kb_search",
    "description": (
        "Search the 蓝点新生/企税安 internal knowledge base. Use this for "
        "questions about company process, ERP operation guides, policies, "
        "and internal system documentation. Returns snippets and source paths."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "The employee's question or search keywords.",
            },
            "user_id": {
                "type": "string",
                "description": (
                    "Enterprise WeChat/Hermes user id for plugin-level access "
                    "checks. Prefixes like wecom:user: are accepted."
                ),
            },
            "top_k": {
                "type": "integer",
                "description": "Maximum number of search results to return.",
                "minimum": 1,
                "maximum": 10,
            },
        },
        "required": ["query"],
        "additionalProperties": False,
    },
}


QISHUIAN_PURCHASE_ORDER_QUERY_SCHEMA: dict[str, Any] = {
    "name": "qishuian_purchase_order_query",
    "description": (
        "Query the read-only business system for a 蓝点新生/企税安 purchase "
        "order by number. Use this when an employee asks for POA order "
        "weight, purchase order status, supplier, shipper, or line details."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "purchase_order_number": {
                "type": "string",
                "description": "Purchase order number, for example POA20260428005.",
            },
            "query": {
                "type": "string",
                "description": (
                    "Original employee message. The tool can extract a POA "
                    "purchase order number from Chinese text."
                ),
            },
            "user_id": {
                "type": "string",
                "description": (
                    "Enterprise WeChat/Hermes user id for plugin-level access "
                    "checks. Prefixes like wecom:user: are accepted."
                ),
            },
        },
        "additionalProperties": False,
    },
}


def check_qishuian_kb_available() -> bool:
    try:
        settings = load_settings()
    except QishuianSettingsError:
        return False
    return settings.kb_index_path.exists()


def check_qishuian_purchase_order_available() -> bool:
    try:
        settings = load_settings()
    except QishuianSettingsError:
        return False
    return bool(settings.system_api_base_url and settings.system_api_token)


def extract_purchase_order_number(*values: str | None) -> str:
    for value in values:
        match = PURCHASE_ORDER_PATTERN.search(str(value or ""))
        if match:
            return match.group(0).upper()
    return ""


def handle_qishuian_kb_search(args: dict, **kw) -> str:
    query = str(args.get("query") or "").strip()
    if not query:
        return tool_error("query is required")

    try:
        settings = load_settings(require_kb=False)
        policy = PermissionPolicy(settings.allowed_users)
        user_id = args.get("user_id") or kw.get("user_id") or kw.get("sender_id")
        if not policy.is_allowed(str(user_id or "")):
            logger.info("qishuian_assistant access denied", extra={"user_id": user_id})
            return tool_error("Qishuian assistant access denied for this user")

        service = KnowledgeSearchService(
            kb_path=settings.kb_index_path,
            image_dir=settings.kb_image_dir,
            extra_roots=settings.extra_roots,
        )
        results = service.search(query, top_k=args.get("top_k", 3))
    except (QishuianSettingsError, KnowledgeSearchError) as exc:
        logger.warning("qishuian_assistant search unavailable: %s", exc)
        return tool_error(str(exc))
    except Exception as exc:
        logger.exception("qishuian_assistant search failed")
        return tool_error(f"Qishuian knowledge search failed: {type(exc).__name__}")

    payload: dict[str, Any] = {
        "success": True,
        "query": query,
        "results": [item.to_dict() for item in results],
    }
    if not results:
        payload["message"] = "知识库未找到明确依据。"
    return tool_result(payload)


def handle_qishuian_purchase_order_query(args: dict, **kw) -> str:
    order_number = extract_purchase_order_number(
        args.get("purchase_order_number"),
        args.get("query"),
    )
    if not order_number:
        return tool_error(
            "未识别到采购订单号，请发送类似 POA20260428005订单重量是多少。"
        )

    try:
        settings = load_settings(require_kb=False)
        policy = PermissionPolicy(settings.allowed_users)
        user_id = args.get("user_id") or kw.get("user_id") or kw.get("sender_id")
        if not policy.is_allowed(str(user_id or "")):
            logger.info(
                "qishuian_assistant purchase order access denied",
                extra={"user_id": user_id, "purchase_order_number": order_number},
            )
            return tool_error("Qishuian assistant access denied for this user")

        client = BusinessSystemClient(
            base_url=settings.system_api_base_url,
            token=settings.system_api_token,
        )
        result = client.query_purchase_order(order_number)
    except (QishuianSettingsError, BusinessSystemNotConfigured) as exc:
        logger.warning("qishuian_assistant business API unavailable: %s", exc)
        return tool_error(str(exc))
    except BusinessSystemNotFound as exc:
        logger.info(
            "qishuian_assistant purchase order not found",
            extra={"purchase_order_number": order_number},
        )
        return tool_error(str(exc))
    except BusinessSystemAPIError as exc:
        logger.warning(
            "qishuian_assistant purchase order query failed: %s",
            exc,
            extra={"purchase_order_number": order_number},
        )
        return tool_error(f"业务系统查询失败: {exc}")
    except Exception as exc:
        logger.exception(
            "qishuian_assistant purchase order query crashed",
            extra={"purchase_order_number": order_number},
        )
        return tool_error(f"业务系统查询异常: {type(exc).__name__}")

    payload = _purchase_order_payload(order_number, result)
    return tool_result(payload)


def _purchase_order_payload(
    purchase_order_number: str,
    result: PurchaseOrderQueryResult,
) -> dict[str, Any]:
    order = result.order
    payload: dict[str, Any] = {
        "success": True,
        "purchase_order_number": purchase_order_number,
        "order": _summarize_order(order),
        "details": result.details,
        "source": "business_system:/purchaseOrder/info",
        "detail_source": "business_system:/purchaseOrder/billDetail/page",
    }
    if result.detail_error:
        payload["detail_warning"] = result.detail_error
    if not result.details and not result.detail_error:
        payload["detail_warning"] = "业务系统未返回采购订单明细。"
    return payload


def _summarize_order(order: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "id",
        "purchaseOrderNumber",
        "purchaseWeight",
        "status",
        "statusKey",
        "supplierName",
        "shipperName",
        "submitterName",
        "submitDate",
        "totalPrice",
        "rmbTotalPrice",
        "reallyPoundFlag",
        "purchaserName",
        "purchasingAgentName",
    )
    return {key: order.get(key) for key in keys if key in order}
