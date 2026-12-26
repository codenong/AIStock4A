# AIStock4A TopDown 模块功能全景总结

> 整理范围：基于当前最新代码基线（截至 **Stage 102**）。  
> 核心定位：一套**买方视角的 A 股自上而下投研、估值排雷、全市场三赛道均衡选股、持久观察池与自动化调度看板**，与主项目行情/调度体系解耦，仅通过 `/api/topdown/*` 路由和 `frontend/topdown.html` 对外挂载。

---

## 一、总体架构与目录结构

```text
backend/
├── contracts/
│   ├── chain_contract.py           # 全球主线 → A股产业链推演数据结构契约
│   └── domestic_sentiment.py       # 国内防迷魂药审计契约
├── datasource/
│   ├── composite_screener.py       # 三赛道连续打分(Q/V/F) + 偏科惩罚 + 3m/6m持久池
│   ├── cyclical_monitor.py         # 强周期8大行业供需与出清监控
│   ├── env_loader.py               # .env 安全加载
│   ├── global_market_fetcher.py    # 多源海外行情、OpenAI兼容LLM客户端(含独立LLM_PROXY)、K线校验
│   ├── global_signals.py           # 宏观/地缘新闻驱动主信号与早筛逻辑
│   ├── hourly_event_timeline.py    # 分级政治/金融事件每小时增量时间线追踪
│   ├── intersection_screener.py    # 独立双优交集筛选与单次LLM复核模块
│   ├── job_run_logger.py           # 后台任务运行日志器(每任务保留最近5次)
│   ├── local_data_adapter.py       # 本地 sentiment.json / klines.json 适配
│   ├── market_screener.py          # 全市场快照拉取(Baostock+腾讯→新浪→东财)与纯定量性价比池
│   ├── notifier.py                 # DeltaChat 消息推送
│   ├── polymarket_radar.py         # Polymarket 世界级事件前瞻预案
│   ├── quality_screener.py         # 纯定量好公司池、增速降档识别、买方否决提示词
│   └── valuation_engine.py         # 大资金赔率估值、真实peTTM/pbMRQ分位、财报/分红缓存与排雷
├── engines/
│   ├── auto_universe.py            # 自动股票池与持仓保护管理
│   ├── chain_mapper.py             # 板块到A股个股映射引擎
│   ├── domestic_resonance.py       # 国内市场共振判断
│   ├── execution_engine.py         # T+1 预案与含费模拟撮合
│   ├── position_planner.py         # 仓位规划
│   ├── regime_gate.py              # 全局市场闸门(常态/发疯上涨/发疯杀跌)
│   └── topdown_pipeline.py         # 自上而下主管道编排
├── jobs/
│   ├── composite_job.py            # 三赛道均衡选股 + 完整性前置体检 CLI
│   ├── data_audit.py               # 四层本地数据完整性体检与 --fix 自动补全 CLI
│   ├── download_klines_baostock.py # Baostock 全市场离线K线下载 + 腾讯每日极速追加
│   ├── hourly_macro_watch.py       # 整点事件巡检 CLI
│   ├── intersection_job.py         # 独立双优交集复核 CLI
│   ├── quality_job.py              # 纯定量好公司池 CLI
│   ├── screener_job.py             # 纯定量性价比池 CLI
│   ├── topdown_daily.py            # 盘后主管道入口
│   └── valuation_daily.py          # 估值日更任务
└── routers/
    └── topdown_api.py              # FastAPI 路由、整点巡检与每日19:00定时线程
frontend/
└── topdown.html                    # 独立战略看板(含自动刷新、折叠日志、多观察池标签页)
```

---

## 二、核心功能模块详解

### 1. 全局闸门与自上而下主管道（`topdown_daily` / `regime_gate`）
- **全局市场闸门（`RegimeGateEngine`）**：读取 `data/raw/sentiment.json` 计算涨跌家数、涨跌停数与成交额比值，输出三态：
  - `NORMAL`：常态震荡，标准运行；
  - `BULL_FRENZY`：发疯上涨，锁仓持有；
  - `CRASH_FRENZY`：发疯杀跌，禁买熔断。
