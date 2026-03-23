#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
增强PDF下载器使用示例

这个示例展示了如何使用增强的PDF下载器进行：
1. 搜索并下载文献
2. 通过ID（PMID、Semantic Scholar ID、DOI）检索文献
3. OA文献分类和过滤
4. 直接下载PDF
"""

import os
import sys
from typing import Dict, List

# 添加当前目录到路径，确保可以导入模块
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from robust_pdf_downloader import (
    RobustUnifiedPDFDownloader,
    Literature
)

def print_section(title: str) -> None:
    """打印分隔标题"""
    print("\n" + "=" * 70)
    print(title)
    print("=" * 70)

def print_literature_info(lit: Literature, detailed: bool = False) -> None:
    """打印文献信息"""
    # 安全地处理Unicode字符
    title = lit.title[:80] + ('...' if len(lit.title) > 80 else '')
    print(f"  标题: {title.encode('gbk', errors='replace').decode('gbk')}")

    if lit.authors:
        authors = ', '.join(lit.authors[:3])
        if len(lit.authors) > 3:
            authors += " et al."
        print(f"  作者: {authors.encode('gbk', errors='replace').decode('gbk')}")
    if lit.journal:
        journal = lit.journal.encode('gbk', errors='replace').decode('gbk')
        print(f"  期刊: {journal}")
    if lit.publication_date:
        print(f"  发表日期: {lit.publication_date}")
    if lit.doi:
        print(f"  DOI: {lit.doi}")
    if lit.pmid:
        print(f"  PMID: {lit.pmid}")
    if lit.semantic_scholar_id:
        print(f"  Semantic Scholar ID: {lit.semantic_scholar_id}")

    # OA状态信息
    if lit.is_open_access:
        print(f"  OA状态: 开放获取 ({lit.oa_status})")
        if lit.oa_sources:
            print(f"  OA来源: {lit.oa_sources}")
        if lit.open_access_pdf_url:
            print(f"  PDF链接: {lit.open_access_pdf_url}")
    else:
        print(f"  OA状态:  {lit.oa_status}")

    # PDF下载状态
    if hasattr(lit, 'pdf_downloaded'):
        status = "已下载" if lit.pdf_downloaded else "未下载"
        print(f"  PDF状态: {status}")
        if hasattr(lit, 'pdf_file_path') and lit.pdf_file_path:
            print(f"  PDF文件: {lit.pdf_file_path}")

    if detailed:
        if lit.abstract:
            abstract = lit.abstract[:200] + ('...' if len(lit.abstract) > 200 else '')
            print(f"  摘要: {abstract.encode('gbk', errors='replace').decode('gbk')}")

    print()

def example_basic_search():
    """示例1：基础搜索功能"""
    print_section("示例1：基础搜索功能")

    # 配置
    config = {
        "pdf_download_dir": "example_downloads",
    }

    # 创建健壮版统一PDF下载器
    downloader = RobustUnifiedPDFDownloader(config)

    # 搜索文献（不自动下载PDF）
    query = "cancer immunotherapy"
    print(f"搜索查询: \"{query}\"")

    results = downloader.search_by_intent(
        intent=query,
        max_results=5
    )

    if results:
        search_results = results
        oa_stats = downloader.classify_literature_oa(results)

        # 显示搜索结果统计
        pubmed_count = len(search_results.get("pubmed", []))
        semantic_count = len(search_results.get("semantic_scholar", []))
        total_count = pubmed_count + semantic_count

        print(f"搜索成功！找到 {total_count} 篇文献")
        print(f"  PubMed: {pubmed_count} 篇")
        print(f"  Semantic Scholar: {semantic_count} 篇")

        # 显示OA统计
        if oa_stats:
            print(f"\nOA统计:")
            print(f"  开放获取: {oa_stats['open_access']} 篇 ({oa_stats['oa_percentage']:.1f}%)")
            print(f"  付费墙: {oa_stats['paywalled']} 篇")
            print(f"  未知状态: {oa_stats['unknown']} 篇")

            # 显示OA来源分布
            if oa_stats.get('by_source'):
                print(f"\nOA来源分布:")
                for source, count in oa_stats['by_source'].items():
                    print(f"  {source}: {count} 篇")

        # 显示前几篇文献的详细信息
        all_papers = search_results.get("pubmed", []) + search_results.get("semantic_scholar", [])
        if all_papers:
            print(f"\n前 {min(3, len(all_papers))} 篇文献详细信息:")
            for i, paper in enumerate(all_papers[:3], 1):
                print(f"文献 {i}:")
                print_literature_info(paper, detailed=False)

    else:
        print("搜索失败: 未知错误")

    return results

def example_id_based_search():
    """示例2：基于ID的检索功能"""
    print_section("示例2：基于ID的检索功能")

    config = {
        "pdf_download_dir": "example_downloads",
    }

    downloader = RobustUnifiedPDFDownloader(config)

    # 测试用例（这些是示例ID，实际使用时需要替换为真实的ID）
    test_cases = [
        {
            "id": "34567890",  # PMID示例
            "type": "pmid",
            "description": "PubMed ID检索"
        },
        {
            "id": "10.1038/s41591-021-01488-0",  # DOI示例
            "type": "doi",
            "description": "DOI检索"
        },
        {
            "id": "CorrR..1978..337S",  # Semantic Scholar ID示例
            "type": "semantic_scholar",
            "description": "Semantic Scholar ID检索"
        }
    ]

    for test_case in test_cases:
        print(f"\n{test_case['description']}: {test_case['id']}")

        # 通过ID检索文献
        literature = downloader.search_by_id(
            identifier=test_case["id"],
            id_type=test_case["type"]
        )

        if literature:
            print(f"  找到文献:")
            print_literature_info(literature)

            # 尝试下载PDF
            print("  尝试下载PDF...")
            success = downloader.download_pdf(literature)
            if success:
                print("  [OK] PDF下载成功！")
            else:
                print("  [FAIL] PDF下载失败")
        else:
            print(f"  [FAIL] 未找到文献")

def example_oa_filtering():
    """示例3：OA文献过滤功能"""
    print_section("示例3：OA文献过滤功能")

    config = {
        "pdf_download_dir": "example_downloads",
    }

    downloader = RobustUnifiedPDFDownloader(config)

    # 先搜索一些文献
    query = "machine learning"
    print(f"搜索查询: \"{query}\"")

    results = downloader.search_by_intent(
        intent=query,
        max_results=10
    )

    if results:
        # 执行OA分类
        print("执行OA分类...")
        oa_stats = downloader.classify_literature_oa(results)

        # 过滤OA文献
        print("\n过滤开放获取文献...")
        oa_literatures = downloader.filter_open_access(results)

        # 统计OA文献
        oa_pubmed = len(oa_literatures.get("pubmed", []))
        oa_semantic = len(oa_literatures.get("semantic_scholar", []))
        total_oa = oa_pubmed + oa_semantic

        print(f"找到 {total_oa} 篇开放获取文献:")
        print(f"  PubMed: {oa_pubmed} 篇")
        print(f"  Semantic Scholar: {oa_semantic} 篇")
        print(f"  OA比例: {oa_stats['oa_percentage']:.1f}%")

        # 显示OA文献详情
        if total_oa > 0:
            print(f"\n前 {min(3, total_oa)} 篇OA文献:")
            all_oa = oa_literatures.get("pubmed", []) + oa_literatures.get("semantic_scholar", [])
            for i, paper in enumerate(all_oa[:3], 1):
                print(f"OA文献 {i}:")
                print_literature_info(paper)

            # 只下载OA文献的PDF
            print(f"开始下载 {total_oa} 篇OA文献的PDF...")
            for paper in all_oa:
                downloader.download_pdf(paper)
            print("PDF下载完成！")

    else:
        print("搜索失败或没有找到文献")

def example_direct_download():
    """示例4：直接下载功能"""
    print_section("示例4：直接下载功能")

    config = {
        "pdf_download_dir": "example_downloads",
    }

    downloader = RobustUnifiedPDFDownloader(config)

    # 直接通过标识符下载PDF
    # 注意：需要真实的、可访问的文献标识符
    test_cases = [
        {
            "id": "10.1038/s41591-021-01488-0",  # DOI示例
            "type": "doi",
            "description": "通过DOI直接下载"
        },
        {
            "id": "34567890",  # PMID示例
            "type": "pmid",
            "description": "通过PMID直接下载"
        }
    ]

    for test_case in test_cases:
        print(f"\n{test_case['description']}: {test_case['id']}")

        # 直接下载PDF
        success = downloader.download_by_id(
            identifier=test_case["id"],
            id_type=test_case["type"]
        )

        if success:
            print("  [OK] PDF下载成功！")
        else:
            print("  [FAIL] PDF下载失败")
            print("  （可能原因：付费墙、网络问题、文献不存在）")

def example_save_results():
    """示例5：保存检索结果"""
    print_section("示例5：保存检索结果")

    config = {
        "pdf_download_dir": "example_downloads",
    }

    downloader = RobustUnifiedPDFDownloader(config)

    # 搜索并获取结果
    query = "deep learning medical imaging"
    results = downloader.search_by_intent(
        intent=query,
        max_results=5
    )

    if results:
        # 执行OA分类
        downloader.classify_literature_oa(results)

        # 保存结果到文件
        print("保存检索结果...")
        import json

        # 创建输出目录
        output_dir = "example_results"
        if not os.path.exists(output_dir):
            os.makedirs(output_dir)

        saved_file = os.path.join(output_dir, "example_search_results.json")

        # 转换Literature对象为字典
        save_data = {
            "pubmed": [lit.to_dict() for lit in results.get("pubmed", [])],
            "semantic_scholar": [lit.to_dict() for lit in results.get("semantic_scholar", [])],
            "pubmed_query": results.get("pubmed_query", ""),
            "semantic_scholar_query": results.get("semantic_scholar_query", "")
        }

        try:
            with open(saved_file, 'w', encoding='utf-8') as f:
                json.dump(save_data, f, ensure_ascii=False, indent=2)

            print(f"  [OK] 结果已保存至: {saved_file}")
            print(f"  文件格式: JSON")
            print(f"  包含信息: 文献元数据、OA状态、PDF下载链接")
        except Exception as e:
            print(f"  [FAIL] 保存失败: {e}")

def example_direct_pdf_downloader():
    """示例6：直接使用RobustUnifiedPDFDownloader下载PDF"""
    print_section("示例6：直接使用RobustUnifiedPDFDownloader下载PDF")

    # 配置
    config = {
        "pdf_download_dir": "example_downloads",
    }

    # 创建健壮版下载器实例（已包含PDF下载功能）
    downloader = RobustUnifiedPDFDownloader(config)

    # 搜索一些文献
    query = "machine learning"
    print(f"搜索查询: \"{query}\"")

    results = downloader.search_by_intent(
        intent=query,
        max_results=5
    )

    if results:
        # 获取搜索结果中的文献
        all_papers = results.get("pubmed", []) + results.get("semantic_scholar", [])

        if all_papers:
            print(f"\n使用RobustUnifiedPDFDownloader下载前 {min(3, len(all_papers))} 篇文献:")

            for i, paper in enumerate(all_papers[:3], 1):
                print(f"\n文献 {i}:")
                print_literature_info(paper, detailed=False)

                # 使用内置的PDF下载功能
                print("  尝试下载PDF...")
                success = downloader.download_pdf(paper)

                if success:
                    print("  [OK] PDF下载成功！")
                    print(f"  PDF文件: {paper.pdf_path}")
                else:
                    print("  [FAIL] PDF下载失败")
                    print("  该文献可能是非OA文献或PDF链接不可用")

            print(f"\n下载完成！成功: {sum(1 for p in all_papers[:3] if p.pdf_downloaded)}/{len(all_papers[:3])}")

def example_advanced_usage():
    """示例7：高级用法"""
    print_section("示例7：高级用法")

    config = {
        "pdf_download_dir": "example_downloads",
        "ncbi_api_key": os.environ.get("NCBI_API_KEY"),  # 从环境变量获取API密钥
        "semantic_scholar_api_key": os.environ.get("SEMANTICSCHOLAR_ACCESS_KEY"),
        "rate_limit": 2.0,
    }

    downloader = RobustUnifiedPDFDownloader(config)

    # 使用高级搜索选项
    print("高级搜索选项:")
    print("  - 使用布尔查询")
    print("  - 设置时间范围")
    print("  - 过滤特定期刊")
    print("  - 并行下载多个PDF")

    # 示例：使用更复杂的查询
    advanced_query = """
    (cancer OR oncology) AND
    (immunotherapy OR checkpoint inhibitor) AND
    (tumor microenvironment OR TME)
    """

    results = downloader.search_by_intent(
        intent=advanced_query,
        max_results=8
    )

    if results:
        # 执行OA分类
        oa_stats = downloader.classify_literature_oa(results)
        print(f"高级搜索成功！找到 {oa_stats['total']} 篇文献")
        print(f"OA比例: {oa_stats['oa_percentage']:.1f}%")

def main():
    """主函数"""
    print_section("统一PDF下载器使用示例")

    print("""
