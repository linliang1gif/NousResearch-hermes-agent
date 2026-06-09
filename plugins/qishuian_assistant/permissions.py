"""Plugin-level access checks for Qishuian assistant tools."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable


def normalize_user_id(value: str) -> str:
    cleaned = str(value or "").strip()
    cleaned = re.sub(r"^wecom:", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^user:", "", cleaned, flags=re.IGNORECASE)
    return cleaned


@dataclass(frozen=True)
class PermissionPolicy:
    allowed_users: frozenset[str]

    def __init__(self, allowed_users: Iterable[str] = ()):
        object.__setattr__(
            self,
            "allowed_users",
            frozenset(normalize_user_id(user) for user in allowed_users if user),
        )

    def is_allowed(self, user_id: str | None) -> bool:
        if not self.allowed_users:
            return True
        normalized = normalize_user_id(user_id or "")
        return normalized in self.allowed_users
