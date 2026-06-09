"""Configuration for the Qishuian assistant plugin."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


class QishuianSettingsError(RuntimeError):
    """Raised when required plugin configuration is missing or invalid."""


@dataclass(frozen=True)
class QishuianSettings:
    kb_index_path: Path
    kb_root: Path | None = None
    kb_image_dir: Path | None = None
    extra_roots: tuple[Path, ...] = ()
    allowed_users: frozenset[str] = frozenset()
    system_api_base_url: str = ""
    system_api_token: str = ""
    kb_llm_rewrite_enabled: bool = True
    kb_llm_timeout_seconds: float = 6.0
    kb_llm_max_tokens: int = 600
    kb_llm_model: str = ""


def _split_csv(raw: str | None) -> frozenset[str]:
    if not raw:
        return frozenset()
    return frozenset(item.strip() for item in raw.split(",") if item.strip())


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _coerce_kb_root(raw: str) -> Path:
    """Repair the known G: knowledge-base path if a console mangles Chinese text."""
    cleaned = str(raw or "").strip()
    if "?" in cleaned and cleaned[:2].lower() == "g:":
        known_root = Path("G:/\u77e5\u8bc6\u5e93")
        if known_root.exists():
            return known_root
    return Path(cleaned)


def load_settings(require_kb: bool = True) -> QishuianSettings:
    configured_index = os.getenv("QISHUIAN_KB_INDEX_PATH", "").strip()
    kb_root_raw = os.getenv("QISHUIAN_KB_ROOT", "").strip()
    kb_root = _coerce_kb_root(kb_root_raw) if kb_root_raw else None
    kb_index = configured_index
    if not kb_index and kb_root:
        kb_index = str(kb_root / "99_索引配置" / "qishuian_kb_index.json")
    if require_kb and not kb_index:
        raise QishuianSettingsError(
            "QISHUIAN_KB_INDEX_PATH or QISHUIAN_KB_ROOT is required for qishuian_assistant"
        )

    image_dir = os.getenv("QISHUIAN_KB_IMAGE_DIR", "").strip()
    interface_docs_dir = os.getenv("QISHUIAN_INTERFACE_DOCS_DIR", "").strip()
    return QishuianSettings(
        kb_index_path=Path(kb_index) if kb_index else Path(),
        kb_root=kb_root,
        kb_image_dir=Path(image_dir) if image_dir else None,
        extra_roots=(Path(interface_docs_dir),) if interface_docs_dir else (),
        allowed_users=_split_csv(os.getenv("QISHUIAN_ALLOWED_USERS")),
        system_api_base_url=os.getenv("QISHUIAN_SYSTEM_API_BASE_URL", "").strip(),
        system_api_token=os.getenv("QISHUIAN_SYSTEM_API_TOKEN", "").strip(),
        kb_llm_rewrite_enabled=_env_bool("QISHUIAN_KB_LLM_REWRITE_ENABLED", True),
        kb_llm_timeout_seconds=_env_float("QISHUIAN_KB_LLM_TIMEOUT_SECONDS", 6.0),
        kb_llm_max_tokens=_env_int("QISHUIAN_KB_LLM_MAX_TOKENS", 600),
        kb_llm_model=os.getenv("QISHUIAN_KB_LLM_MODEL", "").strip(),
    )
