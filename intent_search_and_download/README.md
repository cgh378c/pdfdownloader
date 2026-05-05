# Intent Search & Download

一体化的意图搜索 + PDF 下载服务，所有 HTTP 路由都集中在 `api.py` 里。

## 模块组织

```
intent_search_and_download/
├── api.py              # Flask 服务（所有 HTTP 路由）
├── searcher.py         # 意图搜索（PubMed + LLM 生成检索句 + Crossref）
├── pdf_downloader.py   # PDF 下载器（Europe PMC / NCBI PMC 浏览器兜底）
├── find_pmcid.py       # PMID/DOI → PMCID 多通道解析
├── literature.py       # 共用的 Literature 数据类
├── requirements.txt
└── README.md
```

## 安装

```bash
pip install -r requirements.txt
python -m playwright install --with-deps chromium
```

## 环境变量

| 变量 | 说明 |
| --- | --- |
| `NCBI_API_KEY` | PubMed API Key（建议配置，否则限速更严） |
| `AZURE_OPENAI_API_KEY` | Azure OpenAI 密钥；为空时用关键词兜底生成检索句 |
| `AZURE_OPENAI_ENDPOINT` | 默认 `https://athena13.openai.azure.com/` |
| `AZURE_OPENAI_DEPLOYMENT` | 默认 `gpt-5` |
| `AZURE_OPENAI_API_VERSION` | 默认 `2024-12-01-preview` |
| `PDFDOWNLOADER_DOWNLOAD_DIR` | PDF 下载目录，默认 `./downloads` |
| `PDFDOWNLOADER_MAX_WORKERS` | 批量下载默认并发数，默认 `1` |
| `PDFDOWNLOADER_MAX_WORKERS_LIMIT` | 单请求允许的最大并发数，默认 `8` |
| `INTENT_SEARCH_PORT` | 服务监听端口，默认 `5000` |

## 启动

开发：

```bash
python api.py
```

生产（推荐）：

```bash
gunicorn -w 1 -t 600 -b 0.0.0.0:5000 api:app
```

> 由于 PDF 下载器在进程内是单例（共享 Playwright profile），建议 worker 数为 1。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/health` | 健康检查 |
| `POST` | `/api/search` | 意图搜索（自然语言 → PubMed 文献列表） |
| `POST` | `/api/search/pmid` | 通过 PMID 取单篇 |
| `POST` | `/api/search/doi` | 通过 DOI 取单篇（Crossref） |
| `POST` | `/api/download/single` | 下载单篇 PDF |
| `POST` | `/api/download` | 批量下载，可直接转发 `/api/search` 的响应 |
| `GET` | `/api/files/<filename>` | 取回已生成的 PDF 文件 |

### 串联示例

```python
import requests
from pathlib import Path

BASE = "http://localhost:5000"

search = requests.post(
    f"{BASE}/api/search",
    json={"intent": "pancreatic cancer immunotherapy", "max_results": 5},
    timeout=300,
).json()

download = requests.post(
    f"{BASE}/api/download",
    json={"literatures": search["results"], "max_workers": 2},
    timeout=1800,
).json()

out_dir = Path("./pdfs")
out_dir.mkdir(exist_ok=True)
for item in download["results"]:
    if not item["success"]:
        continue
    pdf = requests.get(f"{BASE}/api/files/{item['pdf_filename']}", timeout=120)
    pdf.raise_for_status()
    (out_dir / item["pdf_filename"]).write_bytes(pdf.content)
```

## 与原代码的对应关系

| 原文件 | 现位置 | 备注 |
| --- | --- | --- |
| `pdfdownloader/pdfdownloaderbase.py` (LLM + PubMed) | `searcher.py` | 删除了 PDF 下载、OA 分类、Semantic Scholar、Google Scholar、Unpaywall、期刊抓取 |
| `pdfdownloader/intent_search_api.py` | `api.py`（搜索路由部分） | |
| `pdfdownloader/ultimate_downloader/pdf_downloader.py` | `pdf_downloader.py` | 改了 `Literature` import |
| `pdfdownloader/ultimate_downloader/find_pmcid.py` | `find_pmcid.py` | 原样复制 |
| `pdfdownloader/ultimate_downloader/literature_searcher.py` | 已删除 | 搜索功能改由 `searcher.py` 承担 |
| `pdfdownloader/ultimate_downloader/run_search.py` | 已删除 | CLI 入口不在新设计中 |
