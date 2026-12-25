<div align="center">
  <h1>gdrive-research-hub (<code>grh</code>)</h1>
  <p><strong>零 API 费个人研究库：将本地 PKM 笔记与多源情报无损编译为原生 Google Docs + 原始高清媒体并同步至 Google Drive，供 Gemini App 与 NotebookLM 协同深度研究。</strong></p>
  <p>
    <a href="README.md"><strong>English</strong></a> &nbsp;|&nbsp; <strong>简体中文</strong>
  </p>
  <p>
    <a href="https://github.com/deuxmille/gdrive-research-hub/actions/workflows/ci.yml"><img src="https://github.com/deuxmille/gdrive-research-hub/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-248a3d.svg" alt="MIT 许可证" /></a>
    <img src="https://img.shields.io/badge/Python-3.11%2B-3776ab.svg" alt="Python 3.11+" />
    <img src="https://img.shields.io/badge/%E9%BB%98%E8%AE%A4_API_%E8%B4%B9%E7%94%A8-%C2%A50-0071e3.svg" alt="零 API 费" />
    <a href="https://afdian.com/a/deuxmille"><img src="https://img.shields.io/badge/%E7%88%B1%E5%8F%91%E7%94%B5_Afdian-deuxmille-946ce6.svg" alt="爱发电" /></a>
  </p>
</div>

*项目简称 `grh` —— 致敬广义黎曼猜想（Grand Riemann Hypothesis）：将分散在各处的研究信号统一收敛到同一个结构化云端研究空间。*

---

## 为什么做 `grh`？

大多数 AI 知识库项目要么按 Token 烧昂贵的 RAG API 费用，要么把一堆零散原始 `.md` 直接丢进网盘，导致 Gemini App 与 NotebookLM 难以精准检索和引用。

`grh` 在**本地优先 PKM（Obsidian / Markdown）**与**订阅制云端深度推理（Gemini App / Deep Research / NotebookLM）**之间架起桥梁：

1. **默认零 API 费（`--no-llm`）** —— 确定性噪声过滤、中英双语（`EN <-> ZH`）BM25 + 同义词表匹配与批量编译 100% 本地完成；重度跨文档推理完全交给你已有的 Gemini App / NotebookLM 订阅。也支持可选的 `--use-llm` 结构化 JSON 打分（兼容 OpenAI / Gemini 接口）。
2. **HTML -> 原生 Google Docs + 自动分卷** —— 通过 `rclone` 将 Markdown（含 YAML frontmatter、GFM 表格、代码块）渲染为整洁 HTML 并导入为原生 Google Docs（`00_Index/`、`05_Intel_Batches/`、`06_Entity_Dossiers/`）；超过 Google Docs 转换体积限制（默认 `900 KB`）的文档会自动切分为可导航的 `_part1..N` 分卷。
3. **双轨无损媒体交付** —— 提取原始高清图片（如 X 平台 `name=orig`，零压缩不降质），双轨并行交付：Google Docs 内嵌入清晰预览图方便人类阅读，同时在同级 `media/` 目录保留原始未改动二进制图片供多模态 AI 细查。
4. **严格只读 PKM + DLP 出站门禁 + 不覆盖回流** —— 本地知识库的 `05_Resources`、`00_Meta`、`02_Daily` 目录严格只读。任何文件上传前，`grh cloud sync` 强制执行声明式 `forbidden_sources` 规则并扫描密钥/敏感信息；云端完成的报告通过 `grh pull` 以独占创建模式（`open("x")` + 时间戳防撞名）安全回流至 `01_Inbox/`。
5. **领域无关、预设可插拔** —— 内置通用 AI / 系统 / 数据方法词表（`config/synonym_glossary.example.yaml`）与 9 域云端分类法（`config/cloud_taxonomy.example.yaml`），并支持在 `presets/` 挂载垂直领域词包（如 `presets/quant_infra/`）。

---

## 系统架构

