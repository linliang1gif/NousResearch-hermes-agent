"""Read-only business-system API boundary for the Qishuian assistant."""

from __future__ import annotations

from typing import Any
from dataclasses import dataclass

import httpx


class BusinessSystemNotConfigured(RuntimeError):
    """Raised when a later-phase business API call is attempted without config."""


class BusinessSystemAPIError(RuntimeError):
    """Raised when the upstream business system returns an unusable response."""


class BusinessSystemNotFound(BusinessSystemAPIError):
    """Raised when the requested business object is not found."""


@dataclass(frozen=True)
class PurchaseOrderQueryResult:
    order: dict[str, Any]
    details: list[dict[str, Any]]
    detail_error: str | None = None


@dataclass(frozen=True)
class BusinessSystemClient:
    base_url: str = ""
    token: str = ""
    timeout: float = 10.0
    transport: httpx.BaseTransport | None = None

    def ensure_configured(self) -> None:
        if not self.base_url:
            raise BusinessSystemNotConfigured(
                "QISHUIAN_SYSTEM_API_BASE_URL is not configured"
            )
        if not self.token:
            raise BusinessSystemNotConfigured(
                "QISHUIAN_SYSTEM_API_TOKEN is not configured"
            )

    def query_purchase_order(self, purchase_order_number: str) -> PurchaseOrderQueryResult:
        self.ensure_configured()
        order_number = str(purchase_order_number or "").strip().upper()
        if not order_number:
            raise BusinessSystemAPIError("purchase_order_number is required")

        with self._client() as client:
            order_payload = self._post_json(
                client,
                "purchaseOrder/info",
                {"purchaseOrderNumber": order_number},
            )
            order = self._extract_order(order_payload, order_number)

            detail_error: str | None = None
            details: list[dict[str, Any]] = []
            try:
                detail_payload = self._post_json(
                    client,
                    "purchaseOrder/billDetail/page",
                    {
                        "purchaseOrderNumber": order_number,
                        "pageSize": 50,
                        "pageNum": 1,
                    },
                )
                details = self._extract_details(detail_payload)
            except BusinessSystemAPIError as exc:
                detail_error = f"业务系统明细查询失败: {exc}"
                details = self._extract_embedded_order_details(order)
                if details:
                    detail_error = f"{detail_error}；已使用主表 orderDetails 兜底。"

            if not details:
                details = self._extract_embedded_order_details(order)
            self._fill_missing_purchase_weight(order, details)

        return PurchaseOrderQueryResult(
            order=order,
            details=details,
            detail_error=detail_error,
        )

    def _client(self) -> httpx.Client:
        base_url = self.base_url.rstrip("/") + "/"
        return httpx.Client(
            base_url=base_url,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            },
            timeout=self.timeout,
            transport=self.transport,
        )

    def _post_json(
        self,
        client: httpx.Client,
        path: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        try:
            response = client.post(path, json=payload)
            response.raise_for_status()
            data = response.json()
        except httpx.HTTPStatusError as exc:
            raise BusinessSystemAPIError(
                f"HTTP {exc.response.status_code} from {path}"
            ) from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise BusinessSystemAPIError(f"{type(exc).__name__}: {exc}") from exc

        if not isinstance(data, dict):
            raise BusinessSystemAPIError("response JSON is not an object")

        code = data.get("code")
        if code not in (None, 0, "0", 200, "200"):
            message = data.get("message") or data.get("msg") or "unknown error"
            raise BusinessSystemAPIError(f"code={code}, message={message}")
        return data

    def _extract_order(
        self,
        payload: dict[str, Any],
        purchase_order_number: str,
    ) -> dict[str, Any]:
        data = payload.get("data")
        if not isinstance(data, dict) or not data:
            raise BusinessSystemNotFound(f"未找到采购订单 {purchase_order_number}")
        return dict(data)

    def _extract_details(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        data = payload.get("data")
        if not isinstance(data, dict):
            return []
        raw_items = data.get("list")
        if not isinstance(raw_items, list):
            return []

        details: list[dict[str, Any]] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            materiel_info = item.get("materielInfo")
            if not isinstance(materiel_info, dict):
                materiel_info = {}
            details.append(self._summarize_detail(item, materiel_info))
        return details

    def _extract_embedded_order_details(self, order: dict[str, Any]) -> list[dict[str, Any]]:
        raw_items = order.get("orderDetails")
        if not isinstance(raw_items, list):
            return []

        details: list[dict[str, Any]] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            materiel_info = item.get("materielInfo")
            if not isinstance(materiel_info, dict):
                materiel_info = {}
            details.append(self._summarize_detail(item, materiel_info))
        return details

    @staticmethod
    def _summarize_detail(
        item: dict[str, Any],
        materiel_info: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "purchaseOrderDetailNumber": item.get("purchaseOrderDetailNumber"),
            "purchaseWeight": (
                item.get("purchaseWeight")
                or item.get("orderWeight")
                or item.get("settlementWeightKg")
                or item.get("settlementWeight")
                or item.get("basicWeight")
            ),
            "materiel": (
                item.get("materiel")
                or item.get("material")
                or materiel_info.get("materiel")
                or materiel_info.get("material")
            ),
            "materielName": (
                item.get("materielName")
                or item.get("materialName")
                or item.get("materialTypeName")
                or materiel_info.get("materielName")
                or materiel_info.get("materialName")
                or materiel_info.get("materialTypeName")
            ),
            "materielProperty": (
                item.get("materielProperty")
                or item.get("materialProperty")
                or materiel_info.get("materielProperty")
                or materiel_info.get("materialProperty")
            ),
            "deliveryDate": item.get("deliveryDate") or item.get("purchaseDate"),
            "demandNumber": item.get("demandNumber"),
            "taskNumber": item.get("taskNumber"),
        }

    @classmethod
    def _fill_missing_purchase_weight(
        cls,
        order: dict[str, Any],
        details: list[dict[str, Any]],
    ) -> None:
        if order.get("purchaseWeight") not in (None, ""):
            return
        total = 0.0
        has_weight = False
        for detail in details:
            number = cls._coerce_number(detail.get("purchaseWeight"))
            if number is None:
                continue
            total += number
            has_weight = True
        if has_weight:
            order["purchaseWeight"] = round(total, 6)

    @staticmethod
    def _coerce_number(value: Any) -> float | None:
        if value in (None, ""):
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