- **海外风向标与新闻驱动推演（`global_signals.py` / `global_market_fetcher.py`）**：
  - 围绕全球宏观/地缘/科技主线，主动抓取新闻并做双向（利多 / 利空）产业链映射；
  - 利空/承压标的单独隔离落盘至 `negative_impacts.json`（保留 5 天 TTL），并在看板独立展示规避警示。
- **强周期行业监控（`cyclical_monitor.py`）**：
  - 覆盖航运、造船、养殖、化工、煤炭、铜铝、稀土小金属、电池储能 8 大行业；
  - 未出清行业不再一刀切跳过，而是继续映射龙头并打上 `⚠️ 未出清(仅看错杀高赔率)` 标签。
- **Polymarket 世界级事件前瞻（`polymarket_radar.py`）**：
  - 拉取并评估高影响事件预案，数量通过 `POLYMARKET_MAX_ITEMS` 控制（默认 `5`，范围 `1~15`）。
- **K 线本地优先复用（`Stage 101`）**：
  - 主管道 `verify_and_enrich_dynamic_candidates` 按 `raw/klines.json` → `topdown/kline_cache/` → 在线腾讯 → Baostock 的顺序取 K 线，避免“本地已有全市场 K 线却显示暂缺该股行情”。

### 2. 分级观察事件与整点时间线巡检（`hourly_event_timeline.py`）
- 按每小时整点（`:00:00`）后台自动运行（不依赖服务启动时刻，也可通过 `HOURLY_WATCH_ENABLED=0` 关闭）。
- **周末/节假日保持运行**，持续追踪不受 A 股休市影响的国际政治、金融、能源与航运事件。
- 新闻去重与时间线累积落盘至 `data/topdown/event_timeline.json`，高价值新进展触发 LLM 增量重估与关联标的映射，并通过 DeltaChat（`notifier.py`）推送。

### 3. 大资金赔率估值与排雷引擎（`valuation_engine.py`）
- **数据源优先级**：腾讯 `qt.gtimg.cn` 实时快照 + 本地离线 K 线 + Baostock 财报/分红优先，东财仅作最后兜底。
- **三类估值模型（`infer_valuation_model`）**：
  - **红利/现金牛（`dividend`）**：煤炭、银行、电力、高速等，以近 3 年稳定每股分红为基准（`5.0%` 股息率作底，`3.5%` 作中枢）；
  - **强周期/重资产（`cyclical`）**：航运、水上运输（`G55`）、造船、养殖、化工、铜铝、稀土/锂、钢铁水泥等，以历史 PB 15%/50% 分位作重置成本底与回归中枢；
  - **成长/制造（`growth`）**：扣非与归母取孰低，去泡沫 PE 封顶（底价 `≤22x`，中枢 `≤38x`）。
- **修复“后视镜 EPS 分母 Bug”（`Stage 91`）**：
  - 优先直接使用 Baostock 历史每日真实的 **`peTTM` / `pbMRQ`** 序列计算分位和底锚，不再用今天的 EPS 去除三年前的低股价；
  - 若 `dividend_yield_pct` 在腾讯快照中缺失，自动用 Baostock 近 3 年税前每股分红均值 **`avg_3y_dps / price × 100`** 回填（`Stage 92`）。
- **内置排雷红线与预警**：
  - 交易所 `*ST`/退市红线（亏损+低营收、负净资产、逼近 1 元面值/小市值、公告风险词）；
  - 高景气 PB 锚失真守卫（`BOOM_PB_DISTORTED`）；
  - 资产负债率 `>= 75%`（非银行）、净资产较 2 年高点缩水 `> 25%`、单季盈利环比失速 `<= -40%` 或转亏、未来 60 天巨额解禁 `>= 10%`；
  - 流动性指标：`avg_amount_20d_yi`、`avg_amount_5d_yi`、`vol_ratio_5_20`（5/20 日量比）、`turnover_pct`、`vol_120d_pct`（120 日年化波动率），且自动忽略盘前清零的 `turnover_pct == 0.0`。