```text
多源采集器 (doc_local [pypdf/md/txt] | web_article | github_ecosystem | 可选 x_cdp + media)
    │
    ▼  统一数据契约：IntelItem + MediaAsset / IntelThread / EntityProfile（零有损压缩）
确定性规则过滤器 & 可选 JSON 打分器 (scoring/rule_filter.py -> 默认 --no-llm)
    │
    ▼  只读 PKM 桥接 (pkm_bridge/guard.py + indexer.py + 中英双语 BM25 matcher.py)
批次编译器 & 人物档案库 (bundler/compiler.py：>250KB 自动分卷 + media/ + source_registry.csv)
    │
    ▼  DLP 门禁 & rclone 发布器 (cloud_library.py + publisher/gdrive.py：HTML->GDoc + 原始 media/)
Google Drive (`${RCLONE_REMOTE}:Research_Cloud/`)
    ├── 00_Index/              # master_catalog（分卷 GDocs）+ taxonomy_map + source_registry（GSheet）
    ├── 01_Research/           # 从本地 PKM 精选的核心研究笔记
    ├── 02_Engineering/        # 工程规格、基准评测与架构笔记
    ├── 03_Case_Studies/       # 深度案例分析与复盘报告
    ├── 04_External_Library/   # 外部剪藏与精选参考资料
    ├── 05_Intel_Batches/      # <YYYY-MM-DD>_<slug>/00_BATCH_BUNDLE(_partN) + batch_manifest + media/
    ├── 06_Entity_Dossiers/    # 按作者增量沉淀的实体档案 + media/
    ├── 07_Archive/            # 历史报告与归档会话
    └── 08_Gemini_Workspace/   # Gemini App 产出的报告 -> `grh pull` -> 01_Inbox/
```

---

## 快速上手

### 环境要求

