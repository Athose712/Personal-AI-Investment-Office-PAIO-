# PAIO · 模块 01 数据与取证

本分支提供模块 01 的数据获取、数据源管理、核验、增量存储和历史版本回放。查询按需执行，写入数据湖需要显式运行 `lake-ingest`。使用 Python 3.12，在仓库根目录运行。主入口是 [research_data.py](../quantpilot/research/research_data.py)，输出为 JSON。仓库不包含行情库、个人配置、研究档案或其他模块的投研流程。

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
| 本地核验与增量写入 | `lake-ingest` | 需 CNEquity、DuckLake 扩展及专用目录，输入为有权留存的原价日线或附原件的财报 |

在子命令后添加 `--help` 查看参数。联网查询会向相应数据源发送代码、日期等必要参数。使用前确认数据访问权限，检查返回的来源、缺失项和时间戳。历史财报能否还原当时可见版本取决于已保存的历史观测。

```bash
python -m quantpilot.research.research_data filings 600519 --start 2025-01-01 \
  --cutoff 2025-12-31T23:59:59+08:00 --keyword 年度报告 --max-queries 2
python -m quantpilot.research.research_data tables report.pdf
```

## 数据源管理

运行 `python -m quantpilot.research.research_data sources` 离线查看来源。以下示例只检查预算和来源选择，查询数为零，需先配置下方行情环境。

```bash
python -m quantpilot.research.research_data bars 000001 --public --start 2025-02-10 --end 2025-02-11 --purpose amount --sources ths baostock --max-queries 0
```

- 默认顺序维持不变。显式指定 `price` 或 `amount` 时，每股最多两次提供方查询，另可设总额度。跨年请求同花顺每年算一次。指定 `--sources` 后只允许所列来源，金额用途优先有金额的渠道。BaoStock 需明确列入，使用 0.9.4 公共节点。接口权限与可用性由使用者核实。
- 关注 `attempts`、`receipts`、`price_ready`、`amount_ready`。新浪日线缺金额时仍可使用量价。补金额遇到量价不一致时保留 `conflicts` 待核，明细同步标记不可用。严格财报查询额外核对合并前的可见版本，`version_conflicts` 中的冲突科目不会进入 `records`。原查询回执仍保留。
- 公开请求在 `~/.local/state/quantpilot/source_health.sqlite3` 共享冷却状态，不写入数据湖。429 至少等待 300 秒，到期只有一次恢复探测。来源适配与许可见[第三方说明](../THIRD_PARTY_NOTICES.txt)。

## 本地增量与回放

在主环境使用下列命令。另需下方独立环境及两个本地扩展。`bars.json` 是此前获准留存的 `bars 600519 --public --start 2025-02-10 --end 2025-02-11` 完整结果。首次指定空目录，普通查询只读。请将快照保存在湖外并妥善保留引用的版本。

```bash
python -B -m quantpilot.research.research_data lake-ingest bars.json --lake data/qp-lake
python -B -m quantpilot.research.research_data bars 600519 --lake data/qp-lake --start 2025-02-10 --end 2025-02-11 --require-replayable > snapshot.json
python -B -m quantpilot.research.research_data bars 600519 --lake data/qp-lake --start 2025-02-10 --end 2025-02-11 --replay snapshot.json
```

日线仅收原价。缺额不覆盖已有金额。量价不合、金额冲突或补额观测不晚于原记录时，整批待核。写入检查 `status`、`written`、`revision_id`。`financials-pit` 也支持以上两个查询选项。没有版本或归档损坏时不能精确回放。

财报输入只含 `financial_records` 和 `evidence`，见[离线样例](../tests/test_cn_lake.py)。每批限一份获准长期保存的合并报表原件，附相对路径、SHA-256、披露与取得时间、版本证明及逐项引文。正文须有支持的中文科目、人民币原值和单位。年报 PDF 也可按 `PDF p.7` 形式定位，引用基本每股收益（元/股）或合并资产、负债、所有者权益合计（元）的行名和本期首格。只接收可核对年份、列序及单位的已支持表头。拒绝临时原件。须另行核实来源真实性及留存许可。主环境运行 `python -m pytest -q tests/test_cn_lake.py` 验证写入、读回和回放。

`financials` 和 `financials-batch` 支持 `--period-end 2025-12-31` 核查指定季末。先看 `coverage.pagination`，完整翻页后的缺期列入 `coverage.gaps`，状态为 `partial`。可加 `--lake 专用目录` 只读核对截止时已有的版本。核实字段在 `verified_items`，缺项在 `missing_fields`。聚合页始终只作线索，缺期不能推断为未披露。

## 可选行情环境

使用 [CNEquity 0.32.0](https://github.com/rootSunc/CNEquity/tree/ca13fbc4c4975b271e37491c84f2c5a62bcf3d41) 的报价、交易日历、日线解析和版本查询。将该版本的源码目录设置为 `CNE_SRC`，另建环境以隔离 DuckDB 依赖。

```bash
python3.12 -m venv .venv-cne
export QUANTPILOT_CNE_PYTHON="$PWD/.venv-cne/bin/python"
"$QUANTPILOT_CNE_PYTHON" -m pip install "$CNE_SRC/src/equitylake_core" "$CNE_SRC" "duckdb==2.0.1" "baostock==0.9.4" "pytest>=8,<10"
"$QUANTPILOT_CNE_PYTHON" -m pytest -q tests/test_cn_data.py tests/test_cn_daily.py tests/test_source_policy.py
python -m quantpilot.research.research_data bars 688111 --public --start 2025-02-10 --end 2025-02-11
```

使用 DuckLake 目录时，还需将与平台和 DuckDB 版本匹配的官方扩展 `ducklake.duckdb_extension`、`sqlite_scanner.duckdb_extension` 放入 `.venv-cne/extensions/`。本地查询不自动安装扩展。

[腾讯日线](../quantpilot/research/acquisition.py)的科创板单位处理沿用 [daily_stock_analysis](https://github.com/ZhuLinsen/daily_stock_analysis) 的规则。另含 [BaoStock 行情包](../quantpilot/research/market_data.py)和 [AKShare 下载入口](../quantpilot/data.py)，后者需用 `--universe` 指定含 symbol 列的本地 CSV。实验登记接口 `register_snapshots` 供完整项目的回测引擎调用，独立分支不提供该引擎。