### 4. 三赛道连续打分与偏科惩罚选股（`composite_screener.py` / `composite_job.py`）
彻底替代脆弱的布尔硬门槛，公平覆盖全市场 **5,500+** 只 A 股：

- **仅保留 6 类硬排雷红线**：
  1. ST / 退市高危
  2. 银行 / 金融 / 保险 / 证券 / 信托
  3. 极低流动性（20 日均额 `< 0.3 亿`）
  4. 单季盈利环比暴雷（`<= -40%`）或单季转亏
  5. 未来 60 天巨额解禁（`>= 10%`）
  6. 近 2 年净资产（BPS）大幅缩水（`> 25%`）
- **三赛道并行初筛**（每赛道默认取前 `80` 只后去重合并，最多 `240` 只）：
  - `dividend`（红利安全垫）：含传统红利行业及 `PB <= 1.05 且 PE <= 12` 的低估现金牛
  - `cyclical`（周期反转）：周期重资产与水上运输等
  - `growth`（质量成长）：其余高 ROE 性价比成长标的
- **连续三维打分（`0~100`）**：
  - **`quality_score`（Q，质地分，按赛道自适应）**：
    - `growth`：真实年化 ROE（35）+ 同比增速（30，若触发 `⚠️ 增速降档` ×0.75）+ 负债安全（20）+ 盈利稳定性（15）
    - `dividend`：股息率/盈利收益率（40）+ 120日低波动（25）+ 真实年化 ROE（20）+ 负债安全（15）
    - `cyclical`：同比改善（35，降档 ×0.75）+ 当前 ROE（25）+ 负债健康（25）+ 抗亏损韧性（15）
  - **`value_score`（V，性价比分）**：
    - 真实历史估值分位（50）：成长用 `pe_percentile`，红利用 `pb_percentile`，**周期有正盈利时用 `0.5 × pe_percentile + 0.5 × pb_percentile`（`Stage 97`）**
    - 赔率分（35）：`BELOW_FLOOR_STABLE` 固定 32 分，`BELOW_FLOOR_FALLING` 封顶 15 分
    - 股息安全垫（15）：`0% ~ 6.0%` 线性映射
  - **`flow_score`（F，流动性/合力雏形分）**：
    - 20 日均额（45）+ 换手率（25，低换手只扣分不杀头）+ 5/20 日量比（30）
- **均衡综合总分（偏科惩罚）**：
  $$\text{total\_score} = 0.45 \times Q + 0.40 \times V + 0.15 \times F - 0.15 \times |Q - V|$$
- **行业分散限额**：选 Top N 前按 `SCREENER_MAX_PER_INDUSTRY`（默认 **`5`**，`0` 为不限）限制单行业名额。
- **唯一 1 次买方 LLM 复核**：按综合总分取前 `SCREENER_TOP_LLM`（默认 **`30`**）发起 1 次批量调用，使用带强制否决规则的买方提示词（`核心优质 | 周期干扰 | 观察等待 | 淘汰`），自动剔除 `淘汰 / 伪增长` 标的。

### 5. 双优持久观察池（严格互斥三池，`Stage 95 / 100`）
在 `data/topdown/screener_intersection.json` 中自动留存历史命中标的，避免新一轮覆盖旧标的：
- **`items`（本期命中）**：仅当天最新命中（第 1 天），重复命中累加 `seen_count` 并保留原始 `first_seen_date`；
- **`pool_3m`（3个月观察池）**：不含本期命中，`last_seen_date` 距今 **2 ~ 90 天**；
- **`pool_6m`（6个月观察池）**：`last_seen_date` 距今 **91 ~ 180 天**（超 180 天自然过期）；
- 看板支持三标签页切换与卡片右上角 **`✕`** 手动移除。

