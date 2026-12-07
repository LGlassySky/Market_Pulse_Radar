# 美股、港股、A 股政策与消息雷达（Market Pulse Radar）

在项目目录下（Windows 可运行 `.\start_radar.bat`）启动后打开 [本地看板](http://127.0.0.1:8766/)。程序优先使用本项目的 `.venv`。新环境可用 `py -3.12 -m venv .venv` 和 `.\.venv\Scripts\python.exe -m pip install -r requirements.txt` 安装。技术指标可复用相邻 `AI_Share` 的 `TechnicalAnalyzer`（或内置兜底计算），支持通过 `RADAR_AI_SHARE_DIR` 指定路径。

> 完整系统设计与演进计划见 [实施方案 (docs/IMPLEMENTATION_PLAN.md)](docs/IMPLEMENTATION_PLAN.md) 与 [开发任务清单 (docs/TASK_LIST.md)](docs/TASK_LIST.md)。本项目仅用于公开资讯研究、模拟回测与学习参考，不构成投资建议，且仓库不包含任何账户凭证、密钥或本地运行数据。

## 在 AI_Share 中使用

启动同级 `AI_Share` 的 `start_webui.bat`，点击侧栏「政策雷达」或打开 [AI_Share 内嵌看板](http://127.0.0.1:8000/market-radar)。WebUI 会复用已运行的雷达，或自动启动独立进程并访问同一 SQLite 库。自定义路径和端口使用 AI_Share 进程的 `RADAR_DIR`、`AI_SHARE_RADAR_PORT`。内嵌入口限制为本机浏览器。

## 日常使用

- 看板后台轮询新闻、三市基准和模拟跟踪，通过 SSE 刷新。采集失败、行情时间和字段缺失会显示在看板。
- 可以粘贴标题、原文链接和摘要。选定标的后发起研判。每个来源保留原文链接、时间及摘要。
- 胜率以可确定结果的已结算模拟信号为分母，毛收益为正算盈利。待入场、观察、数据缺口和顺序不明有单独状态。按市场和来源查看样本数，历史回放单列。多来源事件可计入多个来源的样本。
- 交易信号页提供四档可执行工具参考：正股或基准、经过产品映射验证的每日多倍杠杆/反向 ETF、经流动性/价差/IV 筛选的期权候选与策略建议（含单张参考权利金成本及高 IV 垂直价差提示），以及美股 CME、港交所 HKEX、离岸 SGX A50 与中金所 CFFEX 股指/宏观期货合约建议。历史计划使用保存时的价格口径和数据供应商继续结算。
- 模型研判会自动注入完整技术面计价上下文（涨跌幅、MA5 乖离、RSI14、支撑阻力位），并在单次调用内输出多空对抗依据（看多依据、看空反驳、计价评估与工具偏好），最终价位与盈亏比仍由本地量化规则硬校验。

```powershell
.\start_radar.bat probe
.\start_radar.bat collect
.\start_radar.bat paste
.\start_radar.bat news --limit 5
.\start_radar.bat analyze --event-id 7 --symbol SPY.US
.\start_radar.bat replay --event-id 7 --symbol SPY.US --through 2026-10-02
.\start_radar.bat track
.\start_radar.bat signals
.\start_radar.bat serve --port 8766
```

`paste` 可逐行输入正文，另起一行输入 `.` 保存。各入口可用 `--db` 指定 SQLite 路径，默认 `data/radar.sqlite3`。服务的 `--no-background` 可关闭周期任务，用于调试。

## 配置与数据

复制 [配置示例](.env.example) 到项目的 `.env`，只填要启用的项目。API 密钥和令牌保留在本机。模型使用 OpenAI 兼容接口，依次复用显式配置、`AI_Share` 的分析任务模型及 WebUI 设置。Finnhub 可以直接使用 `AI_Share` 的现有配置。美国经济分析局 RSS 提供独立的官方宏观资讯。分析任务的原模型不可用时，雷达会在同一授权端点验证并尝试已实测的轻量备用模型，并留下回退原因。没有可用模型时，正式 FOMC 决议采用可复现的本地规则，证据不足的事件进入 `WATCH`。手动录入默认走本地规则；在研判模式明确选择「模型」时，所选快讯文字会提交给配置的模型。

报价按长桥、嘉信、腾讯顺序降级。不复权日 K 按长桥、腾讯顺序降级。美股期权链按长桥、嘉信、Yahoo 顺序尝试。对于缺少报价时间或可用盘口的市场和合约，页面会显示当前状态。港股支持的股票期权可使用港交所至少延时 15 分钟的公开快照，部分上交所 ETF 期权可使用交易所公开盘口。候选记录保留交易所时间、币种及合约单位，覆盖范围见产品目录。长桥行情授权可用时，页面也会显示三市市场温度。ETF 映射见 [watchlist.json](watchlist.json)，杠杆倍数表示对应基准的每日目标。系统用途为资讯研究和模拟。

历史回放用信号日前的行情计算指标，下一交易日开始等待入场。持有 N 日在入场后的第 N 个交易日按收盘结算，止盈止损可从入场日生效。同日触发顺序不明时标记 `AMBIGUOUS`，日线缺口标记 `DATA_GAP`。模拟收益采用毛价格收益。

长桥聊天端可参照 [官方 MCP 接入说明](https://open.longbridge.com/docs/mcp/setup)，授权时选择所需行情权限。看板直接用行情 SDK，不依赖 MCP 会话。嘉信与长桥的可用能力取决于账户权限及当前令牌。

## Webhook 与通知

启用 `RADAR_WEBHOOK_TOKEN` 后，本地 `POST /api/webhook` 接收带 `Authorization: Bearer <token>` 的 JSON，字段为 `title`、可选 `url` 和 `body`。成功返回事件 ID，可重复提交。

通知默认 `dry-run`。设置 `RADAR_NOTIFY_MODE=live` 和 Discord 或 SMTP 配置后，程序仅为实时时点生成且通过校验的方向信号发送通知。邮箱仅接收最不利入场盈亏比至少 2.0 的信号。Discord 限频时按返回时间重试，结果不确定的投递保留状态供核对。音效可以在看板中启用。