- Python **3.11+**（已在 **3.12** 验证）与 [`uv`](https://docs.astral.sh/uv/)
- 已配置 Google Drive remote 的 [`rclone`](https://rclone.org/)（请务必将 `rclone.conf` 存放在本仓库**外部**）
- 可选：Chrome 或 Edge（仅用于 `web_article` 回退或可选 `x_cdp` 采集）

### 1. 安装

```bash
git clone https://github.com/deuxmille/gdrive-research-hub.git
cd gdrive-research-hub
uv sync
```

### 2. 配置环境变量与本地规则

复制示例配置（所有真实配置文件均已被 `.gitignore` 忽略）：

```powershell
# PowerShell（macOS/Linux 请将 $env: 替换为 export）
$env:RCLONE_CONFIG = "/path/outside/repo/rclone.conf"
$env:RCLONE_REMOTE = "gdrive"
$env:PKM_ROOT      = "/path/to/your/obsidian-vault"
```

按需定制本地配置：
- `config/config.yaml`（复制自 `config/config.example.yaml`）
- `config/cloud_taxonomy.yaml`（复制自 `config/cloud_taxonomy.example.yaml`）
- `config/synonym_glossary.yaml`（复制自 `config/synonym_glossary.example.yaml`，或使用 `presets/quant_infra/synonym_glossary.yaml`）
- `config/watchlist.yaml`（复制自 `config/watchlist.example.yaml`）

### 3. 环境自检（`doctor`）

```bash
uv run grh doctor
```

自动检查 Python 依赖、PKM 只读边界、`rclone` 连通性、可选浏览器 CDP 端口及可选 LLM 接口。

### 4. 精选、DLP 审计并同步本地 PKM 至 Google Drive（`cloud`）

```bash
# 模拟演练：预览分类映射、禁传路径门禁与 DLP 扫描（不写远端）
uv run grh cloud sync --dry-run

# 全量同步 + 自动分卷生成 master_catalog 与 taxonomy_map Google Docs
uv run grh cloud sync

# 浏览云端目录树、双语索引搜索或按需拉取单篇笔记
uv run grh cloud tree 01_Research --max-depth 2
uv run grh cloud search "hybrid search"
uv run grh cloud fetch "01_Research/core/my_note.md"
```

### 5. 多源情报批次入库（`ingest`）

```bash
uv run grh ingest \
  --slug rag_reranking_study \
  --urls "https://blog.example.com/hybrid-search" "./papers/retrieval_eval.pdf" \
  --baseline "research/retrieval_baseline.md" \
  --max-hops 1
```

默认开启零 LLM 规则打分与无损原图下载；可按需传入 `--use-llm`、`--no-media`、`--no-upload` 或 `--dry-run-hop0`。

### 6. 可选 X 关注清单与一键归档（`watchlist` / `grab`）

首次使用需启动独立隔离浏览器配置（同一登录态只需启动一次）：

```powershell
.\scripts\start_browser_cdp.ps1
```

管理关注作者并增量零 LLM 刷新：

```bash
uv run grh watchlist add @alice_research @bob_systems --category ai_research --priority high --note "Core benchmarks"
uv run grh watchlist list
uv run grh watchlist refresh --no-llm --max-hops 1

# 一键归档（主页 + 回复 + 二跳上下文 + 无损原图 + 关联 GitHub 仓库）
uv run grh grab https://x.com/alice_research --note "AI eval"
```

PowerShell 快捷脚本：

```powershell
pwsh -NoProfile -File .\scripts\xgrab.ps1 https://x.com/alice_research "AI eval" --json-digest
```

### 7. 将云端完成的报告安全回流到本地收件箱（`pull`）

```bash
# 预览 08_Gemini_Workspace/ 中的新报告
uv run grh pull --dry-run

# 带 YAML frontmatter 拉回 ${PKM_ROOT}/01_Inbox/（绝不覆盖现有笔记）
uv run grh pull --source-batch "2026-12-20_rag_reranking_study"
```

---

## 领域预设与测试

- **领域词表预设**：参考 [`presets/quant_infra/`](presets/quant_infra/README.md)（内含 42 组中英双语量化/低延迟系统词表样例，可直接挂入 `paths.glossary_path`）。
- **运行测试**：
  ```bash
  uv run pytest -v
  ```
  全部测试基于临时目录（`tmp_path`）与合成样例运行，无需真实知识库、浏览器会话或云端凭据。

---

## 免责声明与合规说明

- **可选 X/Twitter CDP 采集模块**：`x_cdp`、`watchlist` 与 `grab` 仅面向用户本人已登录的本地隔离 Chrome/Edge 配置，用于个人研究归档。自动化访问可能与第三方平台服务条款存在冲突或触发频率限制，请使用者自行评估合规性并尊重原作者版权，严禁二次分发抓取内容。
- **无担保声明**：本项目基于 MIT 许可证按“现状”提供，不附带任何明示或暗示担保。

---

## 开源协议

[MIT](LICENSE) —— 全部运行时依赖均采用宽松开源协议（MIT / BSD / Apache-2.0 / MPL-2.0），PDF 提取使用 BSD-3-Clause 的 `pypdf`（无 GPL/AGPL 传染依赖）。

---

## 作者更多开源项目（`deuxmille`）

- **[`fotoshelf-core`](https://github.com/deuxmille/fotoshelf-core)** *（Rust · MIT）* —— 驱动 FotoShelf 的纯 Rust、零联网、只复制照片与视频整理核心引擎（SHA-256 去重、29,078 城离线地理包、NTFS/APFS 硬链接视图）。
- **[`grepos`](https://github.com/deuxmille/grepos)** *（Node.js · MIT）* —— 零服务端 `.mailbox/` 多仓库异步研发工作流 CLI、Antigravity 原生钩子、Sidecar 自动唤醒与 `ProgressGate` 熔断器。

<!-- AFDIAN_SUPPORT:START:zh -->
---

## 支持与创作者主页（爱发电）

[![爱发电 Afdian](https://img.shields.io/badge/%E7%88%B1%E5%8F%91%E7%94%B5_Afdian-deuxmille-946ce6?style=for-the-badge)](https://afdian.com/a/deuxmille)

如果这个开源项目对你有帮助，欢迎通过 **爱发电（微信 / 支付宝）** 支持持续开发：

- **爱发电创作者主页**：[https://afdian.com/a/deuxmille](https://afdian.com/a/deuxmille)
<!-- AFDIAN_SUPPORT:END:zh -->