### 6. 全市场数据缓存与极速增量同步体系
| 缓存位置 | 数据内容 | 更新/TTL 策略 |
|---|---|---|
| `data/topdown/universe_cache.json` | 全市场代码表与证监会行业分类（Baostock） | 7 天缓存 |
| `data/topdown/kline_blacklist.json` | 3 年无 K 线退市/长期停牌股票黑名单 | 下载时自动维护，后续跳过 |
| `data/topdown/kline_cache/<code>.json` | 全市场 800 根前复权日线（含 `amount/peTTM/pbMRQ`） | 日常走腾讯批量收盘快照追加（**约 1 分钟**，遇盘前清零自动拒绝写入）；新股/缺缓存按需 Baostock 补齐 |
| `data/topdown/market_snapshot_cache.json` | 全市场实时截面（腾讯→新浪→东财） | 4 小时缓存；盘前成交额清零时保护并复用上一收盘日快照 |
| `data/topdown/financial_cache/<code>.json` | 近 8 季营收/净利/负债率/真实 ROE | **法定报告期短路**（已齐备当季免联网）；披露季 TTL 3 天 / 非披露季 21 天；缺季仅增量补查 1~2 季 |
| `data/topdown/dividend_cache/<code>.json` | 近 3 年年均税前每股分红 | 4~8 月 TTL 14 天 / 其余月份 30 天 |
| `data/topdown/trade_calendar_YYYY.json` | Baostock A 股年度交易日历 | 每年最多查 1 次 |

### 7. 四层数据完整性体检与阻断工具（`jobs/data_audit.py`）
- 一键审计底座层、截面层、日线层、财报与分红层共 **12 项指标**，输出 `[OK] / [WARN] / [MISS]` 完整度矩阵表并写入 `data/topdown/data_audit_report.json`；
- 支持 **`--fix`** 自动补齐缺失 K 线/`peTTM·pbMRQ`、财报与分红；
- `composite_job` 启动前自动运行快速体检，加 **`--strict`** 时若核心层低于 `80%` 直接退出阻断，拒绝带病打分。

### 8. 后台调度与最近 5 次运行日志（`topdown_api.py` / `job_run_logger.py`）
- **`hourly-macro-watch` 线程**：每小时整点运行（含周末/节假日）。
- **`daily-screener` 线程**：每日 `DAILY_SCREENER_TIME`（默认 `19:00`）运行：
  1. **非交易日校验（`Stage 98`）**：周末秒跳、法定节假日查年度缓存跳过（**仅在定时调度器判断，CLI 手动运行不跳过**）；
  2. `daily_kline_sync`（腾讯批量极速追加，`Stage 99`）；
  3. `composite_job`（三赛道均衡选股 + 完整性体检 + Top 30 单次 LLM 复核）。
- **任务运行日志（`data/topdown/job_runs.json`）**：定时/手动/CLI 触发均记录最近 **5 次** 运行状态、耗时、摘要及失败完整 `Traceback`；看板自动展开失败任务。

### 9. 独立 LLM 客户端与 SOCKS5 代理隔离（`Stage 102`）
- `OpenAICompatibleLLMClient` 兼容 DeepSeek / 通义 / **Google Gemini（`https://generativelanguage.googleapis.com/v1beta/openai`）** 等任意 OpenAI 兼容接口；
- 留空 `LLM_API_KEY` 即可零改码关闭全部 LLM 调用；
- 新增独立环境变量 **`LLM_PROXY`**（支持 `http://` / `https://` / `socks5://` / `socks5h://`），**仅作用于 LLM 请求**，完全不影响国内腾讯 / Baostock / 新浪 / 东财行情接口。

---

