"""Qishuian assistant plugin for Hermes.

Phase 1 exposes the company knowledge-base search as a Hermes tool. WeCom
message delivery stays in the existing gateway adapters; this plugin owns only
the business assistant boundary.
"""

from __future__ import annotations

from plugins.qishuian_assistant.tools import (
    QISHUIAN_KB_SEARCH_SCHEMA,
    QISHUIAN_PURCHASE_ORDER_QUERY_SCHEMA,
    check_qishuian_kb_available,
    check_qishuian_purchase_order_available,
    handle_qishuian_kb_search,
    handle_qishuian_purchase_order_query,
)


def register(ctx) -> None:
    ctx.register_tool(
        name="qishuian_kb_search",
        toolset="qishuian_assistant",
        schema=QISHUIAN_KB_SEARCH_SCHEMA,
        handler=handle_qishuian_kb_search,
        check_fn=check_qishuian_kb_available,
        requires_env=["QISHUIAN_KB_INDEX_PATH or QISHUIAN_KB_ROOT"],
        description=(
            "Search the 蓝点新生/企税安 internal knowledge base and return "
            "matched snippets with source paths."
        ),
        emoji="🔎",
    )
    ctx.register_tool(
        name="qishuian_purchase_order_query",
        toolset="qishuian_assistant",
        schema=QISHUIAN_PURCHASE_ORDER_QUERY_SCHEMA,
        handler=handle_qishuian_purchase_order_query,
        check_fn=check_qishuian_purchase_order_available,
        requires_env=[
            "QISHUIAN_SYSTEM_API_BASE_URL",
            "QISHUIAN_SYSTEM_API_TOKEN",
        ],
        description=(
            "Query the read-only business system for purchase order weight, "
            "status, supplier, shipper, and line details."
        ),
        emoji="📦",
    )
