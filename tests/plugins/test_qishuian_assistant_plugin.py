import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from xml.sax.saxutils import escape

import httpx
import pytest


@pytest.fixture(autouse=True)
def _disable_kb_llm_rewrite_by_default(monkeypatch):
    monkeypatch.setenv("QISHUIAN_KB_LLM_REWRITE_ENABLED", "false")


def _write_kb(path: Path) -> None:
    path.write_text(
        json.dumps(
            [
                {
                    "title": "订单查询流程",
                    "content": "员工可以在 ERP 系统中按客户名称查询订单状态。",
                    "source": "01_系统操作手册/订单查询.md",
                    "images": ["order.png"],
                },
                {
                    "title": "采购入库说明",
                    "content": "采购入库需要先核对供应商和数量。",
                    "source": "02_业务流程/采购入库.md",
                },
                {
                    "title": "企业微信使用规范",
                    "content": "企业微信问题需要先确认用户权限。",
                    "source": "03_安全规范/企业微信.md",
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _write_docx(path: Path, paragraphs: list[str]) -> None:
    body = "".join(
        f"<w:p><w:r><w:t>{escape(paragraph)}</w:t></w:r></w:p>"
        for paragraph in paragraphs
    )
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body}</w:body>"
        "</w:document>"
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("word/document.xml", document)


def _write_docx_with_image(path: Path, paragraphs: list[str]) -> None:
    body_parts: list[str] = []
    for paragraph in paragraphs:
        if paragraph == "__IMAGE__":
            body_parts.append(
                '<w:p><w:r><w:drawing><wp:inline>'
                '<a:graphic><a:graphicData>'
                '<pic:pic><pic:blipFill><a:blip r:embed="rId1"/>'
                "</pic:blipFill></pic:pic>"
                "</a:graphicData></a:graphic>"
                "</wp:inline></w:drawing></w:r></w:p>"
            )
            continue
        body_parts.append(f"<w:p><w:r><w:t>{escape(paragraph)}</w:t></w:r></w:p>")
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
        'xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">'
        f"<w:body>{''.join(body_parts)}</w:body>"
        "</w:document>"
    )
    relationships = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
        'Target="media/image1.png"/>'
        "</Relationships>"
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("word/document.xml", document)
        archive.writestr("word/_rels/document.xml.rels", relationships)
        archive.writestr("word/media/image1.png", b"png")


def test_knowledge_search_ranks_matches_and_resolves_images(tmp_path):
    from plugins.qishuian_assistant.service import KnowledgeSearchService

    kb_path = tmp_path / "qishuian_kb.json"
    image_dir = tmp_path / "media"
    image_dir.mkdir()
    (image_dir / "order.png").write_bytes(b"png")
    _write_kb(kb_path)

    service = KnowledgeSearchService(kb_path=kb_path, image_dir=image_dir)

    results = service.search("订单查询", top_k=2)

    assert [item.title for item in results] == ["订单查询流程"]
    assert results[0].source == "01_系统操作手册/订单查询.md"
    assert results[0].images == [str(image_dir / "order.png")]
    assert "ERP 系统" in results[0].content
    assert results[0].score > 0


def test_knowledge_search_returns_empty_for_unrelated_query(tmp_path):
    from plugins.qishuian_assistant.service import KnowledgeSearchService

    kb_path = tmp_path / "qishuian_kb.json"
    _write_kb(kb_path)

    service = KnowledgeSearchService(kb_path=kb_path, image_dir=tmp_path)

    assert service.search("完全无关的问题", top_k=3) == []


def test_knowledge_search_rejects_runtime_directory_scan(tmp_path):
    from plugins.qishuian_assistant.service import (
        KnowledgeSearchError,
        KnowledgeSearchService,
    )

    kb_root = tmp_path / "知识库"
    kb_root.mkdir()
    (kb_root / "蓝点新生操作手册.md").write_text(
        "采购订单草稿状态可以删除。",
        encoding="utf-8",
    )

    service = KnowledgeSearchService(kb_path=kb_root)

    with pytest.raises(KnowledgeSearchError, match="directory scanning is disabled"):
        service.search("采购订单怎么删除", top_k=3)


def test_knowledge_search_returns_snippet_around_match(tmp_path):
    from plugins.qishuian_assistant.service import KnowledgeSearchService

    kb_path = tmp_path / "qishuian_kb.json"
    kb_path.write_text(
        json.dumps(
            [
                {
                    "title": "蓝点新生操作手册.docx",
                    "content": (
                        "封面 目录 前言 系统使用要求 " * 40
                        + "采购订单删除需要进入采购订单列表，选择未审核单据后点击删除。"
                    ),
                    "source": "G:/知识库/蓝点/蓝点新生操作手册.docx",
                    "images": [],
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    service = KnowledgeSearchService(kb_path=kb_path)

    results = service.search("蓝点新生采购订单怎么删除", top_k=1)

    assert len(results) == 1
    assert "采购订单删除" in results[0].content
    assert not results[0].content.startswith("封面 目录 前言")


def test_knowledge_search_snippet_prefers_action_over_brand_prefix(tmp_path):
    from plugins.qishuian_assistant.service import KnowledgeSearchService

    kb_path = tmp_path / "qishuian_kb.json"
    kb_path.write_text(
        json.dumps(
            [
                {
                    "title": "蓝点新生操作手册.docx",
                    "content": (
                        "蓝点新生 操作手册 封面 目录 前言 " * 40
                        + "采购订单删除需要进入采购订单列表，选择未审核单据后点击删除。"
                    ),
                    "source": "G:/知识库/蓝点/蓝点新生操作手册.docx",
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    service = KnowledgeSearchService(kb_path=kb_path)

    results = service.search("蓝点新生采购订单怎么删除", top_k=1)

    assert len(results) == 1
    assert "采购订单删除" in results[0].content
    assert not results[0].content.startswith("蓝点新生 操作手册")


def test_knowledge_search_prefers_specific_content_over_broad_title(tmp_path):
    from plugins.qishuian_assistant.service import KnowledgeSearchService

    kb_path = tmp_path / "qishuian_kb.json"
    kb_path.write_text(
        json.dumps(
            [
                {
                    "title": "蓝点新生采购订单操作手册.docx",
                    "content": "封面 目录 前言 系统使用要求",
                    "source": "G:/知识库/蓝点/蓝点新生采购订单操作手册.docx",
                },
                {
                    "title": "删除说明.md",
                    "content": "采购订单删除需要进入采购订单列表，选择未审核单据后点击删除。",
                    "source": "G:/知识库/蓝点/删除说明.md",
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    service = KnowledgeSearchService(kb_path=kb_path)

    results = service.search("蓝点新生采购订单怎么删除", top_k=2)

    assert results[0].title == "删除说明.md"


def test_knowledge_search_treats_purchase_order_delete_as_void(tmp_path):
    from plugins.qishuian_assistant.service import KnowledgeSearchService

    kb_path = tmp_path / "qishuian_kb.json"
    kb_path.write_text(
        json.dumps(
            [
                {
                    "title": "蓝点新生 操作手册.docx",
                    "content": "目前蓝点新生系统的应付仅基于采购订单 => 采购入库。",
                    "source": "G:/知识库/蓝点/蓝点新生 操作手册.docx",
                },
                {
                    "title": "蓝点新生 操作手册.docx",
                    "content": (
                        "采购订单编辑和作废。点击对应采购订单，进入采购订单主界面，"
                        "可点击变更进行编辑，作废进行订单的废止。"
                    ),
                    "source": "G:/知识库/蓝点/蓝点新生 操作手册.docx",
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    service = KnowledgeSearchService(kb_path=kb_path)

    results = service.search("蓝点新生采购订单怎么删除", top_k=2)

    assert "作废进行订单的废止" in results[0].content


def test_knowledge_search_prefers_operation_step_over_status_overview(tmp_path):
    from plugins.qishuian_assistant.service import KnowledgeSearchService

    kb_path = tmp_path / "qishuian_kb.json"
    kb_path.write_text(
        json.dumps(
            [
                {
                    "title": "蓝点新生 操作手册.docx",
                    "content": "4.3.1. 功能概述 显示所有采购订单，页签分全部，草稿，进行中，已完成，已作废。",
                    "source": "G:/知识库/蓝点/蓝点新生 操作手册.docx",
                },
                {
                    "title": "蓝点新生 操作手册.docx",
                    "content": (
                        "采购订单编辑和作废。点击对应采购订单，进入采购订单主界面，"
                        "可点击变更进行编辑，作废进行订单的废止。"
                    ),
                    "source": "G:/知识库/蓝点/蓝点新生 操作手册.docx",
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    service = KnowledgeSearchService(kb_path=kb_path)

    results = service.search("采购订单怎么删除", top_k=2)

    assert "作废进行订单的废止" in results[0].content
    assert "功能概述" not in results[0].content


def test_knowledge_search_snippet_prefers_delete_synonym_action(tmp_path):
    from plugins.qishuian_assistant.service import KnowledgeSearchService

    kb_path = tmp_path / "qishuian_kb.json"
    kb_path.write_text(
        json.dumps(
            [
                {
                    "title": "蓝点新生 操作手册.docx",
                    "content": (
                        "采购订单待接单区域，点击对应采购订单查看详情。 " * 80
                        + "采购订单编辑和作废。点击对应采购订单，进入采购订单主界面，"
                        "可点击变更进行编辑，作废进行订单的废止。"
                    ),
                    "source": "G:/知识库/蓝点/蓝点新生 操作手册.docx",
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    service = KnowledgeSearchService(kb_path=kb_path)

    results = service.search("蓝点新生采购订单怎么删除", top_k=1)

    assert "作废进行订单的废止" in results[0].content
    assert not results[0].content.startswith("采购订单待接单区域")


def test_knowledge_search_snippet_focuses_short_purchase_order_delete_chunk(tmp_path):
    from plugins.qishuian_assistant.service import KnowledgeSearchService

    kb_path = tmp_path / "qishuian_kb.json"
    kb_path.write_text(
        json.dumps(
            [
                {
                    "title": "蓝点新生 操作手册.docx",
                    "content": (
                        "4.3.3. 操作 采购订单待接单区域。点击对应采购订单，进入订单明细界面，"
                        "点击编辑按钮，察阅具体信息的正确性，点击保存并提交，亦可先保存，再提交。"
                        "直接新增采购订单。采购订单亦可通过采购订单界面新增按钮进行订单创建。"
                        "复制创建采购订单。采购订单亦可以通过复制旧订单来创建，并相应更改信息和保存提交。"
                        "采购订单编辑和作废。点击对应采购订单，进入采购订单主界面，"
                        "可点击变更进行编辑，作废进行订单的废止。采购订单导出。"
                    ),
                    "source": "G:/知识库/蓝点/蓝点新生 操作手册.docx",
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    service = KnowledgeSearchService(kb_path=kb_path)

    results = service.search("蓝点新生采购订单怎么删除", top_k=1)

    assert "作废进行订单的废止" in results[0].content
    assert "直接新增采购订单" not in results[0].content


def test_offline_index_builder_splits_docx_so_body_beats_table_of_contents(tmp_path):
    from plugins.qishuian_assistant.indexer import KnowledgeIndexBuilder
    from plugins.qishuian_assistant.service import KnowledgeSearchService

    kb_root = tmp_path / "知识库"
    formal_root = kb_root / "00_正式知识库_可检索" / "蓝点"
    index_path = kb_root / "99_索引配置" / "qishuian_kb_index.json"
    formal_root.mkdir(parents=True)
    docx_path = formal_root / "蓝点新生 操作手册.docx"
    _write_docx(
        docx_path,
        [
            "目录",
            "4. 采购管理 111",
            "4.1. 采购订单 111",
            "4.1.10. 删除 120",
            "4.2. 采购入库 125",
            "4.3. 采购订单",
            "采购订单编辑和作废。点击对应采购订单，进入采购订单主界面。",
            "采购订单删除需要进入采购订单列表，选择草稿状态订单后点击删除按钮。",
        ],
    )

    KnowledgeIndexBuilder(kb_root).build()
    service = KnowledgeSearchService(kb_path=index_path)

    results = service.search("蓝点新生采购订单怎么删除", top_k=1)

    assert results
    assert "采购订单删除需要" in results[0].content
    assert "4.1.10. 删除 120" not in results[0].content


def test_offline_index_builder_scans_only_formal_knowledge_root(tmp_path):
    from plugins.qishuian_assistant.indexer import KnowledgeIndexBuilder
    from plugins.qishuian_assistant.service import KnowledgeSearchService

    kb_root = tmp_path / "知识库"
    old_root = kb_root / "蓝点"
    formal_root = kb_root / "00_正式知识库_可检索" / "蓝点"
    media_root = kb_root / "02_媒体素材_不直接检索"
    index_path = kb_root / "99_索引配置" / "qishuian_kb_index.json"
    old_root.mkdir(parents=True)
    formal_root.mkdir(parents=True)
    media_root.mkdir(parents=True)
    _write_docx(
        old_root / "旧版采购订单说明.docx",
        ["采购订单删除需要进入列表选择单据后点击删除。"],
    )
    _write_docx(
        formal_root / "蓝点新生 操作手册.docx",
        [
            "采购订单编辑和作废。",
            "点击对应采购订单，进入采购订单主界面，可点击变更进行编辑，作废进行订单的废止。",
        ],
    )
    (media_root / "采购订单截图.png").write_bytes(b"png")
    (formal_root / "压缩包.zip").write_bytes(b"zip")

    summary = KnowledgeIndexBuilder(kb_root).build()
    service = KnowledgeSearchService(kb_path=index_path)

    results = service.search("蓝点新生采购订单怎么删除", top_k=1)

    assert results
    assert results[0].source.endswith("蓝点新生 操作手册.docx")
    assert "作废进行订单的废止" in results[0].content
    assert "旧版采购订单说明" not in results[0].content
    assert summary["indexed_chunks"] >= 1
    assert summary["skipped_files"] >= 1


def test_offline_index_builder_records_required_metadata(tmp_path):
    from plugins.qishuian_assistant.indexer import KnowledgeIndexBuilder

    kb_root = tmp_path / "知识库"
    formal_root = kb_root / "00_正式知识库_可检索" / "采购部" / "操作手册"
    formal_root.mkdir(parents=True)
    (formal_root / "蓝点新生采购订单_v1.1.md").write_text(
        "采购订单草稿状态可以删除，已提交订单需要作废。",
        encoding="utf-8",
    )

    KnowledgeIndexBuilder(kb_root).build()

    index_path = kb_root / "99_索引配置" / "qishuian_kb_index.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))

    assert index["index_version"] == 2
    assert index["docs"]
    assert index["chunks"]
    assert index["inverted_index"]
    chunk = index["chunks"][0]
    assert chunk["file_name"] == "蓝点新生采购订单_v1.1.md"
    assert chunk["file_path"].endswith("蓝点新生采购订单_v1.1.md")
    assert chunk["file_type"] == ".md"
    assert chunk["department"] == "采购部"
    assert chunk["category"] == "操作手册"
    assert chunk["version"] == "v1.1"
    assert chunk["authority_level"] == "internal"
    assert chunk["updated_at"]
    assert chunk["content_hash"]
    assert chunk["chunk_id"]
    assert chunk["doc_id"]
    assert chunk["title_path"]
    assert chunk["keywords"]
    assert chunk["entities"] == ["采购订单"]
    assert "删除" in chunk["actions"]
    assert chunk["media_paths"] == []
    assert chunk["page_no"] is None
    assert chunk["sheet_name"] is None


def test_offline_index_builder_writes_v2_split_indexes(tmp_path):
    from plugins.qishuian_assistant.indexer import KnowledgeIndexBuilder

    kb_root = tmp_path / "知识库"
    formal_root = kb_root / "00_正式知识库_可检索" / "采购部" / "操作手册"
    formal_root.mkdir(parents=True)
    (formal_root / "蓝点新生采购订单_v1.1.md").write_text(
        "采购订单编辑和作废。点击对应采购订单，进入采购订单主界面。",
        encoding="utf-8",
    )

    summary = KnowledgeIndexBuilder(kb_root).build()
    config_root = kb_root / "99_索引配置"

    assert summary["index_version"] == 2
    for name in (
        "qishuian_kb_index.json",
        "qishuian_kb_docs.json",
        "qishuian_kb_chunks.json",
        "qishuian_kb_inverted_index.json",
        "qishuian_kb_synonyms.json",
        "qishuian_kb_config.json",
        "qishuian_media_index.json",
    ):
        assert (config_root / name).exists(), name

    inverted = json.loads(
        (config_root / "qishuian_kb_inverted_index.json").read_text(encoding="utf-8")
    )
    chunk_id = summary["first_chunk_id"]
    assert inverted["采购订单"] == [[chunk_id, 2]]
    assert inverted["作废"] == [[chunk_id, 1]]


def test_offline_index_builder_writes_media_index_for_docx_images(tmp_path):
    from plugins.qishuian_assistant.indexer import KnowledgeIndexBuilder

    kb_root = tmp_path / "知识库"
    formal_root = kb_root / "00_正式知识库_可检索" / "蓝点"
    formal_root.mkdir(parents=True)
    _write_docx_with_image(
        formal_root / "蓝点新生 操作手册.docx",
        [
            "7.1.3. 新增",
            "反向开票申请单新增时点击新增按钮填写信息并保存。",
            "__IMAGE__",
            "保存后返回列表查看单据。",
        ],
    )

    KnowledgeIndexBuilder(kb_root).build()

    media_index = json.loads(
        (kb_root / "99_索引配置" / "qishuian_media_index.json").read_text(
            encoding="utf-8"
        )
    )
    media = media_index["media"][0]
    assert media["media_id"]
    assert media["media_type"] == "image"
    assert media["file_path"].endswith("image1.png")
    assert media["source_doc_id"]
    assert media["source_chunk_id"]
    assert "反向开票申请单" in media["nearby_text"]
    assert media["caption"] == media["nearby_text"]
    assert media["ocr_text"] == ""
    assert "反向开票申请单" in media["tags"]


def test_offline_index_builder_reuses_unchanged_files_incrementally(
    tmp_path,
    monkeypatch,
):
    from plugins.qishuian_assistant.indexer import KnowledgeIndexBuilder

    kb_root = tmp_path / "知识库"
    formal_root = kb_root / "00_正式知识库_可检索"
    formal_root.mkdir(parents=True)
    (formal_root / "蓝点新生采购订单.md").write_text(
        "采购订单草稿状态可以删除。",
        encoding="utf-8",
    )

    builder = KnowledgeIndexBuilder(kb_root)
    first = builder.build()
    assert first["indexed_files"] == 1

    def fail_extract(self, path):
        raise AssertionError(f"unchanged file should reuse existing index: {path}")

    monkeypatch.setattr(KnowledgeIndexBuilder, "_extract_chunks", fail_extract)

    second = KnowledgeIndexBuilder(kb_root).build()

    assert second["indexed_files"] == 0
    assert second["reused_files"] == 1
    index = json.loads(builder.index_path.read_text(encoding="utf-8"))
    assert index["chunks"][0]["content"] == "采购订单草稿状态可以删除。"


def test_knowledge_search_dedupes_duplicate_bluepoint_sources(tmp_path):
    from plugins.qishuian_assistant.service import KnowledgeSearchService

    kb_path = tmp_path / "qishuian_kb.json"
    content = (
        "采购订单编辑和作废。点击对应采购订单，进入采购订单主界面，"
        "可点击变更进行编辑，作废进行订单的废止。"
    )
    kb_path.write_text(
        json.dumps(
            [
                {
                    "title": "蓝点新生 操作手册.docx",
                    "content": content,
                    "source": "G:/知识库/RAG demo/蓝点新生 操作手册.docx",
                },
                {
                    "title": "蓝点新生 操作手册.docx",
                    "content": content,
                    "source": "G:/知识库/蓝点/蓝点新生 操作手册.docx",
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    service = KnowledgeSearchService(kb_path=kb_path)

    results = service.search("蓝点新生采购订单怎么删除", top_k=3)

    assert len(results) == 1
    assert results[0].source == "G:/知识库/蓝点/蓝点新生 操作手册.docx"


def _write_v2_index(path: Path, chunks: list[dict]) -> None:
    docs = {}
    inverted: dict[str, dict[str, int]] = {}
    for index, chunk in enumerate(chunks, start=1):
        chunk.setdefault("chunk_id", f"chunk-{index}")
        chunk.setdefault("doc_id", f"doc-{index}")
        chunk.setdefault("file_name", "蓝点新生 操作手册.docx")
        chunk.setdefault("file_path", f"G:/知识库/蓝点/{chunk['file_name']}")
        chunk.setdefault("title_path", chunk["file_name"])
        chunk.setdefault("keywords", [])
        chunk.setdefault("entities", [])
        chunk.setdefault("actions", [])
        chunk.setdefault("media_paths", [])
        chunk.setdefault("page_no", None)
        chunk.setdefault("sheet_name", None)
        chunk.setdefault("authority_level", "internal")
        chunk.setdefault("updated_at", "2026-01-01T00:00:00+00:00")
        chunk.setdefault("content_hash", f"hash-{index}")
        chunk.setdefault("department", "蓝点")
        chunk.setdefault("category", "操作手册")
        chunk.setdefault("version", "unknown")
        chunk.setdefault("file_type", ".docx")
        docs.setdefault(
            chunk["doc_id"],
            {
                "doc_id": chunk["doc_id"],
                "file_name": chunk["file_name"],
                "file_path": chunk["file_path"],
                "file_type": chunk["file_type"],
                "department": chunk["department"],
                "category": chunk["category"],
                "version": chunk["version"],
                "authority_level": chunk["authority_level"],
                "updated_at": chunk["updated_at"],
                "content_hash": chunk["content_hash"],
            },
        )
        for term in chunk["keywords"] + chunk["entities"] + chunk["actions"]:
            inverted.setdefault(term, {}).setdefault(chunk["chunk_id"], 0)
            inverted[term][chunk["chunk_id"]] += chunk["content"].count(term) or 1
    payload = {
        "index_version": 2,
        "build_time": "2026-01-01T00:00:00+00:00",
        "docs": list(docs.values()),
        "chunks": chunks,
        "inverted_index": {
            term: [[chunk_id, frequency] for chunk_id, frequency in postings.items()]
            for term, postings in inverted.items()
        },
        "synonyms": {"删除": ["作废", "废止"]},
        "config": {
            "candidate_limit": 200,
            "min_score": 8.0,
            "avgdl": 20,
            "chunk_count": len(chunks),
            "single_char_terms": [],
        },
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def test_knowledge_search_uses_v2_inverted_index_and_bm25(tmp_path):
    from plugins.qishuian_assistant.service import KnowledgeSearchService

    kb_path = tmp_path / "qishuian_kb_index.json"
    _write_v2_index(
        kb_path,
        [
            {
                "chunk_id": "wrong",
                "content": "采购订单待接单区域，可以新增和复制创建采购订单。",
                "keywords": ["采购订单", "新增"],
                "entities": ["采购订单"],
                "actions": ["新增"],
            },
            {
                "chunk_id": "right",
                "content": "采购订单编辑和作废。点击对应采购订单，进入采购订单主界面，可点击变更进行编辑，作废进行订单的废止。",
                "keywords": ["采购订单", "作废", "废止"],
                "entities": ["采购订单"],
                "actions": ["作废"],
                "media_paths": ["G:/kb/image1.png"],
            },
        ],
    )

    service = KnowledgeSearchService(kb_path=kb_path)

    results = service.search("采购订单怎么删除", top_k=2)

    assert results[0].source.endswith("蓝点新生 操作手册.docx")
    assert "作废进行订单的废止" in results[0].content
    assert results[0].images == ["G:/kb/image1.png"]
    assert all("新增和复制创建" not in item.content for item in results)


def test_knowledge_search_v2_query_parse_ignores_single_char_noise(tmp_path):
    from plugins.qishuian_assistant.service import KnowledgeSearchService

    kb_path = tmp_path / "qishuian_kb_index.json"
    _write_v2_index(
        kb_path,
        [
            {
                "chunk_id": "single-char-noise",
                "content": "单 单 单 单 单 这是无关内容。",
                "keywords": ["单"],
            },
            {
                "chunk_id": "operation",
                "content": "采购订单编辑和作废。作废进行订单的废止。",
                "keywords": ["采购订单", "作废", "废止"],
                "entities": ["采购订单"],
                "actions": ["作废"],
            },
        ],
    )
    service = KnowledgeSearchService(kb_path=kb_path)

    parsed = service.query_parse("采购订单怎么删除")
    results = service.search("采购订单怎么删除", top_k=3)

    assert "单" not in parsed["tokens"]
    assert results[0].content.startswith("采购订单编辑和作废")
    assert all("无关内容" not in item.content for item in results[:1])


def test_knowledge_search_v2_requires_entity_and_action_for_operation_query(tmp_path):
    from plugins.qishuian_assistant.service import KnowledgeSearchService

    kb_path = tmp_path / "qishuian_kb_index.json"
    _write_v2_index(
        kb_path,
        [
            {
                "chunk_id": "sales-term-only",
                "content": "锁定场景：销售订单锁定、生产计划锁定、调拨计划锁定。",
                "keywords": ["销售订单", "锁定"],
                "entities": ["销售订单"],
            },
            {
                "chunk_id": "purchase-create",
                "content": "采购订单可通过采购订单界面新增按钮进行订单创建。",
                "keywords": ["采购订单", "新增", "创建"],
                "entities": ["采购订单"],
                "actions": ["新增"],
            },
        ],
    )

    service = KnowledgeSearchService(kb_path=kb_path)

    assert service.search("销售订单新增怎么操作", top_k=3) == []


def test_knowledge_search_v2_writes_explainable_search_log(tmp_path, monkeypatch):
    from plugins.qishuian_assistant.service import KnowledgeSearchService

    kb_path = tmp_path / "99_索引配置" / "qishuian_kb_index.json"
    kb_path.parent.mkdir()
    _write_v2_index(
        kb_path,
        [
            {
                "chunk_id": "right",
                "content": "反向开票申请单新增时点击新增按钮填写信息并保存。",
                "keywords": ["反向开票申请单", "新增"],
                "entities": ["反向开票申请单"],
                "actions": ["新增"],
            }
        ],
    )
    monkeypatch.setenv("DEBUG_KB_SEARCH", "true")
    service = KnowledgeSearchService(kb_path=kb_path)

    service.search("反向开票申请单怎么新增", top_k=1)

    log_path = kb_path.parent / "search_logs.jsonl"
    entries = [
        json.loads(line)
        for line in log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert entries
    entry = entries[-1]
    assert entry["query_id"]
    assert entry["query"] == "反向开票申请单怎么新增"
    assert entry["parsed_entities"] == ["反向开票申请单"]
    assert entry["parsed_actions"] == ["新增"]
    assert entry["candidate_count"] >= 1
    assert entry["top_results"][0]["chunk_id"] == "right"
    assert "bm25_score" in entry["top_results"][0]["score_breakdown"]
    assert entry["selected_sentences"]
    assert "total_ms" in entry


def test_knowledge_search_v2_auto_reloads_when_index_file_changes(tmp_path):
    from plugins.qishuian_assistant.service import KnowledgeSearchService

    kb_path = tmp_path / "qishuian_kb_index.json"
    _write_v2_index(
        kb_path,
        [
            {
                "chunk_id": "old",
                "content": "采购订单新增时点击新增按钮。",
                "keywords": ["采购订单", "新增"],
                "entities": ["采购订单"],
                "actions": ["新增"],
            }
        ],
    )
    service = KnowledgeSearchService(kb_path=kb_path)
    assert "新增" in service.search("采购订单怎么新增", top_k=1)[0].content

    _write_v2_index(
        kb_path,
        [
            {
                "chunk_id": "new",
                "content": "采购订单编辑和作废。作废进行订单的废止。",
                "keywords": ["采购订单", "作废", "废止"],
                "entities": ["采购订单"],
                "actions": ["作废"],
            }
        ],
    )
    kb_path.touch()

    assert "废止" in service.search("采购订单怎么删除", top_k=1)[0].content


def test_knowledge_search_v2_does_not_scan_directories_on_query(tmp_path, monkeypatch):
    from plugins.qishuian_assistant.service import KnowledgeSearchService

    kb_path = tmp_path / "qishuian_kb_index.json"
    _write_v2_index(
        kb_path,
        [
            {
                "chunk_id": "right",
                "content": "采购订单编辑和作废。作废进行订单的废止。",
                "keywords": ["采购订单", "作废", "废止"],
                "entities": ["采购订单"],
                "actions": ["作废"],
            }
        ],
    )

    def fail_rglob(self, pattern):
        raise AssertionError("query must not scan directories")

    monkeypatch.setattr(Path, "rglob", fail_rglob)

    service = KnowledgeSearchService(kb_path=kb_path)

    assert service.search("采购订单怎么删除", top_k=1)


def test_knowledge_search_prefers_long_business_phrase_for_reverse_invoice(tmp_path):
    from plugins.qishuian_assistant.service import KnowledgeSearchService

    kb_path = tmp_path / "qishuian_kb.json"
    kb_path.write_text(
        json.dumps(
            [
                {
                    "title": "蓝点新生 操作手册.docx",
                    "content": (
                        "6.2.1.4. 生成财务应付单 勾选单据，点击生成财务应付单按钮，"
                        "跳转到财务应付单的新增详情页面，可进行编辑、删除、审核、返回操作。"
                    ),
                    "source": "G:/知识库/蓝点/蓝点新生 操作手册.docx",
                },
                {
                    "title": "蓝点新生 操作手册.docx",
                    "content": (
                        "7.1.3. 新增 有三种方式创建。直接在具体财务应付单点击生成"
                        "反向开票申请单，但需正确填写反向开票的明细。在反向开票申请单"
                        "界面点击新增按钮，点选填写信息并保存，取消退出。"
                    ),
                    "source": "G:/知识库/蓝点/蓝点新生 操作手册.docx",
                },
                {
                    "title": "蓝点新生 操作手册.docx",
                    "content": (
                        "8.1.4. 新增 点击新增按钮，跳转供应商信息主页面。供应商为个人，"
                        "须上传身份证正反面照片和反向开票授权文件。"
                    ),
                    "source": "G:/知识库/蓝点/蓝点新生 操作手册.docx",
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    service = KnowledgeSearchService(kb_path=kb_path)

    results = service.search("反向开票申请单新增怎么操作", top_k=3)

    assert results
    assert "7.1.3. 新增" in results[0].content
    assert "反向开票申请单界面点击新增按钮" in results[0].content


def test_offline_index_builder_extracts_docx_images_as_media_references(tmp_path):
    from plugins.qishuian_assistant.indexer import KnowledgeIndexBuilder
    from plugins.qishuian_assistant.service import KnowledgeSearchService

    kb_root = tmp_path / "知识库"
    formal_root = kb_root / "00_正式知识库_可检索" / "蓝点" / "操作手册"
    formal_root.mkdir(parents=True)
    index_path = kb_root / "99_索引配置" / "qishuian_kb_index.json"
    docx_path = formal_root / "蓝点新生 操作手册.docx"
    _write_docx_with_image(
        docx_path,
        [
            "7.1.3. 新增",
            "在反向开票申请单界面点击新增按钮，点选填写信息并保存，取消退出。",
            "__IMAGE__",
        ],
    )

    KnowledgeIndexBuilder(kb_root).build()
    service = KnowledgeSearchService(kb_path=index_path)

    results = service.search("反向开票申请单新增怎么操作", top_k=1)

    assert results
    assert results[0].images
    image_path = Path(results[0].images[0])
    assert image_path.exists()
    assert image_path.name == "image1.png"
    assert "02_媒体素材_不直接检索" in str(image_path)


def test_knowledge_search_reads_offline_index_not_document_roots(tmp_path):
    from plugins.qishuian_assistant.indexer import KnowledgeIndexBuilder
    from plugins.qishuian_assistant.service import KnowledgeSearchService

    kb_root = tmp_path / "知识库"
    formal_root = kb_root / "00_正式知识库_可检索"
    interface_root = kb_root / "接口"
    formal_root.mkdir(parents=True)
    interface_root.mkdir()
    index_path = kb_root / "99_索引配置" / "qishuian_kb_index.json"
    (formal_root / "ERP操作说明.md").write_text(
        "# ERP 操作说明\n订单查询需要进入 ERP2.0 的销售订单菜单。",
        encoding="utf-8",
    )
    (interface_root / "api.json").write_text(
        json.dumps(
            {
                "paths": {
                    "/orders/query": {
                        "post": {"summary": "订单查询接口"}
                    }
                }
            },
            ensure_ascii=False,
        ),
            encoding="utf-8",
        )

    KnowledgeIndexBuilder(kb_root).build()
    service = KnowledgeSearchService(
        kb_path=index_path,
        image_dir=None,
        extra_roots=[interface_root],
    )

    kb_results = service.search("销售订单菜单", top_k=3)
    assert kb_results[0].title == "ERP操作说明.md"
    assert "ERP2.0" in kb_results[0].content
    assert kb_results[0].source.endswith("ERP操作说明.md")

    api_results = service.search("订单查询接口", top_k=3)
    assert all(not item.source.endswith("api.json") for item in api_results)


def test_settings_fail_fast_when_kb_path_missing(monkeypatch):
    from plugins.qishuian_assistant.config import QishuianSettingsError, load_settings

    monkeypatch.delenv("QISHUIAN_KB_INDEX_PATH", raising=False)
    monkeypatch.delenv("QISHUIAN_KB_ROOT", raising=False)

    with pytest.raises(QishuianSettingsError, match="QISHUIAN_KB_INDEX_PATH"):
        load_settings()


def test_settings_uses_managed_index_under_kb_root(monkeypatch, tmp_path):
    from plugins.qishuian_assistant.config import load_settings

    kb_root = tmp_path / "知识库"
    monkeypatch.delenv("QISHUIAN_KB_INDEX_PATH", raising=False)
    monkeypatch.setenv("QISHUIAN_KB_ROOT", str(kb_root))

    settings = load_settings()

    assert settings.kb_index_path == kb_root / "99_索引配置" / "qishuian_kb_index.json"


def test_settings_repairs_mangled_g_drive_kb_root(monkeypatch):
    from plugins.qishuian_assistant.config import load_settings

    monkeypatch.delenv("QISHUIAN_KB_INDEX_PATH", raising=False)
    monkeypatch.setenv("QISHUIAN_KB_ROOT", r"G:\???")
    monkeypatch.setattr(Path, "exists", lambda self: str(self) == "G:\\知识库")

    settings = load_settings()

    assert settings.kb_index_path == Path("G:/知识库") / "99_索引配置" / "qishuian_kb_index.json"


def test_plugin_permission_denies_unlisted_user(tmp_path):
    from plugins.qishuian_assistant.permissions import PermissionPolicy

    policy = PermissionPolicy(allowed_users={"wecom:user:allowed", "plain-user"})

    assert policy.is_allowed("allowed") is True
    assert policy.is_allowed("plain-user") is True
    assert policy.is_allowed("blocked") is False


def test_kb_tool_returns_sources_and_no_hit_messages(tmp_path, monkeypatch):
    from plugins.qishuian_assistant.tools import handle_qishuian_kb_search

    kb_path = tmp_path / "qishuian_kb.json"
    _write_kb(kb_path)
    monkeypatch.setenv("QISHUIAN_KB_INDEX_PATH", str(kb_path))
    monkeypatch.delenv("QISHUIAN_KB_ROOT", raising=False)
    monkeypatch.delenv("QISHUIAN_INTERFACE_DOCS_DIR", raising=False)
    monkeypatch.setenv("QISHUIAN_KB_IMAGE_DIR", str(tmp_path))
    monkeypatch.setenv("QISHUIAN_ALLOWED_USERS", "allowed")

    payload = json.loads(
        handle_qishuian_kb_search(
            {"query": "订单查询", "user_id": "wecom:user:allowed", "top_k": 3}
        )
    )

    assert payload["success"] is True
    assert payload["query"] == "订单查询"
    assert payload["results"][0]["title"] == "订单查询流程"
    assert payload["results"][0]["source"] == "01_系统操作手册/订单查询.md"

    denied = json.loads(
        handle_qishuian_kb_search(
            {"query": "订单查询", "user_id": "blocked", "top_k": 3}
        )
    )
    assert denied["error"] == "Qishuian assistant access denied for this user"

    no_hit = json.loads(
        handle_qishuian_kb_search(
            {"query": "没有命中的内容", "user_id": "allowed", "top_k": 3}
        )
    )
    assert no_hit["success"] is True
    assert no_hit["results"] == []
    assert no_hit["message"] == "知识库未找到明确依据。"


def test_fast_path_router_returns_help_without_configuration(monkeypatch):
    monkeypatch.delenv("QISHUIAN_KB_ROOT", raising=False)
    monkeypatch.delenv("QISHUIAN_KB_INDEX_PATH", raising=False)
    monkeypatch.delenv("QISHUIAN_SYSTEM_API_BASE_URL", raising=False)
    monkeypatch.delenv("QISHUIAN_SYSTEM_API_TOKEN", raising=False)

    from plugins.qishuian_assistant.router import handle_wecom_fast_path

    reply = handle_wecom_fast_path("提示语", user_id="allowed")

    assert reply is not None
    assert "蓝点新生助手已在线" in reply
    assert "POA20260428005订单重量是多少" in reply


def test_fast_path_router_formats_purchase_order_query(monkeypatch):
    import plugins.qishuian_assistant.router as router

    def fake_purchase_order_handler(args, **kw):
        assert args["purchase_order_number"] == "POA20260428005"
        assert args["query"] == "POA20260428005订单重量是多少"
        assert args["user_id"] == "wecom:user:allowed"
        return json.dumps(
            {
                "success": True,
                "purchase_order_number": "POA20260428005",
                "order": {
                    "purchaseWeight": 1234.5,
                    "statusKey": "DRAFT",
                    "supplierName": "测试供应商",
                    "shipperName": "测试货主",
                    "submitterName": "张三",
                },
                "details": [
                    {
                        "purchaseWeight": 500,
                        "materiel": "M001",
                        "materielName": "测试物料",
                        "deliveryDate": "2026-05-01",
                        "demandNumber": "PD1",
                        "taskNumber": "TASK1",
                    }
                ],
                "source": "business_system:/purchaseOrder/info",
            },
            ensure_ascii=False,
        )

    monkeypatch.setattr(
        router,
        "handle_qishuian_purchase_order_query",
        fake_purchase_order_handler,
    )

    reply = router.handle_wecom_fast_path(
        "POA20260428005订单重量是多少",
        user_id="wecom:user:allowed",
    )

    assert reply is not None
    assert "采购订单：POA20260428005" in reply
    assert "采购重量：1234.5 KG" in reply
    assert "状态：DRAFT" in reply
    assert "测试供应商" in reply
    assert "M001 测试物料" in reply
    assert "数据来源：业务系统接口" in reply


def test_fast_path_router_prompts_for_missing_purchase_order_number():
    from plugins.qishuian_assistant.router import handle_wecom_fast_path

    reply = handle_wecom_fast_path("订单重量是多少", user_id="allowed")

    assert reply is not None
    assert "POA20260428005订单重量是多少" in reply


def test_qishuian_settings_reads_kb_llm_rewrite_config(monkeypatch):
    from plugins.qishuian_assistant.config import load_settings

    monkeypatch.setenv("QISHUIAN_KB_LLM_REWRITE_ENABLED", "true")
    monkeypatch.setenv("QISHUIAN_KB_LLM_TIMEOUT_SECONDS", "2.5")
    monkeypatch.setenv("QISHUIAN_KB_LLM_MAX_TOKENS", "321")
    monkeypatch.setenv("QISHUIAN_KB_LLM_MODEL", "test-model")

    settings = load_settings(require_kb=False)

    assert settings.kb_llm_rewrite_enabled is True
    assert settings.kb_llm_timeout_seconds == 2.5
    assert settings.kb_llm_max_tokens == 321
    assert settings.kb_llm_model == "test-model"


def test_knowledge_answer_composer_calls_auxiliary_llm(monkeypatch):
    from plugins.qishuian_assistant.composer import KnowledgeAnswerComposer
    from plugins.qishuian_assistant.config import QishuianSettings

    captured = {}

    def fake_call_llm(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="1. 进入采购订单主界面。\n2. 点击作废。")
                )
            ]
        )

    monkeypatch.setattr(
        "plugins.qishuian_assistant.composer.call_llm",
        fake_call_llm,
    )

    settings = QishuianSettings(
        kb_index_path=Path(),
        kb_llm_rewrite_enabled=True,
        kb_llm_timeout_seconds=2.5,
        kb_llm_max_tokens=321,
        kb_llm_model="test-model",
    )
    composer = KnowledgeAnswerComposer(settings)

    answer = composer.try_compose(
        "采购订单怎么删除",
        [
            {
                "title": "蓝点新生 操作手册.docx",
                "content": "采购订单编辑和作废。点击对应采购订单，进入采购订单主界面，可点击作废进行订单的废止。",
                "source": "G:/知识库/蓝点/蓝点新生 操作手册.docx",
                "images": ["G:/知识库/image77.png"],
                "score": 100,
                "debug": "不能传给模型",
            }
        ],
    )

    assert answer == "1. 进入采购订单主界面。\n2. 点击作废。"
    assert captured["task"] == "qishuian_kb_answer_rewrite"
    assert captured["model"] == "test-model"
    assert captured["timeout"] == 2.5
    assert captured["max_tokens"] == 321
    prompt_text = json.dumps(captured["messages"], ensure_ascii=False)
    assert "采购订单怎么删除" in prompt_text
    assert "debug" not in prompt_text
    assert "G:/知识库/image77.png" in prompt_text


def test_fast_path_router_uses_llm_composer_for_kb_reply(monkeypatch):
    import plugins.qishuian_assistant.router as router

    monkeypatch.setenv("QISHUIAN_KB_LLM_REWRITE_ENABLED", "true")

    def fake_kb_handler(args, **kw):
        return json.dumps(
            {
                "success": True,
                "query": "采购订单怎么删除",
                "results": [
                    {
                        "title": "蓝点新生 操作手册.docx",
                        "content": "采购订单编辑和作废。点击对应采购订单，进入采购订单主界面，可点击作废进行订单的废止。",
                        "source": "G:/知识库/蓝点/蓝点新生 操作手册.docx",
                        "score": 100,
                        "images": ["G:/知识库/image77.png"],
                    }
                ],
            },
            ensure_ascii=False,
        )

    class FakeComposer:
        def __init__(self, settings):
            self.settings = settings

        def try_compose(self, query, results):
            assert query == "采购订单怎么删除"
            assert len(results) == 1
            return "1. 进入采购订单主界面。\n2. 点击作废完成废止。"

    monkeypatch.setattr(router, "handle_qishuian_kb_search", fake_kb_handler)
    monkeypatch.setattr(router, "KnowledgeAnswerComposer", FakeComposer, raising=False)

    reply = router.handle_wecom_fast_path("采购订单怎么删除", user_id="allowed")

    assert reply is not None
    assert "1. 进入采购订单主界面" in reply
    assert "来源：G:/知识库/蓝点/蓝点新生 操作手册.docx" in reply
    assert "MEDIA:G:/知识库/image77.png" in reply


def test_fast_path_router_limits_llm_composer_evidence_to_top_three(monkeypatch):
    import plugins.qishuian_assistant.router as router

    monkeypatch.setenv("QISHUIAN_KB_LLM_REWRITE_ENABLED", "true")
    captured = {}

    def fake_kb_handler(args, **kw):
        return json.dumps(
            {
                "success": True,
                "results": [
                    {
                        "title": f"资料{i}.md",
                        "content": f"采购订单第{i}段操作说明。",
                        "source": f"G:/知识库/资料{i}.md",
                        "score": 100 - i,
                        "images": [f"G:/知识库/image{i}.png"],
                        "score_breakdown": {"debug": i},
                    }
                    for i in range(4)
                ],
            },
            ensure_ascii=False,
        )

    class FakeComposer:
        def __init__(self, settings):
            pass

        def try_compose(self, query, results):
            captured["results"] = results
            return "整理后的答案"

    monkeypatch.setattr(router, "handle_qishuian_kb_search", fake_kb_handler)
    monkeypatch.setattr(router, "KnowledgeAnswerComposer", FakeComposer, raising=False)

    reply = router.handle_wecom_fast_path("采购订单怎么操作", user_id="allowed")

    assert reply is not None
    assert [item["title"] for item in captured["results"]] == [
        "资料0.md",
        "资料1.md",
        "资料2.md",
    ]
    assert all(
        set(item) <= {"title", "content", "source", "images", "score"}
        for item in captured["results"]
    )


def test_fast_path_router_falls_back_when_llm_composer_fails(monkeypatch):
    import plugins.qishuian_assistant.router as router

    monkeypatch.setenv("QISHUIAN_KB_LLM_REWRITE_ENABLED", "true")

    def fake_kb_handler(args, **kw):
        return json.dumps(
            {
                "success": True,
                "results": [
                    {
                        "title": "蓝点新生 操作手册.docx",
                        "content": "采购订单编辑和作废。点击对应采购订单，进入采购订单主界面，可点击作废进行订单的废止。",
                        "source": "G:/知识库/蓝点/蓝点新生 操作手册.docx",
                        "score": 100,
                        "images": [],
                    }
                ],
            },
            ensure_ascii=False,
        )

    class FakeComposer:
        def __init__(self, settings):
            pass

        def try_compose(self, query, results):
            raise RuntimeError("model unavailable")

    monkeypatch.setattr(router, "handle_qishuian_kb_search", fake_kb_handler)
    monkeypatch.setattr(router, "KnowledgeAnswerComposer", FakeComposer, raising=False)

    reply = router.handle_wecom_fast_path("采购订单怎么删除", user_id="allowed")

    assert reply is not None
    assert "采购订单编辑和作废" in reply
    assert "作废进行订单的废止" in reply


def test_fast_path_router_does_not_call_llm_composer_without_kb_results(monkeypatch):
    import plugins.qishuian_assistant.router as router

    monkeypatch.setenv("QISHUIAN_KB_LLM_REWRITE_ENABLED", "true")

    def fake_kb_handler(args, **kw):
        return json.dumps(
            {"success": True, "results": [], "message": "知识库未找到明确依据。"},
            ensure_ascii=False,
        )

    class FailingComposer:
        def __init__(self, settings):
            raise AssertionError("composer should not be constructed")

    monkeypatch.setattr(router, "handle_qishuian_kb_search", fake_kb_handler)
    monkeypatch.setattr(router, "KnowledgeAnswerComposer", FailingComposer, raising=False)

    reply = router.handle_wecom_fast_path("不存在的问题怎么操作", user_id="allowed")

    assert reply == "知识库未找到明确依据。"


def test_fast_path_purchase_order_does_not_call_kb_composer(monkeypatch):
    import plugins.qishuian_assistant.router as router

    monkeypatch.setenv("QISHUIAN_KB_LLM_REWRITE_ENABLED", "true")

    def fake_purchase_order_handler(args, **kw):
        return json.dumps(
            {
                "success": True,
                "purchase_order_number": "POA20260428005",
                "order": {"purchaseWeight": 12.5},
                "details": [],
            },
            ensure_ascii=False,
        )

    class FailingComposer:
        def __init__(self, settings):
            raise AssertionError("purchase order replies must not use KB composer")

    monkeypatch.setattr(
        router,
        "handle_qishuian_purchase_order_query",
        fake_purchase_order_handler,
    )
    monkeypatch.setattr(router, "KnowledgeAnswerComposer", FailingComposer, raising=False)

    reply = router.handle_wecom_fast_path("POA20260428005订单重量是多少", user_id="allowed")

    assert reply is not None
    assert "采购重量：12.5 KG" in reply
    assert "数据来源：业务系统接口" in reply


def test_fast_path_router_formats_kb_query(monkeypatch):
    import plugins.qishuian_assistant.router as router

    def fake_kb_handler(args, **kw):
        assert args == {
            "query": "删除怎么操作",
            "user_id": "allowed",
            "top_k": 3,
        }
        return json.dumps(
            {
                "success": True,
                "query": "删除怎么操作",
                "results": [
                    {
                        "title": "删除操作流程",
                        "content": "进入 ERP 后选择对应单据，确认权限后再执行删除。",
                        "source": "G:/知识库/ERP操作说明.md",
                        "score": 9,
                        "images": [],
                    }
                ],
            },
            ensure_ascii=False,
        )

    monkeypatch.setattr(router, "handle_qishuian_kb_search", fake_kb_handler)

    reply = router.handle_wecom_fast_path("删除怎么操作", user_id="allowed")

    assert reply is not None
    assert "知识库答案" in reply
    assert "G:/知识库/ERP操作说明.md" in reply


def test_fast_path_router_returns_no_hit_for_entity_action_mismatch(monkeypatch):
    import plugins.qishuian_assistant.router as router

    def fake_kb_handler(args, **kw):
        return json.dumps(
            {
                "success": True,
                "query": "销售订单新增怎么操作",
                "results": [],
                "message": "知识库未找到明确依据。",
            },
            ensure_ascii=False,
        )

    monkeypatch.setattr(router, "handle_qishuian_kb_search", fake_kb_handler)

    reply = router.handle_wecom_fast_path("销售订单新增怎么操作", user_id="allowed")

    assert reply == "知识库未找到明确依据。"


def test_fast_path_router_adds_media_tags_for_kb_images(monkeypatch):
    import plugins.qishuian_assistant.router as router

    def fake_kb_handler(args, **kw):
        return json.dumps(
            {
                "success": True,
                "results": [
                    {
                        "title": "蓝点新生 操作手册.docx",
                        "content": "7.1.3. 新增 在反向开票申请单界面点击新增按钮，点选填写信息并保存。",
                        "source": "G:/知识库/蓝点/蓝点新生 操作手册.docx",
                        "score": 120,
                        "images": ["G:/知识库/02_媒体素材_不直接检索/docx_images/a/image1.png"],
                    }
                ],
            },
            ensure_ascii=False,
        )

    monkeypatch.setattr(router, "handle_qishuian_kb_search", fake_kb_handler)

    reply = router.handle_wecom_fast_path("反向开票申请单新增怎么操作", user_id="allowed")

    assert reply is not None
    assert "反向开票申请单界面点击新增按钮" in reply
    assert "MEDIA:G:/知识库/02_媒体素材_不直接检索/docx_images/a/image1.png" in reply


def test_fast_path_router_keeps_specific_reverse_invoice_steps(monkeypatch):
    import plugins.qishuian_assistant.router as router

    def fake_kb_handler(args, **kw):
        return json.dumps(
            {
                "success": True,
                "results": [
                    {
                        "title": "蓝点新生 操作手册.docx",
                        "content": (
                            "7.1.3. 新增 有三种方式创建。"
                            "直接在具体财务应付单点击生成反向开票申请单，但需正确填写反向开票的明细。"
                            "在财务应付单（已审核状态）界面选择对应的应付单号，点击生成反向开票申请单。"
                            "在反向开票申请单界面点击新增按钮，点选填写信息并保存，取消退出。"
                        ),
                        "source": "G:/知识库/蓝点/蓝点新生 操作手册.docx",
                        "score": 120,
                        "images": [],
                    }
                ],
            },
            ensure_ascii=False,
        )

    monkeypatch.setattr(router, "handle_qishuian_kb_search", fake_kb_handler)

    reply = router.handle_wecom_fast_path("反向开票申请单新增怎么操作", user_id="allowed")

    assert reply is not None
    assert "有三种方式创建" in reply
    assert "反向开票申请单界面点击新增按钮" in reply


def test_fast_path_router_cleans_purchase_order_create_steps(monkeypatch):
    import plugins.qishuian_assistant.router as router

    def fake_kb_handler(args, **kw):
        return json.dumps(
            {
                "success": True,
                "query": "采购订单新增怎么操作",
                "results": [
                    {
                        "title": "蓝点新生 操作手册.docx",
                        "content": (
                            "4.3.3. 操作 1) 接4.2.3 废品回收接单点击接单按钮后，"
                            "订单自动呈现在采购订单待接单区域。2） 点击对应采购订单，进入订单明细界面，"
                            "点击编辑按钮，察阅具体信息的正确性，点击保存并提交，亦可先保存，再提交。"
                            "以上为自然人通过小程序创建订单的企业接单流程。"
                            "直接新增采购订单。采购订单亦可通过采购订单界面新增按钮进行订单创建，"
                            "相应填写信息并保存及提交，如不想保存，点击取消退出。"
                            "复制创建采购订单。采购订单亦可以通过复制旧订单来创建，并相应更改信息和保存提交。"
                            "采购订单编辑和作废。点击对应采购订单，进入采购订单主界面，可点击变更进行编辑，"
                            "作废进行订单的废止。采购订单导出。"
                        ),
                        "source": "G:/知识库/蓝点/蓝点新生 操作手册.docx",
                        "score": 120,
                        "images": [],
                    }
                ],
            },
            ensure_ascii=False,
        )

    monkeypatch.setattr(router, "handle_qishuian_kb_search", fake_kb_handler)

    reply = router.handle_wecom_fast_path("采购订单新增怎么操作", user_id="allowed")

    assert reply is not None
    assert "4.3.3" not in reply
    assert "接4.2.3" not in reply
    assert "自然人通过小程序创建订单" not in reply
    assert "直接新增采购订单" in reply
    assert "复制创建采购订单" in reply
    assert "采购订单编辑和作废" not in reply
    assert "采购订单导出" not in reply
    assert "来源：G:/知识库/蓝点/蓝点新生 操作手册.docx" in reply


def test_fast_path_router_hides_raw_missing_index_path():
    from plugins.qishuian_assistant.router import _format_kb_reply

    raw = json.dumps(
        {
            "error": "Knowledge index not found: G:\\???\\99_????\\qishuian_kb_index.json"
        },
        ensure_ascii=False,
    )

    reply = _format_kb_reply(raw, "反向开票申请单新增怎么操作")

    assert reply == "知识库查询暂不可用：知识库索引文件未找到，请先重建索引。"
    assert "???" not in reply


def test_fast_path_router_compacts_kb_answer_around_delete_synonym(monkeypatch):
    import plugins.qishuian_assistant.router as router

    def fake_kb_handler(args, **kw):
        assert args == {
            "query": "蓝点新生采购订单怎么删除",
            "user_id": "allowed",
            "top_k": 3,
        }
        return json.dumps(
            {
                "success": True,
                "query": "蓝点新生采购订单怎么删除",
                "results": [
                    {
                        "title": "蓝点新生 操作手册.docx",
                        "content": (
                            "采购订单待接单区域，点击对应采购订单查看详情。 " * 30
                            + "采购订单编辑和作废。点击对应采购订单，进入采购订单主界面，"
                            "可点击变更进行编辑，作废进行订单的废止。"
                        ),
                        "source": "G:/知识库/蓝点/蓝点新生 操作手册.docx",
                        "score": 100,
                        "images": [],
                    }
                ],
            },
            ensure_ascii=False,
        )

    monkeypatch.setattr(router, "handle_qishuian_kb_search", fake_kb_handler)

    reply = router.handle_wecom_fast_path("蓝点新生采购订单怎么删除", user_id="allowed")

    assert reply is not None
    assert "知识库答案" in reply
    assert "作废进行订单的废止" in reply
    assert "来源：G:/知识库/蓝点/蓝点新生 操作手册.docx" in reply


def test_fast_path_router_formats_operation_kb_reply_as_answer(monkeypatch):
    import plugins.qishuian_assistant.router as router

    def fake_kb_handler(args, **kw):
        return json.dumps(
            {
                "success": True,
                "query": "蓝点新生采购订单怎么删除",
                "results": [
                    {
                        "title": "蓝点新生 操作手册.docx",
                        "content": (
                            "...应更改信息和保存提交。建议选择同一供应商旧订单进行复制，"
                            "最大限度减少信息的输入及避免错误。 采购订单编辑和作废。"
                            "点击对应采购订单，进入采购订单主界面，可点击变更进行编辑，"
                            "作废进行订单的废止。 采购订单导出。点击导出，查看导出记录。"
                        ),
                        "source": "G:/知识库/蓝点/蓝点新生 操作手册.docx",
                        "score": 100,
                        "images": [],
                    },
                    {
                        "title": "蓝点新生 操作手册.docx",
                        "content": "4.3.1. 功能概述 显示所有采购订单，页签分全部，草稿，进行中，已完成，已作废。",
                        "source": "G:/知识库/蓝点/蓝点新生 操作手册.docx",
                        "score": 86,
                        "images": [],
                    },
                ],
            },
            ensure_ascii=False,
        )

    monkeypatch.setattr(router, "handle_qishuian_kb_search", fake_kb_handler)

    reply = router.handle_wecom_fast_path("蓝点新生采购订单怎么删除", user_id="allowed")

    assert reply is not None
    assert reply.startswith("知识库答案：")
    assert "草稿状态可以删除" in reply
    assert "已提交或进行中的单据通常走作废/废止" in reply
    assert "采购订单编辑和作废" in reply
    assert "作废进行订单的废止" in reply
    assert "知识库检索结果" not in reply
    assert "4.3.1. 功能概述" not in reply


def test_fast_path_router_hides_much_weaker_kb_results(monkeypatch):
    import plugins.qishuian_assistant.router as router

    def fake_kb_handler(args, **kw):
        return json.dumps(
            {
                "success": True,
                "query": "蓝点新生采购订单怎么删除",
                "results": [
                    {
                        "title": "蓝点新生 操作手册.docx",
                        "content": "采购订单编辑和作废。作废进行订单的废止。",
                        "source": "G:/知识库/蓝点/蓝点新生 操作手册.docx",
                        "score": 100,
                        "images": [],
                    },
                    {
                        "title": "蓝点新生 操作手册.docx",
                        "content": "其它应付单目前仅基于采购订单生成。",
                        "source": "G:/知识库/蓝点/蓝点新生 操作手册.docx",
                        "score": 70,
                        "images": [],
                    },
                ],
            },
            ensure_ascii=False,
        )

    monkeypatch.setattr(router, "handle_qishuian_kb_search", fake_kb_handler)

    reply = router.handle_wecom_fast_path("蓝点新生采购订单怎么删除", user_id="allowed")

    assert reply is not None
    assert "作废进行订单的废止" in reply
    assert "其它应付单" not in reply


def test_fast_path_router_ignores_unrecognized_message():
    from plugins.qishuian_assistant.router import handle_wecom_fast_path

    assert handle_wecom_fast_path("今天心情不错", user_id="allowed") is None


def test_business_client_queries_purchase_order_with_bearer_token():
    from plugins.qishuian_assistant.business_api import BusinessSystemClient

    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.headers["Authorization"] == "Bearer test-token"
        assert request.headers["Content-Type"] == "application/json"

        if request.url.path == "/api/purchaseOrder/info":
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "message": "SUCCESS",
                    "data": {
                        "purchaseOrderNumber": "POA20260428005",
                        "purchaseWeight": 1234.5,
                        "status": 4,
                        "supplierName": "测试供应商",
                        "shipperName": "测试货主",
                        "submitterName": "张三",
                    },
                },
            )
        if request.url.path == "/api/purchaseOrder/billDetail/page":
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "message": "SUCCESS",
                    "data": {
                        "list": [
                            {
                                "purchaseOrderDetailNumber": "POD1",
                                "purchaseWeight": 500,
                                "materiel": "M001",
                                "demandNumber": "PD1",
                                "taskNumber": "TASK1",
                                "deliveryDate": "2026-05-01",
                            },
                            {
                                "purchaseOrderDetailNumber": "POD2",
                                "purchaseWeight": 734.5,
                                "materielInfo": {"materiel": "M002"},
                            },
                        ]
                    },
                },
            )
        raise AssertionError(f"unexpected path: {request.url.path}")

    client = BusinessSystemClient(
        base_url="https://erp.example/api",
        token="test-token",
        transport=httpx.MockTransport(handler),
    )

    result = client.query_purchase_order("POA20260428005")

    assert [request.url.path for request in seen] == [
        "/api/purchaseOrder/info",
        "/api/purchaseOrder/billDetail/page",
    ]
    assert result.order["purchaseWeight"] == 1234.5
    assert result.details[0]["purchaseWeight"] == 500
    assert result.details[1]["materiel"] == "M002"


def test_business_client_uses_order_details_when_detail_page_fails():
    from plugins.qishuian_assistant.business_api import BusinessSystemClient

    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/api/purchaseOrder/info":
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "message": "SUCCESS",
                    "data": {
                        "purchaseOrderNumber": "POA20260428005",
                        "purchaseWeight": None,
                        "statusKey": "DRAFT",
                        "supplierName": "梁霖",
                        "orderDetails": [
                            {
                                "purchaseOrderDetailNumber": "POD1",
                                "orderWeight": 12.5,
                                "material": "J2600000490",
                                "materialTypeName": "测试纱线",
                                "purchaseDate": "2026-05-01",
                                "demandNumber": "PD1",
                                "taskNumber": "TASK1",
                            },
                            {
                                "purchaseOrderDetailNumber": "POD2",
                                "settlementWeightKg": "7.5",
                                "material": "J2600000491",
                            },
                        ],
                    },
                },
            )
        if request.url.path == "/api/purchaseOrder/billDetail/page":
            return httpx.Response(404, json={"code": 404, "message": "not found"})
        raise AssertionError(f"unexpected path: {request.url.path}")

    client = BusinessSystemClient(
        base_url="https://erp.example/api",
        token="test-token",
        transport=httpx.MockTransport(handler),
    )

    result = client.query_purchase_order("POA20260428005")

    assert [request.url.path for request in seen] == [
        "/api/purchaseOrder/info",
        "/api/purchaseOrder/billDetail/page",
    ]
    assert result.order["purchaseWeight"] == 20.0
    assert result.order["statusKey"] == "DRAFT"
    assert result.details[0]["purchaseWeight"] == 12.5
    assert result.details[0]["materiel"] == "J2600000490"
    assert result.details[0]["materielName"] == "测试纱线"
    assert result.details[0]["deliveryDate"] == "2026-05-01"
    assert "orderDetails" in (result.detail_error or "")


def test_business_client_requires_base_url_and_token():
    from plugins.qishuian_assistant.business_api import (
        BusinessSystemClient,
        BusinessSystemNotConfigured,
    )

    with pytest.raises(BusinessSystemNotConfigured, match="QISHUIAN_SYSTEM_API_BASE_URL"):
        BusinessSystemClient(token="token").query_purchase_order("POA20260428005")

    with pytest.raises(BusinessSystemNotConfigured, match="QISHUIAN_SYSTEM_API_TOKEN"):
        BusinessSystemClient(base_url="https://erp.example").query_purchase_order(
            "POA20260428005"
        )


def test_purchase_order_tool_extracts_order_number_and_keeps_detail_failure(
    monkeypatch,
):
    from plugins.qishuian_assistant import tools

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def query_purchase_order(self, purchase_order_number):
            assert purchase_order_number == "POA20260428005"
            return tools.PurchaseOrderQueryResult(
                order={
                    "purchaseOrderNumber": purchase_order_number,
                    "purchaseWeight": 1234.5,
                    "statusKey": "DRAFT",
                    "supplierName": "测试供应商",
                },
                details=[],
                detail_error="业务系统明细查询失败: HTTP 500",
            )

    monkeypatch.setenv("QISHUIAN_KB_ROOT", str(Path.cwd()))
    monkeypatch.setenv("QISHUIAN_SYSTEM_API_BASE_URL", "https://erp.example/api")
    monkeypatch.setenv("QISHUIAN_SYSTEM_API_TOKEN", "test-token")
    monkeypatch.setenv("QISHUIAN_ALLOWED_USERS", "allowed")
    monkeypatch.setattr(tools, "BusinessSystemClient", FakeClient)

    payload = json.loads(
        tools.handle_qishuian_purchase_order_query(
            {
                "query": "POA20260428005订单重量是多少",
                "user_id": "wecom:user:allowed",
            }
        )
    )

    assert payload["success"] is True
    assert payload["purchase_order_number"] == "POA20260428005"
    assert payload["order"]["purchaseWeight"] == 1234.5
    assert payload["order"]["statusKey"] == "DRAFT"
    assert "明细" in payload["detail_warning"]
    assert payload["source"] == "business_system:/purchaseOrder/info"


def test_purchase_order_tool_does_not_require_kb_config(monkeypatch):
    from plugins.qishuian_assistant import tools

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def query_purchase_order(self, purchase_order_number):
            return tools.PurchaseOrderQueryResult(
                order={
                    "purchaseOrderNumber": purchase_order_number,
                    "purchaseWeight": 1,
                },
                details=[],
            )

    monkeypatch.delenv("QISHUIAN_KB_ROOT", raising=False)
    monkeypatch.delenv("QISHUIAN_KB_INDEX_PATH", raising=False)
    monkeypatch.setenv("QISHUIAN_SYSTEM_API_BASE_URL", "https://erp.example/api")
    monkeypatch.setenv("QISHUIAN_SYSTEM_API_TOKEN", "test-token")
    monkeypatch.setattr(tools, "BusinessSystemClient", FakeClient)

    payload = json.loads(
        tools.handle_qishuian_purchase_order_query(
            {"purchase_order_number": "POA20260428005"}
        )
    )

    assert payload["success"] is True
    assert payload["order"]["purchaseWeight"] == 1


def test_purchase_order_tool_rejects_missing_order_and_unauthorized_user(monkeypatch):
    from plugins.qishuian_assistant.tools import handle_qishuian_purchase_order_query

    monkeypatch.setenv("QISHUIAN_KB_ROOT", str(Path.cwd()))
    monkeypatch.setenv("QISHUIAN_SYSTEM_API_BASE_URL", "https://erp.example/api")
    monkeypatch.setenv("QISHUIAN_SYSTEM_API_TOKEN", "test-token")
    monkeypatch.setenv("QISHUIAN_ALLOWED_USERS", "allowed")

    missing = json.loads(
        handle_qishuian_purchase_order_query(
            {"query": "订单重量是多少", "user_id": "allowed"}
        )
    )
    assert "POA20260428005" in missing["error"]

    denied = json.loads(
        handle_qishuian_purchase_order_query(
            {"purchase_order_number": "POA20260428005", "user_id": "blocked"}
        )
    )
    assert denied["error"] == "Qishuian assistant access denied for this user"


def test_plugin_registers_kb_tool_with_required_env():
    from plugins.qishuian_assistant import register

    class FakeContext:
        def __init__(self):
            self.tools = []

        def register_tool(self, **kwargs):
            self.tools.append(kwargs)

    ctx = FakeContext()

    register(ctx)

    assert {tool["name"] for tool in ctx.tools} == {
        "qishuian_kb_search",
        "qishuian_purchase_order_query",
    }
    by_name = {tool["name"]: tool for tool in ctx.tools}
    assert by_name["qishuian_kb_search"]["toolset"] == "qishuian_assistant"
    assert by_name["qishuian_kb_search"]["requires_env"] == [
        "QISHUIAN_KB_INDEX_PATH or QISHUIAN_KB_ROOT"
    ]
    assert by_name["qishuian_purchase_order_query"]["requires_env"] == [
        "QISHUIAN_SYSTEM_API_BASE_URL",
        "QISHUIAN_SYSTEM_API_TOKEN",
    ]


def test_plugin_manager_discovers_qishuian_backend():
    from hermes_cli.plugins import PluginManager

    manager = PluginManager()
    manager.discover_and_load()

    loaded = manager._plugins["qishuian_assistant"]
    assert loaded.enabled is True
    assert loaded.manifest.kind == "backend"
    assert "qishuian_kb_search" in loaded.tools_registered
    assert "qishuian_purchase_order_query" in loaded.tools_registered


def test_wecom_toolset_includes_qishuian_assistant_tool():
    from hermes_cli.plugins import PluginManager
    from toolsets import resolve_toolset

    manager = PluginManager()
    manager.discover_and_load()

    tools = resolve_toolset("hermes-wecom")
    assert "qishuian_kb_search" in tools
    assert "qishuian_purchase_order_query" in tools