## 三、HTTP API 路由总览（前缀 `/api/topdown`）

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/api/topdown/overview` | 看板全量只读数据（含闸门、主线、周期、Polymarket、时间线、三观察池、任务日志等） |
| `POST` | `/api/topdown/run` | 触发自上而下主管道（支持 `date`、`dry_run`、`force`） |
| `POST` | `/api/topdown/hourly-watch` | 手动触发一次分级事件巡检 |
| `POST` | `/api/topdown/valuation/run` | 手动触发估值更新 |
| `POST` | `/api/topdown/screener/run` | 手动触发纯定量性价比池（默认 `use_llm=0`） |
| `POST` | `/api/topdown/quality/run` | 手动触发纯定量好公司池（默认 `use_llm=0`） |
| `POST` | `/api/topdown/intersection/run` | 手动触发双池交集 + 单次 AI 复核 |
| `POST` | `/api/topdown/composite/run` | 手动触发三赛道均衡选股 + Top 30 AI 复核（支持 `per_track`、`top_llm`、`max_per_industry`、`use_llm`） |
| `POST` | `/api/topdown/pool/remove` | 手动移除观察池标的（支持 `focus` / `negative` / `intersection` / `pool_3m` / `pool_6m` / `all`） |

---

## 四、常用环境变量（`.env`）

| 变量名 | 默认值 | 说明 |
|---|---|---|
| `ASTOCK_DATA_DIR` | `backend/data` | 数据根目录 |
| `LLM_API_KEY` | 空 | 留空则自动关闭全部 LLM 调用 |
| `LLM_BASE_URL` | `https://api.deepseek.com/v1` | OpenAI 兼容接口地址（Gemini 用 `https://generativelanguage.googleapis.com/v1beta/openai`） |
| `LLM_MODEL` | `deepseek-chat` | 模型名（如 `gemini-3.5-flash-lite` / `gemini-3.8-flash`） |
| `LLM_PROXY` | 空 | 仅作用于 LLM 的独立代理（支持 `http://` / `socks5://` / `socks5h://`） |
| `SCREENER_MAX_CANDIDATES` | `200` | 单池初筛上限 |
| `SCREENER_MAX_PER_INDUSTRY` | `5` | 均衡选股 Top N 内单行业上限（`0` 不限） |
| `SCREENER_TOP_LLM` | `30` | 送入最终单次 LLM 复核的标的上限 |
| `DAILY_SCREENER_ENABLED` | `1` | 每日定时选股流水线开关 |
| `DAILY_SCREENER_TIME` | `19:00` | 每日定时触发时刻 |
| `DAILY_KLINE_SYNC_ENABLED` | `1` | 是否在每日选股前自动同步 K 线 |
| `HOURLY_WATCH_ENABLED` | `1` | 整点事件巡检开关 |
| `HOURLY_WATCH_INTERVAL` | `3600` | 巡检间隔秒数 |
| `POLYMARKET_RADAR_ENABLED` | 开启 | Polymarket 雷达开关 |
| `POLYMARKET_MAX_ITEMS` | `5` | Polymarket 展示条目数（`1~15`） |
| `MAPPER_MAX_SUB_SECTORS` | `32` | 产业链映射子板块上限（`0` 不限） |
| `NEWS_DRIVEN_PRIMARY` | 开启 | 新闻驱动主信号开关 |
| `GLOBAL_QUOTE_SOURCE_ORDER` | `tencent,sina,stooq,yahoo` | 海外行情源优先级 |
| `GLOBAL_QUOTE_PROXY` / `YAHOO_PROXY` | 空 | 海外行情独立代理 |
| `DELTACHAT_ENABLED` / `DELTACHAT_TO` | — | DeltaChat 通知推送配置 |

---

## 五、常用命令行手册

```bash
# 1. 四层数据完整性体检 / 一键补齐
PYTHONPATH=backend .venv/bin/python -m jobs.data_audit --scope candidates
PYTHONPATH=backend .venv/bin/python -m jobs.data_audit --scope candidates --fix

# 2. 全市场 K 线首次下载 / 补齐真实 peTTM·pbMRQ
PYTHONPATH=backend .venv/bin/python -m jobs.download_klines_baostock --days 750 --upgrade-pepb

# 3. 运行三赛道均衡选股 + 严格数据体检 + Top 30 单次 AI 复核
PYTHONPATH=backend .venv/bin/python -m jobs.composite_job --strict --debug

# 4. 仅跑纯定量（不调 LLM）
PYTHONPATH=backend .venv/bin/python -m jobs.composite_job --no-llm --strict --debug

# 5. 手动运行整点事件巡检
PYTHONPATH=backend .venv/bin/python -m jobs.hourly_macro_watch --debug

# 6. 传统双池 + 独立交集（保留兼容）
PYTHONPATH=backend .venv/bin/python -m jobs.screener_job --debug
PYTHONPATH=backend .venv/bin/python -m jobs.quality_job --debug
PYTHONPATH=backend .venv/bin/python -m jobs.intersection_job --debug
```