使用说明：
1. 这些示例展示了统一PDF下载器的核心功能
2. 部分示例需要真实的文献ID和网络连接
3. 设置API密钥可提高请求限制
4. 可以根据需要调整参数

功能包括：
- 文献搜索（PubMed + Semantic Scholar）
- ID检索（PMID、DOI、Semantic Scholar ID）
- OA分类和过滤
- PDF下载
- 结果保存
- 直接使用PDFDownloader
""")

    # 运行示例
    example_basic_search()
    example_id_based_search()
    example_oa_filtering()
    example_direct_download()
    example_save_results()
    example_direct_pdf_downloader()
    example_advanced_usage()

    print_section("示例运行完成")

    print("""
[SUCCESS] 所有示例已运行完成！

总结功能：
[OK] 1. OA和非OA文献分类 - 通过is_open_access字段和oa_status标识
[OK] 2. ID检索功能 - 支持PMID、Semantic Scholar ID、DOI检索
[OK] 3. 模块化封装 - RobustUnifiedPDFDownloader类可直接集成到其他项目
[OK] 4. 统一PDF下载 - 内置PDF下载功能，无需额外调用

使用方式：
from robust_pdf_downloader import RobustUnifiedPDFDownloader

# 初始化
downloader = RobustUnifiedPDFDownloader(config)

# 意图搜索
results = downloader.search_by_intent(intent="your query")

# 通过ID检索
paper = downloader.search_by_id("12345678", id_type="pmid")

# 下载PDF（自动OA分类）
downloader.download_pdf(paper)

# 过滤OA文献
oa_papers = downloader.filter_open_access(results)

# 一站式搜索下载
result = downloader.search_and_download("machine learning", max_results=5)
""")

if __name__ == "__main__":
    main()