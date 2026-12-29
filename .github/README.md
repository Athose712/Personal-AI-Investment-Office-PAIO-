# PAIO · 模块 01 数据与取证

本分支发布模块 01 的数据获取功能。使用 Python 3.12，在仓库根目录运行。主入口是 [research_data.py](../quantpilot/research/research_data.py)，输出为 JSON。仓库不包含行情库、个人配置、研究档案或其他模块的投研流程。

## 在本地试用

```bash
git clone --branch module-01-data-evidence https://github.com/Athose712/Personal-AI-Investment-Office-PAIO-.git PAIO
cd PAIO
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-module01.txt
python -m quantpilot.research.research_data --help
python -m quantpilot.research.research_data documents .github/README.md --terms 行情
python -m pytest -q
```

上面的文档搜索在本地完成。未配置 CNEquity 时，主环境会跳过对应的可选测试。PDF 解析使用系统资源限制，适用于 macOS 和 Linux，仅支持有文本层的 PDF。

## 查询入口

| 需求 | 子命令 | 使用前提 |
| --- | --- | --- |
| 公告检索、原文定位与表格提取 | `filings`、`documents`、`tables` | 巨潮公告联网查询，本地原文可离线读取 |
| 财报、调研、行业与业绩预期 | `financials`、`financials-batch`、`surveys`、`industry`、`industry-release`、`latest-consensus`、`estimates`、`surprise` | 按公告时间和查询截止时间核对，业绩对照使用本地输入 |
| 报价与历史行情 | `quotes`、`bars --public` | 需 CNEquity 和网络，公开日线为不复权价格，成交量以股计 |
| 复权日线和历史财报版本 | `bars --lake`、`financials-pit` | 需 CNEquity 和已有数据湖，按本地采集版本查询，不自动补采 |

在子命令后添加 `--help` 查看参数。联网查询会向相应数据源发送代码、日期等必要参数。使用前确认数据访问权限，检查返回的来源、缺失项和时间戳。历史财报能否还原当时可见版本取决于已保存的历史观测。

```bash
python -m quantpilot.research.research_data filings 600519 --start 2025-01-01 \
  --cutoff 2025-12-31T23:59:59+08:00 --keyword 年度报告 --max-queries 2
python -m quantpilot.research.research_data tables report.pdf
```

## 可选行情环境

使用 [CNEquity 0.32.0](https://github.com/rootSunc/CNEquity/tree/ca13fbc4c4975b271e37491c84f2c5a62bcf3d41) 的报价、交易日历、日线解析和版本查询。将该版本的源码目录设置为 `CNE_SRC`，另建环境以隔离 DuckDB 依赖。

```bash
python3.12 -m venv .venv-cne
export QUANTPILOT_CNE_PYTHON="$PWD/.venv-cne/bin/python"
"$QUANTPILOT_CNE_PYTHON" -m pip install "$CNE_SRC/src/equitylake_core" "$CNE_SRC" "duckdb==2.0.1" "pytest>=8,<10"
"$QUANTPILOT_CNE_PYTHON" -m pytest -q tests/test_cn_data.py tests/test_cn_daily.py
python -m quantpilot.research.research_data bars 688111 --public --start 2025-02-10 --end 2025-02-11
```

使用 DuckLake 目录时，还需将与平台和 DuckDB 版本匹配的官方扩展 `ducklake.duckdb_extension`、`sqlite_scanner.duckdb_extension` 放入 `.venv-cne/extensions/`。本地查询不自动安装扩展。

[腾讯日线](../quantpilot/research/acquisition.py)的科创板单位处理沿用 [daily_stock_analysis](https://github.com/ZhuLinsen/daily_stock_analysis) 的规则。另含 [BaoStock 行情包](../quantpilot/research/market_data.py)和 [AKShare 下载入口](../quantpilot/data.py)，后者需用 `--universe` 指定含 symbol 列的本地 CSV。实验登记接口 `register_snapshots` 供完整项目的回测引擎调用，独立分支不提供该引擎。
