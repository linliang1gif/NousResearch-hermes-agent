from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from plugins.qishuian_assistant.indexer import KnowledgeIndexBuilder


def main() -> None:
    parser = argparse.ArgumentParser(description="Build Qishuian managed KB index.")
    parser.add_argument(
        "--kb-root",
        default=r"G:\知识库",
        help="Knowledge-base root containing the managed directory layout.",
    )
    args = parser.parse_args()

    summary = KnowledgeIndexBuilder(Path(args.kb_root)).build()
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
