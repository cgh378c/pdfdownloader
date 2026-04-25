#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
增强版PDF下载器示例
展示成功率统计和替代PDF源功能
"""

import os
import sys
import json
import logging
from datetime import datetime

# 确保日志目录存在
current_dir = os.path.dirname(os.path.abspath(__file__))
log_file = os.path.join(current_dir, 'pdf_downloader_debug.log')
print(f"DEBUG: 日志文件路径: {log_file}")

# 移除可能存在的旧日志处理器
for handler in logging.root.handlers[:]:
    logging.root.removeHandler(handler)

# 配置日志记录到文件
logging.basicConfig(
    level=logging.DEBUG,
    format='%(asctime)s - %(levelname)s - %(name)s - %(message)s',
    handlers=[
        logging.FileHandler(log_file, encoding='utf-8', mode='w'),
        logging.StreamHandler(sys.stdout)
    ]
)
logger = logging.getLogger(__name__)
logger.info("日志系统初始化完成")
print(f"DEBUG: 日志系统初始化完成，日志文件: {log_file}")

# 添加当前目录到路径
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from robust_pdf_downloader import RobustUnifiedPDFDownloader


def print_separator(title: str):
    """打印分隔线"""
    print(f"\n{'='*20} {title} {'='*20}")
    logger.info(f"开始: {title}")


def print_success_stats(stats: dict, prefix: str = ""):
    """打印成功率统计"""
    if "error" in stats:
        print(f"{prefix}统计错误: {stats['error']}")
        return

    print(f"{prefix}成功率统计:")

    # 打印总体统计
    if "_overall" in stats:
        overall = stats["_overall"]
        print(f"{prefix}  总体: {overall['total_successes']}/{overall['total_attempts']} "
              f"({overall['overall_success_rate']*100:.1f}%)")

    # 打印各策略统计
    for strategy, data in stats.items():
        if strategy == "_overall":
            continue
        print(f"{prefix}  {strategy}: {data['successes']}/{data['attempts']} "
              f"({data['success_rate']*100:.1f}%) 评分: {data['weighted_score']:.2f}")


def example_basic_search_with_stats():
    """示例: 基本搜索并显示成功率统计"""
    print_separator("基本搜索 + 成功率统计")
    logging.info("开始执行基本搜索示例")

    try:
        # 配置下载器
        config = {
            "pdf_download_dir": "example_enhanced_downloads",
            "ncbi_api_key": "1a24b514e8f210e4c1b91e0cf50602055408",  # 您的NCBI API KEY
            "rate_limit": 2.0,  # 增加速率限制到2秒，减少403错误
            "max_retries": 5,  # 增加重试次数
            "timeout": 60,  # 增加超时时间
            "use_scihub": True, # 使用 Sci-Hub 兜底策略
            "enable_browser_fallback": True,
            "browser_fallback_acquire_timeout": 5,
            "browser_fallback_min_interval": 5.0,
              # 使用 Europe PMC 浏览器保底策略
        }

        downloader = RobustUnifiedPDFDownloader(config)
        logging.info("下载器初始化成功")

        # 执行搜索和下载
        logging.info("开始搜索: pancreatic tumor")
        result = downloader.search_and_download(
            query="pancreatic tumor",
            max_results=50,
            download_pdfs=True,
            classify_oa=True
        )
        logging.info(f"搜索完成，结果: {result['success']}")

        # 显示结果
        print(f"搜索成功: {result['success']}")
        if result['oa_statistics']:
            oa_stats = result['oa_statistics']
            print(f"OA文献: {oa_stats['open_access']}/{oa_stats['total']} ({oa_stats['oa_percentage']}%)")
            logging.info(f"OA统计: {oa_stats['open_access']}/{oa_stats['total']}")

        if result['download_stats']:
            dl_stats = result['download_stats']
            print(f"下载成功: {dl_stats['success']}/{dl_stats['success'] + dl_stats['failed']}")
            logging.info(f"下载统计: 成功 {dl_stats['success']}, 失败 {dl_stats['failed']}")

        # 显示成功率统计
        if result.get('strategy_stats'):
            print_success_stats(result['strategy_stats'])

        # 显示下载统计
        if result.get('download_statistics'):
            download_stats = result['download_statistics']
            print(f"\n下载统计:")
            print(f"  总文献数: {download_stats['total_literature']}")
            print(f"  可下载文献(OA): {download_stats['downloadable_literature']} ({download_stats['oa_rate']*100:.1f}%)")
            print(f"  成功下载: {download_stats['successful_downloads']}")
            print(f"  失败下载: {download_stats['failed_downloads']}")
            print(f"  跳过下载: {download_stats['skipped_downloads']}")
            print(f"  下载成功率: {download_stats['download_success_rate']*100:.1f}%")

        return result

    except Exception as e:
        logging.error(f"基本搜索示例出错: {e}")
        logging.error(logging.traceback.format_exc())
        raise


def example_alternative_sources():
    """示例: 使用替代PDF源"""
    print_separator("替代PDF源示例")
    logging.info("开始执行替代PDF源示例")

    try:
        config = {
            "pdf_download_dir": "example_alternative_downloads",
            "rate_limit": 3.0,  # 更严格的速率限制
            "use_scihub": True, # 使用 Sci-Hub 兜底策略
            "enable_browser_fallback": True,
            "browser_fallback_acquire_timeout": 5,
            "browser_fallback_min_interval": 5.0,
        }

        downloader = RobustUnifiedPDFDownloader(config)
        logging.info("下载器初始化成功")

        # 测试一些已知有PDF的文献
        test_cases = [
            {"type": "doi", "id": "10.1016/j.trecan.2019.05.010"},
            {"type": "pmid", "id": "34579788"},
        ]

        for case in test_cases:
            logging.info(f"尝试通过 {case['type']} 下载: {case['id']}")
            print(f"\n尝试通过 {case['type']} 下载: {case['id']}")
            success = downloader.download_by_id(case['id'], case['type'])
            result_msg = f"下载结果: {'成功' if success else '失败'}"
            print(result_msg)
            logging.info(result_msg)

            # 显示当前成功率统计
            stats = downloader.get_success_statistics()
            print_success_stats(stats, prefix="  ")

    except Exception as e:
        logging.error(f"替代PDF源示例出错: {e}")
        logging.error(logging.traceback.format_exc())
        raise


def example_journal_specific_strategy():
    """示例: 期刊特定策略推荐"""
    print_separator("期刊特定策略推荐")

    config = {
        "pdf_download_dir": "example_journal_downloads",
        "rate_limit": 2.0,
        "use_scihub": True,
        "enable_browser_fallback": True,
        "browser_fallback_acquire_timeout": 5,
        "browser_fallback_min_interval": 5.0,  # 使用 Sci-Hub 兜底策略
    }

    downloader = RobustUnifiedPDFDownloader(config)

    # 下载一些文献来收集数据
    result = downloader.search_and_download(
        query="machine learning in medicine",
        max_results=50,
        download_pdfs=True,
        classify_oa=True
    )

    # 获取一些期刊的最佳策略
    journals = ["Nature", "Science", "Cell", "The Lancet"]
    for journal in journals:
        best_strategy = downloader.get_best_strategy_for_journal(journal)
        if best_strategy:
            print(f"期刊 '{journal}' 的最佳策略: {best_strategy}")
        else:
            print(f"期刊 '{journal}' 暂无足够数据")


def example_batch_download_with_progress():
    """示例: 批量下载并显示进度"""
    print_separator("批量下载 + 进度跟踪")

    config = {
        "pdf_download_dir": "example_batch_downloads",
        "rate_limit": 2.0,
        "use_scihub": True  # 使用 Sci-Hub 兜底策略
    }

    downloader = RobustUnifiedPDFDownloader(config)

    # 执行批量搜索
    result = downloader.search_and_download(
        query="deep learning cancer diagnosis",
        max_results=10,
        download_pdfs=True,
        classify_oa=True
    )

    # 显示详细结果
    if result['search_results']:
        pubmed_papers = result['search_results'].get('pubmed', [])
        ss_papers = result['search_results'].get('semantic_scholar', [])
        all_papers = pubmed_papers + ss_papers

        print(f"找到文献: {len(all_papers)}篇")
        print(f"PubMed: {len(pubmed_papers)}篇, Semantic Scholar: {len(ss_papers)}篇")

        if result['oa_statistics']:
            oa_stats = result['oa_statistics']
            print(f"OA文献: {oa_stats['open_access']}/{oa_stats['total']} ({oa_stats['oa_percentage']}%)")

        if result['download_stats']:
            dl_stats = result['download_stats']
            print(f"下载成功: {dl_stats['success']}, 失败: {dl_stats['failed']}")

    # 显示详细成功率统计
    if result.get('strategy_stats'):
        print_success_stats(result['strategy_stats'])


def example_save_enhanced_results():
    """示例: 保存增强版结果"""
    print_separator("保存增强版结果")

    config = {
        "pdf_download_dir": "example_enhanced_results",
        "rate_limit": 2.0,
        "use_scihub": True  # 使用 Sci-Hub 兜底策略
    }

    downloader = RobustUnifiedPDFDownloader(config)

    # 执行搜索
    result = downloader.search_and_download(
        query="immunotherapy biomarkers",
        max_results=5,
        download_pdfs=False,  # 不实际下载PDF，只获取元数据
        classify_oa=True
    )

    # 转换搜索结果中的Literature对象为字典
    def convert_literature_to_dict(results):
        """将搜索结果中的Literature对象转换为字典"""
        if not results:
            return None

        converted = {}
        for key, papers in results.items():
            if isinstance(papers, list):
                converted[key] = [paper.to_dict() if hasattr(paper, 'to_dict') else paper
                                 for paper in papers]
            else:
                converted[key] = papers
        return converted

    # 添加额外的统计信息
    enhanced_result = {
        "timestamp": datetime.now().isoformat(),
        "query": "immunotherapy biomarkers",
        "search_results": convert_literature_to_dict(result.get('search_results')),
        "oa_statistics": result.get('oa_statistics'),
        "strategy_statistics": result.get('strategy_stats'),
        "system_info": {
            "downloader_version": "enhanced_v1.0",
            "alternative_sources_enabled": True,
            "success_tracking_enabled": True
        }
    }

    # 保存到文件
    output_file = "enhanced_search_results.json"
    with open(output_file, 'w', encoding='utf-8') as f:
        json.dump(enhanced_result, f, ensure_ascii=False, indent=2)

    print(f"结果已保存到: {output_file}")

    # 显示一些关键统计
    if result.get('strategy_stats'):
        print_success_stats(result['strategy_stats'])


def main():
    """主函数"""
    print("增强版PDF下载器示例")
    print("功能: 成功率统计 + 替代PDF源 + 智能策略选择 + Playwright 测试工具")
    print("="*60)

    # 确保下载目录存在
    for dir_name in ["example_enhanced_downloads", "example_alternative_downloads",
                     "example_journal_downloads", "example_batch_downloads",
                     "example_enhanced_results", "example_playwright_downloads"]:
        if not os.path.exists(dir_name):
            os.makedirs(dir_name)

    # 运行示例
    functions = [
        ("基本搜索 + 成功率统计", example_basic_search_with_stats),
        ("替代PDF源示例", example_alternative_sources),
        ("期刊特定策略推荐", example_journal_specific_strategy),
        ("批量下载 + 进度跟踪", example_batch_download_with_progress),
        ("保存增强版结果", example_save_enhanced_results)
    ]

    print("提示: `example_playwright_literature_test_tool()` 需要人工确认下载，默认不在批量示例中自动执行。")

    completed = []
    failed = []

    for name, func in functions:
        try:
            print(f"\n{'='*20} 执行: {name} {'='*20}")
            logging.info(f"开始执行示例: {name}")
            func()
            completed.append(name)
            print(f"✅ {name} 完成")
            logging.info(f"示例完成: {name}")
        except Exception as e:
            error_msg = f"{name} 执行出错: {e}"
            print(f"❌ {error_msg}")
            logging.error(error_msg)
            logging.error(f"详细错误信息: {logging.traceback.format_exc()}")
            failed.append((name, str(e)))
            continue

    print_separator("所有示例完成")
    print(f"✅ 成功完成: {len(completed)}/{len(functions)}")
    logging.info(f"示例执行统计 - 成功: {len(completed)}/{len(functions)}")

    if completed:
        for name in completed:
            print(f"  - {name}")

    if failed:
        print(f"❌ 失败: {len(failed)}")
        logging.warning(f"失败的示例: {len(failed)}")
        for name, error in failed:
            print(f"  - {name}: {error}")
            logging.warning(f"  - {name}: {error}")

    print("检查下载的PDF文件和结果JSON以查看详细信息。")
    logging.info("示例执行完成，请检查日志文件 pdf_downloader_debug.log 获取详细信息")


if __name__ == "__main__":
    main()