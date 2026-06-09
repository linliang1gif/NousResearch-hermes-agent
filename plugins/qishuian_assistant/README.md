# Qishuian Assistant

Bundled business assistant plugin for the 蓝点新生 / 企税安 internal AI
assistant. It exposes knowledge-base search and read-only purchase-order
queries as Hermes tools while the existing WeCom gateway adapters keep handling
Enterprise WeChat message delivery.

## Phase 1 Scope

- Search an external JSON knowledge index.
- Return matched snippets with source paths and optional local image paths.
- Enforce plugin-level user allowlist before reading the knowledge base.
- Query purchase-order weight and line details from the read-only business
  system API.
- Keep private knowledge data, generated indexes, images, logs, and secrets
  outside the Git repository.

Screenshot automation, public-account scripts, comment reply automation, and
write-capable business-system API calls are intentionally left for later
phases.

## Environment

Required:

```powershell
$env:QISHUIAN_KB_ROOT = "G:\知识库"
```

The runtime search path is the managed offline index under:

```powershell
G:\知识库\99_索引配置\qishuian_kb_index.json
```

For compatibility with generated JSON indexes, an explicit index file is also
accepted:

```powershell
$env:QISHUIAN_KB_INDEX_PATH = "G:\知识库\99_索引配置\qishuian_kb_index.json"
```

Optional:

```powershell
$env:QISHUIAN_KB_IMAGE_DIR = "G:\知识库\qishuian_imgs\word\media"
$env:QISHUIAN_INTERFACE_DOCS_DIR = "G:\接口"
$env:QISHUIAN_ALLOWED_USERS = "zhangsan,lisi,wecom:user:wangwu"
$env:QISHUIAN_SYSTEM_API_BASE_URL = "https://internal.example/api"
$env:QISHUIAN_SYSTEM_API_TOKEN = "replace-with-bearer-token"
```

`QISHUIAN_ALLOWED_USERS` is a plugin-level allowlist. Hermes gateway allowlists
such as `WECOM_ALLOWED_USERS` still apply before messages reach the agent.

## Knowledge Sources

`QISHUIAN_KB_ROOT` points at the managed knowledge-base root. Runtime question
answering never scans this directory. It only reads the offline JSON index in
`99_索引配置`.

The managed layout is:

- `00_正式知识库_可检索`: only business-confirmed documents enter the index.
- `01_待整理资料_不检索`: drafts and materials pending review.
- `02_媒体素材_不直接检索`: images and videos; index OCR/descriptions only.
- `03_压缩包归档_不直接检索`: archives; extract and review before indexing.
- `04_历史归档_默认不检索`: old versions and historical materials.
- `99_索引配置`: generated index and manifest files.

Allowed indexed file types are `.docx`, `.pdf`, `.xlsx`, `.csv`, `.md`, and
`.txt`. Images, videos, archives, executables, temporary files, and backups are
not indexed directly.

Build or refresh the offline index after formal documents are added:

```powershell
D:\python311\python.exe scripts\qishuian_build_kb_index.py --kb-root "G:\知识库"
```

`QISHUIAN_INTERFACE_DOCS_DIR` remains available for business API development,
but interface documents are not mixed into knowledge-base search.

## JSON Index Format

The current adapter accepts the JSON shape used by the original local
`search_kb.py` script:

```json
[
  {
    "title": "订单查询流程",
    "content": "员工可以在 ERP 系统中按客户名称查询订单状态。",
    "source": "01_系统操作手册/订单查询.md",
    "images": ["order.png"]
  }
]
```

Images are resolved relative to `QISHUIAN_KB_IMAGE_DIR`. If an image filename is
missing its exact extension, the plugin tries `.png`, `.jpeg`, and `.jpg`.

## Tools

`qishuian_kb_search`

Parameters:

- `query`: required question or keyword string.
- `user_id`: optional Enterprise WeChat or Hermes user id for plugin-level
  allowlist checks.
- `top_k`: optional maximum result count, clamped to 1-10.

The tool returns JSON with `success`, `query`, `results`, and a no-hit
`message` when the knowledge base has no relevant match.

`qishuian_purchase_order_query`

Parameters:

- `purchase_order_number`: optional purchase order number, for example
  `POA20260428005`.
- `query`: optional original employee message. The tool can extract a POA order
  number from text such as `POA20260428005订单重量是多少`.
- `user_id`: optional Enterprise WeChat or Hermes user id for plugin-level
  allowlist checks.

The tool calls `POST /purchaseOrder/info` and
`POST /purchaseOrder/billDetail/page` with `Authorization: Bearer ...`.
It returns the order weight, status, supplier, shipper, submitter, and line
details. If the detail call fails but the main order call succeeds, the tool
still returns the main order and includes `detail_warning`.
