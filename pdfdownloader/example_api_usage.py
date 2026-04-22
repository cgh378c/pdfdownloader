#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
PDF下载器API使用示例
展示如何使用pdf_api模块进行文献搜索、下载和统计
"""

import os
import sys
import logging
import asyncio

# 添加当前目录到路径
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from pdf_api import (
    PDFDownloaderAPI,
    AsyncPDFDownloaderAPI,
    create_api,
    create_async_api
)


def setup_logging():
    """配置日志"""
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s',
        handlers=[
            logging.StreamHandler(sys.stdout)
        ]
    )


def print_separator(title: str):
    """打印分隔线"""
    print(f"\n{'='*20} {title} {'='*20}")


# ============== 示例1: 基本搜索 ==============

def example_basic_search():
    """示例: 基本文献搜索"""
    print_separator("基本文献搜索")

    # 配置
    config = {
        "pdf_download_dir": "api_downloads",
        "ncbi_api_key": "1a24b514e8f210e4c1b91e0cf50602055408",
        "rate_limit": 2.0
    }

    # 创建API实例
    api = PDFDownloaderAPI(config)

    # 搜索文献
    print("搜索关键词: pancreatic tumor")
    result = api.search("pancreatic tumor", max_results=5)

    # 显示结果
    print(f"搜索成功: {result.success}")
    print(f"找到文献: {result.total_count} 篇")
    print(f"搜索耗时: {result.search_time:.2f} 秒")
    print(f"来源统计: {result.sources}")

    # 显示文献列表
    if result.papers:
        print("\n文献列表:")
        for i, paper in enumerate(result.papers[:3], 1):
            title = paper.title[:60] + "..." if len(paper.title) > 60 else paper.title
            print(f"  {i}. {title}")
            if paper.doi:
                print(f"     DOI: {paper.doi}")

    api.close()
    return result


# ============== 示例2: 通过DOI下载 ==============

def example_download_by_doi():
    """示例: 通过DOI下载PDF"""
    print_separator("通过DOI下载")

    config = {
        "pdf_download_dir": "api_downloads",
        "ncbi_api_key": "1a24b514e8f210e4c1b91e0cf50602055408",
        "rate_limit": 2.0
    }

    api = PDFDownloaderAPI(config)

    # 下载指定DOI的文献
    doi = "10.1186/s13045-024-01561-6"
    print(f"下载DOI: {doi}")

    result = api.download_by_doi(doi)

    print(f"下载成功: {result.success}")
    print(f"下载状态: {result.status}")
    if result.file_path:
        print(f"文件路径: {result.file_path}")
        print(f"文件大小: {result.file_size} 字节")
    if result.error:
        print(f"错误信息: {result.error}")

    api.close()
    return result


# ============== 示例3: OA分类 ==============

def example_oa_classification():
    """示例: OA状态分类"""
    print_separator("OA状态分类")

    config = {
        "pdf_download_dir": "api_downloads",
        "ncbi_api_key": "1a24b514e8f210e4c1b91e0cf50602055408",
        "rate_limit": 2.0
    }

    api = PDFDownloaderAPI(config)

    # 先搜索文献
    search_result = api.search("machine learning cancer", max_results=5)

    if search_result.papers:
        print(f"对 {len(search_result.papers)} 篇文献进行OA分类...\n")

        # 批量分类
        oa_results = api.classify_oa_batch(search_result.papers)

        # 统计结果
        oa_count = sum(1 for r in oa_results if r.is_open_access)
        print(f"OA文献: {oa_count}/{len(oa_results)}")

        # 显示详情
        for paper, oa_status in zip(search_result.papers, oa_results):
            title = paper.title[:50] + "..." if len(paper.title) > 50 else paper.title
            status_icon = "[OA]" if oa_status.is_open_access else "[--]"
            print(f"  {status_icon} {title}")
            if oa_status.pdf_url:
                print(f"       PDF: {oa_status.pdf_url[:60]}...")

    api.close()


# ============== 示例4: 批量下载 ==============

def example_batch_download():
    """示例: 批量下载PDF"""
    print_separator("批量下载")

    config = {
        "pdf_download_dir": "api_downloads",
        "ncbi_api_key": "1a24b514e8f210e4c1b91e0cf50602055408",
        "rate_limit": 2.0
    }

    api = PDFDownloaderAPI(config)

    # 定义要下载的文献
    identifiers = [
        {"type": "doi", "id": "10.1186/s13045-024-01561-6"},
        {"type": "doi", "id": "10.3390/biom11081170"},
        {"type": "pmid", "id": "34579788"},
    ]

    print(f"批量下载 {len(identifiers)} 篇文献...")

    # 执行批量下载
    results = api.batch_download(identifiers)

    # 统计结果
    success_count = sum(1 for r in results if r.success)
    print(f"\n下载完成: {success_count}/{len(results)} 成功")

    # 显示详情
    for item, result in zip(identifiers, results):
        status_icon = "[OK]" if result.success else "[X]"
        print(f"  {status_icon} {item['type'].upper()}: {item['id']}")
        if result.error:
            print(f"       错误: {result.error}")

    api.close()


# ============== 示例5: 获取统计信息 ==============

def example_get_statistics():
    """示例: 获取下载统计"""
    print_separator("下载统计")

    config = {
        "pdf_download_dir": "api_downloads",
        "ncbi_api_key": "1a24b514e8f210e4c1b91e0cf50602055408",
        "rate_limit": 2.0
    }

    api = PDFDownloaderAPI(config)

    # 先执行一些下载操作
    api.search_and_download("immunotherapy", max_results=3)

    # 获取统计信息
    stats = api.get_statistics()

    print("下载统计信息:")
    print(f"  总下载数: {stats.total_downloads}")
    print(f"  成功下载: {stats.successful_downloads}")
    print(f"  失败下载: {stats.failed_downloads}")
    print(f"  跳过下载: {stats.skipped_downloads}")
    print(f"  成功率: {stats.success_rate:.2%}")
    print(f"  网络质量: {stats.network_quality}")

    # 显示策略统计
    if stats.strategy_stats:
        print("\n策略统计:")
        for strategy, data in stats.strategy_stats.items():
            if strategy != "_overall" and isinstance(data, dict):
                attempts = data.get("attempts", 0)
                successes = data.get("successes", 0)
                rate = data.get("success_rate", 0)
                print(f"  {strategy}: {successes}/{attempts} ({rate*100:.1f}%)")

    api.close()


# ============== 示例6: 搜索并下载 ==============

def example_search_and_download():
    """示例: 一站式搜索并下载"""
    print_separator("搜索并下载")

    config = {
        "pdf_download_dir": "api_downloads",
        "ncbi_api_key": "1a24b514e8f210e4c1b91e0cf50602055408",
        "rate_limit": 2.0
    }

    api = PDFDownloaderAPI(config)

    # 搜索并下载
    print("搜索关键词: deep learning diagnosis")
    result = api.search_and_download("deep learning diagnosis", max_results=5)

    print(f"操作成功: {result.get('success', False)}")

    # 显示OA统计
    if result.get('oa_statistics'):
        oa_stats = result['oa_statistics']
        print(f"\nOA统计:")
        print(f"  总文献: {oa_stats.get('total', 0)}")
        print(f"  OA文献: {oa_stats.get('open_access', 0)}")
        print(f"  OA比例: {oa_stats.get('oa_percentage', 0)}%")

    # 显示下载统计
    if result.get('download_stats'):
        dl_stats = result['download_stats']
        print(f"\n下载统计:")
        print(f"  成功: {dl_stats.get('success', 0)}")
        print(f"  失败: {dl_stats.get('failed', 0)}")

    api.close()


# ============== 示例7: 异步操作 ==============

async def example_async_operations():
    """示例: 异步操作"""
    print_separator("异步操作")

    config = {
        "pdf_download_dir": "api_downloads",
        "ncbi_api_key": "1a24b514e8f210e4c1b91e0cf50602055408",
        "rate_limit": 2.0
    }

    # 创建异步API
    async_api = create_async_api(config, max_workers=3)

    # 并发搜索多个关键词
    queries = ["cancer biomarker", "drug resistance", "tumor microenvironment"]

    print(f"并发搜索 {len(queries)} 个关键词...")

    # 创建任务
    tasks = [async_api.search(q, max_results=3) for q in queries]

    # 并发执行
    results = await asyncio.gather(*tasks)

    # 显示结果
    for query, result in zip(queries, results):
        print(f"\n  [{query}]")
        print(f"    成功: {result.success}, 文献数: {result.total_count}")

    async_api.close()


def run_async_example():
    """运行异步示例的包装函数"""
    asyncio.run(example_async_operations())


# ============== 示例8: 错误处理 ==============

def example_error_handling():
    """示例: 错误处理"""
    print_separator("错误处理")

    config = {
        "pdf_download_dir": "api_downloads",
        "ncbi_api_key": "1a24b514e8f210e4c1b91e0cf50602055408",
        "rate_limit": 2.0
    }

    api = PDFDownloaderAPI(config)

    # 测试无效DOI
    print("测试无效DOI下载...")
    result = api.download_by_doi("invalid_doi_12345")

    print(f"  成功: {result.success}")
    print(f"  状态: {result.status}")
    print(f"  错误: {result.error}")

    # 测试空搜索
    print("\n测试空搜索...")
    result = api.search("", max_results=5)

    print(f"  成功: {result.success}")
    print(f"  文献数: {result.total_count}")

    api.close()


# ============== 示例9: 完整工作流 ==============

def example_complete_workflow():
    """示例: 完整工作流"""
    print_separator("完整工作流")

    config = {
        "pdf_download_dir": "api_downloads",
        "ncbi_api_key": "1a24b514e8f210e4c1b91e0cf50602055408",
        "rate_limit": 2.0,
        "timeout": 60
    }

    api = PDFDownloaderAPI(config)

    # 步骤1: 搜索
    print("步骤1: 搜索文献...")
    search_result = api.search("CRISPR gene editing", max_results=5)
    print(f"  找到 {search_result.total_count} 篇文献")

    if not search_result.papers:
        print("  没有找到文献，退出")
        api.close()
        return

    # 步骤2: OA分类
    print("\n步骤2: OA分类...")
    oa_results = api.classify_oa_batch(search_result.papers)
    oa_papers = [p for p, oa in zip(search_result.papers, oa_results) if oa.is_open_access]
    print(f"  OA文献: {len(oa_papers)}/{len(search_result.papers)}")

    # 步骤3: 下载OA文献
    if oa_papers:
        print("\n步骤3: 下载OA文献...")
        download_count = 0
        for paper in oa_papers[:3]:  # 只下载前3篇
            if paper.doi:
                result = api.download_by_doi(paper.doi)
                if result.success:
                    download_count += 1
                    print(f"  [OK] {paper.title[:50]}...")
                else:
                    print(f"  [X] {paper.title[:50]}...")
        print(f"\n  成功下载: {download_count} 篇")

    # 步骤4: 获取统计
    print("\n步骤4: 获取统计...")
    stats = api.get_statistics()
    print(f"  成功率: {stats.success_rate:.2%}")
    print(f"  网络质量: {stats.network_quality}")

    api.close()
    print("\n工作流完成!")


# ============== 主函数 ==============

def main():
    """主函数"""
    setup_logging()

    print("=" * 60)
    print("PDF下载器API使用示例")
    print("=" * 60)

    # 确保下载目录存在
    os.makedirs("api_downloads", exist_ok=True)

    # 定义示例列表
    examples = [
        ("基本搜索", example_basic_search),
        ("通过DOI下载", example_download_by_doi),
        ("OA分类", example_oa_classification),
        ("批量下载", example_batch_download),
        ("获取统计", example_get_statistics),
        ("搜索并下载", example_search_and_download),
        ("异步操作", run_async_example),
        ("错误处理", example_error_handling),
        ("完整工作流", example_complete_workflow),
    ]

    # 运行所有示例
    completed = []
    failed = []

    for name, func in examples:
        try:
            print(f"\n{'#'*60}")
            print(f"# 运行示例: {name}")
            print(f"{'#'*60}")
            func()
            completed.append(name)
        except Exception as e:
            print(f"示例 '{name}' 执行出错: {e}")
            failed.append((name, str(e)))
            import traceback
            traceback.print_exc()

    # 显示总结
    print_separator("示例执行总结")
    print(f"成功: {len(completed)}/{len(examples)}")
    for name in completed:
        print(f"  [OK] {name}")

    if failed:
        print(f"\n失败: {len(failed)}")
        for name, error in failed:
            print(f"  [X] {name}: {error}")

    print("\n示例执行完成!")


if __name__ == "__main__":
    main()
