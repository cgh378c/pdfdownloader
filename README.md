# 文献检索与 PDF 下载器

通过 PubMed 和 Semantic Scholar 检索文献，按 PMID 或 DOI 查找可公开访问的 PDF。下载器会尝试出版社、PMC 开放数据和机构仓储等来源。下载结果包含状态、本地路径、文件大小、耗时、错误信息，以及可用时的 PMC 阅读链接。

## 安装

在仓库根目录运行以下命令。示例使用 Python 3.12。

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

Windows PowerShell 使用 `.venv\Scripts\Activate.ps1` 激活环境。

## 按 PMID 下载

将以下代码保存为仓库根目录下的 `demo.py`，运行 `python demo.py`。示例需要联网，可匿名运行。下载成功后，文件保存在当前目录的 `downloads/` 下。

```python
from pdfdownloader.pdf_api import create_api

api = create_api({"pdf_download_dir": "downloads"})
try:
    result = api.download_by_pmid("24194960")
    if result.success:
        print(result.file_path, result.file_size)
    else:
        print(result.status, result.error)
        if result.pmc_url:
            print(result.pmc_url)
finally:
    api.close()
```

按 DOI 下载可调用 `api.download_by_doi("10.1371/journal.pone.0079166")`。检索可调用 `api.search("medical education", max_results=5)`。检索服务限流或来源缺少公开文件时，下载可能失败。调用方可以用 `result.to_dict()` 获取结构化结果。

## 异步调用

```python
import asyncio
from pdfdownloader.pdf_api import create_async_api

async def main():
    async with create_async_api({"pdf_download_dir": "downloads"}, max_workers=2) as api:
        result = await api.download_by_pmid("35193554")
        print(result.to_dict())

asyncio.run(main())
```

异步接口使用线程池执行同步下载。退出上下文时会等待已启动的工作结束。分块重试要求服务器提供可靠的版本标识，必要时会重新获取整个文件。文件头和传输长度检查无法识别所有 PDF 内部损坏。

## 可选配置

运行 Python 前，在当前进程环境或密钥管理器中设置所需变量。缺少模型配置时，检索式生成会使用规则。应用直接读取进程环境，单独创建 `.env` 文件需由启动工具加载。

| 变量 | 用途 |
| --- | --- |
| `NCBI_API_KEY` | PubMed 请求，可通过 `create_api` 的 `ncbi_api_key` 参数覆盖 |
| `SEMANTICSCHOLAR_ACCESS_KEY` | Semantic Scholar 请求 |
| `PDFDOWNLOADER_LLM_PROVIDER` | 检索式生成服务，可选 `azure`（默认）或 `deepseek` |
| `AZURE_OPENAI_ENDPOINT`、`AZURE_OPENAI_API_KEY` | Azure 资源端点和密钥，需要同时配置 |
| `AZURE_OPENAI_DEPLOYMENT`、`AZURE_OPENAI_API_VERSION` | 部署名和接口版本，按实际 Azure 资源设置 |
| `DEEPSEEK_API_KEY`、`DEEPSEEK_MODEL` | 使用 DeepSeek 时配置密钥，模型名可选 |

如密钥曾被提交到版本库，请在服务端撤销或轮换旧密钥，并更新本机环境。避免将凭据、包含请求参数的日志或下载缓存提交到 Git。

## 离线测试

```sh
python tests/run.py
```

测试使用模拟响应和本地临时目录，覆盖导入顺序、匿名配置、检索式、来源选择、文件完整性、中断重试、线程与进程并发。GitHub Actions 在推送和拉取请求时运行同一命令。测试依赖随 `requirements.txt` 安装。

## 代码入口

- [pdf_api.py](pdfdownloader/pdf_api.py) 提供同步和异步接口。
- [pdfdownloaderbase.py](pdfdownloader/pdfdownloaderbase.py) 定义文献数据结构、检索器和检索式生成器。
- [robust_pdf_downloader.py](pdfdownloader/robust_pdf_downloader.py) 管理来源选择、下载、校验和缓存。
- [alternative_pdf_sources.py](alternative_pdf_sources.py) 提供 DOAJ 和 Europe PMC 等备用来源。
- [example_api_usage.py](pdfdownloader/example_api_usage.py) 提供更多联网示例。
