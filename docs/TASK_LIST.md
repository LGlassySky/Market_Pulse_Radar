# Market Pulse Radar — 中文开发任务清单（Task List）

## 已完成核心模块

- [x] **多源实时快讯采集与去重存储**（`feeds.py`, `extended_feeds.py`, `news.py`, `news_store.py`）
  - 接入美联储 FOMC、美国 BEA、港交所、华尔街见闻（4 频道）、新浪 7×24、金十快讯、CNBC、Finnhub 与可选长桥个股资讯。
  - 实现跨源去重归档、原文链接与时间戳保留，以及手动粘贴 / Webhook 注入接口。
- [x] **三级可插拔行情、K 线与市场温度引擎**（`tencent.py`, `market_history.py`, `market_providers.py`）
  - 实现「长桥 SDK → 嘉信 API → 腾讯三市直连」报价降级与「长桥 → 腾讯」不复权日 K 降级。
  - 接入美股（长桥/嘉信/Yahoo）、港交所股票期权延时快照与上交所 ETF 期权公开盘口。
  - 新增 Yahoo Finance 连续期货参考报价非阻塞查询（`fetch_future_quote`）。
- [x] **量化买卖点精算与 AI 多空对抗研判引擎**（`signal_engine.py`, `radar_signals.py`）
  - 基于 60 日 K 线计算 `ATR14`、`MA5` 乖离、`RSI14` 与支撑阻力位，确定性推导入场区间、止盈/止损位与最不利入场盈亏比（硬门槛 `>= 1.5`）。
  - 升级单次 LLM 调用多空对抗自检（`bull_case` / `bear_case` / `priced_in_note` / `instrument_bias`）并注入完整技术面计价上下文，所有输出字段均经密钥/端点脱敏清洗。
- [x] **四档工具推荐引擎（正股 / 多倍 ETF / 期权策略 / 全球期货）**（`watchlist.json`, `instruments.py`）
  - 补全美股 CME/COMEX/NYMEX（`MES`/`ES`/`MNQ`/`NQ`/`M2K`/`ZN`/`MGC`/`MCL`）、港交所（`MHI`/`HSI`/`HTI`）、新加坡 SGX（`CN` 富时 A50）与中金所 CFFEX（`IF`/`IH`/`IC`/`IM`/`T`）期货映射目录。
  - 期权新增单张参考权利金成本（`contract_notional`）、低/中 IV 单腿 vs 高 IV 垂直价差策略建议及基准指数代理 ETF 提示。
  - 期货新增微型/小型优先排序、多空开仓方向建议、实时连续合约参考报价及保证金/隔夜跳空/换月风控提示。
- [x] **真实胜率模拟跟踪器与实时暗色金融看板**（`simulator.py`, `signal_store.py`, `radar_runtime.py`, `server.py`, `static/`）
  - 基于交易日历执行 `T+1/T+3/T+5` 收益与止盈/止损/到期回溯结算，按市场和资讯源统计真实胜率与已实现盈亏比。
  - 本地回环 FastAPI + SSE 看板展示三市大盘、胜率面板、快讯流、含多空论据与「ETF/期权/期货建议」的信号卡、手动粘贴研判弹窗及提示音开关。
- [x] **分级通知分发（Discord + SMTP 邮件）**（`notifiers.py`）
  - 支持幂等防重、限频退避重试与不确定状态人工核对；通知正文自动精简附带多倍 ETF、首选期权与期货方向参考。
- [x] **仓库文档沉淀与防密钥泄露防线**（`docs/`, `.gitignore`, `.env.example`, `README.md`）
  - 完整沉淀方案与任务清单，加固 `.gitignore` 屏蔽 `.env`、`data/`、`*.sqlite3`、`*token*.json` 等全部私密与运行文件，清除示例中的本机绝对路径，完成全仓库静态脱敏审计。

## 后续可选迭代任务（Roadmap）

- [ ] 接入宏观经济日历预期值对比（CPI / 非农 / 社融 / PMI 公布值 vs 一致预期）。
- [ ] 增加盘中 15 分钟/小时级量价异动辅助确认开关。
- [ ] 在看板顶部增加三市交易时段实时状态徽标（休市时自动高亮 23h 期指与离岸 A50/YINN 通道）。
- [ ] 添加 GitHub Actions 自动化 `pytest` 与脱敏扫描工作流。
