const byId = id => document.getElementById(id);
const radarUrl = path => new URL(path.replace(/^\//, ""), document.baseURI);
const markets = {US: "美股", HK: "港股", CN: "A 股"};
const sourceNames = {
  federal_reserve: "美联储", hkex: "港交所", sse: "上交所", manual: "手动录入", webhook: "Webhook",
  wallstreetcn: "华尔街见闻", sina: "新浪 7×24", sina_7x24: "新浪 7×24", jin10: "金十快讯", cnbc: "CNBC",
  finnhub: "Finnhub", us_bea: "美国经济分析局", longbridge: "长桥", longbridge_news: "长桥资讯", tencent: "腾讯行情", schwab: "嘉信",
  yfinance: "Yahoo Finance", collect: "资讯采集", quotes: "市场行情",
  track: "模拟跟踪", notifications: "通知", analyze: "信号研判",
};
const statusNames = {
  WATCH: "观望", LONG: "看多", SHORT: "看空", PENDING: "待入场", OPEN: "跟踪中",
  EXPIRED: "未入场到期", SETTLED: "已结算", AMBIGUOUS: "触发顺序待确认", DATA_GAP: "行情缺口",
  WIN: "盈利", LOSS: "亏损", FLAT: "持平", TAKE_PROFIT: "止盈", STOP_LOSS: "止损",
  TIME_EXIT: "到期结算", ENTRY_WINDOW_EXPIRED: "入场窗口已结束", INTRADAY_SEQUENCE_UNKNOWN: "盘中先后无法确定",
  available: "可用", unavailable: "暂不可用", no_match: "暂无符合筛选条件的合约", watch_only: "观望参考",
  BUY_TO_OPEN: "做多开仓", SELL_TO_OPEN: "做空开仓", micro: "微型", mini: "小型", standard: "标准",
  rules: "本地规则", auto: "自动", llm: "模型", live: "实时模拟", replay: "历史回放",
};
const prices = new Intl.NumberFormat("zh-CN", {maximumFractionDigits: 4});
const smallNumbers = new Intl.NumberFormat("zh-CN", {maximumFractionDigits: 2});
const marketTime = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", hour12: false,
});

let snapshot = {};
let online = false;
let fallbackTimer;
let toastTimer;
let audio;
let sound = false;
let knownSignals = null;
let streamRevision = 0;
let currentEvent = null;
const renderKeys = new Map();

function displayName(value) {
  return sourceNames[value] || statusNames[value] || markets[value] || value || "—";
}

function element(tag, cls, value) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (value !== undefined && value !== null) node.textContent = value;
  return node;
}

function numeric(value) {
  return (typeof value === "number" || typeof value === "string" && value.trim()) && Number.isFinite(Number(value));
}

function number(value, formatter = prices) {
  return numeric(value) ? formatter.format(Number(value)) : "—";
}

function percent(value, sign = false) {
  if (!numeric(value)) return "—";
  const amount = Number(value);
  return (sign && amount > 0 ? "+" : "") + smallNumbers.format(amount) + "%";
}

function color(value) {
  if (!numeric(value)) return "";
  return Number(value) > 0 ? "positive" : Number(value) < 0 ? "negative" : "";
}

function timeNode(value) {
  if (!value) return element("span", "", "—");
  const date = new Date(value);
  if (!Number.isFinite(date.getTime())) return element("span", "", value);
  const node = element("time", "", marketTime.format(date));
  node.dateTime = value;
  node.title = date.toLocaleString("zh-CN", {timeZone: "Asia/Shanghai"}) + "（北京时间）";
  return node;
}

function linkFor(report) {
  const label = displayName(report.source);
  if (!report.url) return element("span", "", label);
  try {
    const url = new URL(report.url);
    if (url.protocol !== "https:" && url.protocol !== "http:") return element("span", "", label);
    const link = element("a", "source-link", label);
    link.href = url.href;
    link.target = "_blank";
    link.rel = "noreferrer noopener";
    link.title = report.title || "查看原文";
    return link;
  } catch {
    return element("span", "", label);
  }
}

function pill(value, cls = "") {
  return element("span", "pill " + cls, displayName(value));
}

function empty(value) {
  return element("p", "empty", value);
}

function redraw(key, data, render, force = false) {
  const signature = JSON.stringify(data);
  if (!force && renderKeys.get(key) === signature) return;
  renderKeys.set(key, signature);
  render(data);
}

function makeTable(columns, rows, label) {
  const table = element("table");
  table.setAttribute("aria-label", label);
  const header = table.createTHead().insertRow();
  for (const heading of columns) {
    const cell = element("th", "", heading);
    cell.scope = "col";
    header.append(cell);
  }
  const body = table.createTBody();
  for (const row of rows) {
    const tr = body.insertRow();
    for (const data of row) {
      const cell = tr.insertCell();
      if (data instanceof Node) cell.append(data);
      else cell.textContent = data ?? "—";
    }
  }
  const wrapper = element("div", "table-scroll");
  wrapper.append(table);
  return wrapper;
}

function renderMarkets(quotes) {
  const cards = Object.entries(markets).map(([market, label]) => {
    const row = quotes[market] || {};
    const quote = Array.isArray(row) ? row[0] || {} : row;
    const card = element("article", "market");
    const top = element("div", "market-label");
    top.append(element("h3", "", label), element("span", "", [quote.label || quote.name, quote.symbol].filter(Boolean).join(" · ")));
    const values = element("div", "market-values");
    values.append(element("span", "price numeric", number(quote.price)),
      element("span", "numeric " + color(quote.change_pct), percent(quote.change_pct, true)));
    const bottom = element("div", "market-subline");
    const provider = quote.provider || quote.source;
    const status = quote.error ? "行情暂不可用" : [displayName(provider), quote.stale ? "缓存或延迟" : ""].filter(Boolean).join(" · ");
    const labelNode = element("span", (quote.error || quote.stale) ? "warning" : "", status);
    if (quote.error) labelNode.title = String(quote.error);
    bottom.append(labelNode, timeNode(quote.source_time));
    card.append(top, values, bottom);
    if (quote.temperature?.status === "available") {
      const reading = quote.temperature;
      const label = [numeric(reading.temperature) ? number(reading.temperature, smallNumbers) : "", reading.description]
        .filter(Boolean).join(" · ");
      if (label) card.append(element("p", "market-temperature", "市场温度 " + label));
    }
    return card;
  });
  byId("markets").replaceChildren(...cards);
}

function groupTable(data, title) {
  const section = element("section");
  section.append(element("h3", "", title));
  const rows = Array.isArray(data) ? data.map(row => [row.label || row.market || row.source || row.key, row]) : Object.entries(data || {});
  if (!rows.length) {
    section.append(element("p", "excerpt", "暂无统计"));
    return section;
  }
  section.append(makeTable(["分类", "样本", "结算", "胜率"], rows.map(([key, row]) => [
    displayName(key), number(row.total ?? row.count), number(row.settled),
    percent(row.win_rate ?? row.win_rate_pct),
  ]), title));
  return section;
}

function renderStats(stats) {
  const winRate = stats.win_rate ?? stats.win_rate_pct;
  const values = [
    ["实时研判", number(stats.total ?? 0)],
    ["已结算", number(stats.settled ?? 0)],
    ["胜率", percent(winRate)],
    ["平均毛收益", percent(stats.avg_return_pct, true)],
  ];
  byId("metrics").replaceChildren(...values.map(([label, value]) => {
    const cell = element("div", "metric");
    cell.append(element("span", "", label), element("strong", "numeric", value));
    return cell;
  }));
  const parts = [groupTable(stats.by_market, "按市场"), groupTable(stats.by_source, "按资讯源")];
  if (numeric(stats.wins) || stats.replay) {
    const sample = element("p", "excerpt");
    const replay = stats.replay || {};
    sample.textContent = [
      "实时盈利 " + number(stats.wins ?? 0) + " 条",
      numeric(stats.realized_reward_risk) ? "已实现盈亏比 " + number(stats.realized_reward_risk, smallNumbers) : "",
      stats.replay ? "回放 " + number(replay.total ?? 0) + " 条，已结算 " + number(replay.settled ?? 0) + " 条" : "",
    ].filter(Boolean).join(" · ");
    parts.push(sample);
  }
  if (stats.states && Object.keys(stats.states).length) {
    const status = element("p", "excerpt");
    status.textContent = Object.entries(stats.states).map(([key, value]) => displayName(key) + " " + number(value)).join(" · ");
    parts.push(status);
  }
  byId("breakdown").replaceChildren(...parts);
}

function summaryFrom(value) {
  const text = String(value || "").replace(/<[^>]*>/g, "").replace(/\s+/g, " ").trim();
  return text.length > 200 ? text.slice(0, 200) + "…" : text;
}

function renderNews(events) {
  const filter = byId("news-filter");
  const selected = filter.value;
  const options = [...new Set(events.flatMap(event => (event.sources || []).map(report => report.source)))].filter(Boolean);
  const newOptions = [new Option("全部来源", ""), ...options.map(source => new Option(displayName(source), source))];
  if (JSON.stringify(options) !== filter.dataset.sources) {
    filter.replaceChildren(...newOptions);
    filter.dataset.sources = JSON.stringify(options);
    if (options.includes(selected)) filter.value = selected;
  }
  const visible = filter.value ? events.filter(event => event.sources?.some(report => report.source === filter.value)) : events;
  byId("news-count").textContent = "显示 " + visible.length + " 条";
  const cards = visible.map(event => {
    const card = element("article", "news-card");
    const header = element("div", "card-header");
    const button = element("button", "plain", "研判");
    button.type = "button";
    button.addEventListener("click", () => openAnalyze(event));
    header.append(element("h3", "", event.title), button);
    const meta = element("div", "card-meta");
    meta.append(timeNode(event.published_at || event.created_at), ...(event.sources || []).map(linkFor));
    card.append(header, meta);
    const summary = summaryFrom(event.sources?.find(report => report.body)?.body);
    if (summary && summary !== event.title) card.append(element("p", "excerpt", summary));
    return card;
  });
  byId("news-list").replaceChildren(...(cards.length ? cards : [empty("暂无符合条件的快讯")]));
}

function fields(rows) {
  const table = element("dl", "field-grid");
  for (const [key, value] of rows) {
    const cell = element("div");
    cell.append(element("dt", "", key), element("dd", "", value));
    table.append(cell);
  }
  return table;
}

function addTools(card, signal, expanded) {
  const tools = signal.tools || signal.candidates;
  if (!tools) return;
  const details = element("details");
  details.dataset.detail = signal.id + ":tools";
  details.open = expanded.has(details.dataset.detail);
  details.append(element("summary", "", "ETF、期权与期货建议"));

  const etfs = tools.etfs || [];
  const etfList = element("ul");
  for (const etf of etfs) {
    const item = element("li");
    const multiple = numeric(etf.multiple) ? " · 每日 " + number(etf.multiple) + "×" : "";
    item.append(element("span", "", [etf.symbol, etf.label].filter(Boolean).join(" ") + multiple));
    if (etf.reference) {
      const reference = linkFor({source: "产品资料", url: etf.reference});
      item.append(" · ", reference);
    }
    etfList.append(item);
  }
  details.append(etfList.childElementCount ? etfList : element("p", "", "暂无符合的 ETF 候选"));

  const options = tools.options || {};
  const optAdvice = options.strategy_advice;
  if (optAdvice?.summary) {
    details.append(element("p", optAdvice.mode === "vertical_spread" ? "warning" : "",
      "期权策略：" + (optAdvice.strategy ? optAdvice.strategy + " — " : "") + optAdvice.summary));
  }
  const contracts = Array.isArray(options) ? options : options.items || [];
  if (contracts.length) {
    details.append(element("p", "", "期权 · " + displayName(options.source)));
    details.append(makeTable(["合约", "到期", "买盘 / 卖盘", "单张参考成本", "价差", "持仓量", "隐含波动率"], contracts.map(contract => {
      const identity = element("div", "");
      const label = contract.symbol || [contract.type, contract.strike].filter(Boolean).join(" ");
      identity.append(contract.source_url ? linkFor({source: label, url: contract.source_url}) : element("span", "", label));
      if (contract.source_time) {
        const timestamp = element("div", "card-meta");
        timestamp.append(timeNode(contract.source_time));
        identity.append(timestamp);
      }
      const units = {per_share: "每股", per_etf_unit: "每份 ETF"};
      const quote = element("div", "", number(contract.bid) + " / " + number(contract.ask));
      const detail = [contract.currency, units[contract.price_unit],
        numeric(contract.contract_size) ? "合约单位 " + number(contract.contract_size) : ""].filter(Boolean);
      if (detail.length) quote.append(element("div", "card-meta", detail.join(" · ")));
      const notional = numeric(contract.contract_notional)
        ? number(contract.contract_notional, smallNumbers) + (contract.currency ? " " + contract.currency : "")
        : "—";
      return [
        identity,
        [contract.expiry, numeric(contract.dte) ? number(contract.dte) + " 天" : ""].filter(Boolean).join(" · "),
        quote, notional, percent(contract.spread_pct),
        number(contract.open_interest) + (contract.open_interest_basis === "previous_day_gross" ? " · 前日" : ""),
        element("span", contract.high_iv ? "warning" : "",
          percent(numeric(contract.implied_volatility) ? Number(contract.implied_volatility) * 100 : null) + (contract.high_iv ? " · 高" : "")),
      ];
    }), "期权候选"));
    const publishedDelays = contracts.map(contract => Number(contract.delay_minutes_min)).filter(value => value > 0);
    if (publishedDelays.length) {
      details.append(element("p", "warning", "交易所快照至少延时 " + number(Math.min(...publishedDelays)) + " 分钟。"));
    } else if (contracts.some(contract => contract.time_basis === "exchange_snapshot")) {
      details.append(element("p", "", "交易所公开报价快照。"));
    }
    if (contracts.some(contract => contract.time_basis === "last_trade")) {
      details.append(element("p", "", "部分合约的时间依据为最近成交。"));
    }
  } else {
    details.append(element("p", "", "期权 · " + (options.error || displayName(options.status || "unavailable"))));
  }
  const note = options.alternatives_note || options.note;
  if (note) {
    const threshold = numeric(options.high_iv_threshold) ? "筛选标记阈值 " + percent(Number(options.high_iv_threshold) * 100) + "。 " : "";
    details.append(element("p", "warning", threshold + note));
  }
  const catalog = options.catalog;
  if (Array.isArray(catalog)) {
    const productList = element("ul");
    for (const entry of catalog) {
      const item = element("li");
      const label = typeof entry === "string" ? entry : entry.label || entry.name || entry.symbol;
      if (!label) continue;
      const reference = typeof entry === "object" && (entry.reference || entry.url);
      item.append(reference ? linkFor({source: label, url: reference}) : element("span", "", label));
      productList.append(item);
    }
    if (productList.childElementCount) details.append(element("p", "", "交易所产品资料"), productList);
  }
  const futures = tools.futures;
  if (futures) {
    const futItems = futures.items || [];
    if (futItems.length) {
      details.append(element("p", "", "股指与宏观期货建议"));
      if (futures.strategy_advice?.summary) {
        details.append(element("p", "", futures.strategy_advice.summary));
      }
      details.append(makeTable(["期货合约", "建议方向", "交易所 / 级别", "合约乘数", "参考报价", "交易时段"], futItems.map(item => {
        const identity = element("div", "");
        const title = [item.symbol, item.label].filter(Boolean).join(" ");
        identity.append(item.reference ? linkFor({source: title, url: item.reference}) : element("span", "", title));
        const actionCls = item.action === "BUY_TO_OPEN" ? "positive" : item.action === "SELL_TO_OPEN" ? "negative" : "";
        const quote = item.quote;
        const quoteText = quote && numeric(quote.price)
          ? number(quote.price, smallNumbers) + (numeric(quote.change_pct) ? " (" + percent(quote.change_pct, true) + ")" : "")
          : "目录规格";
        return [
          identity,
          element("span", actionCls, item.action_label || displayName(item.action)),
          [item.exchange, displayName(item.tier)].filter(Boolean).join(" · "),
          item.multiplier || "—",
          quoteText,
          item.session || "—",
        ];
      }), "期货建议"));
      if (futures.strategy_advice?.risk_notice) {
        details.append(element("p", "warning", futures.strategy_advice.risk_notice));
      }
    } else if (futures.note) {
      details.append(element("p", "", "期货 · " + futures.note));
    }
  }
  card.append(details);
}

function renderSignals(signals) {
  const container = byId("signal-list");
  const expanded = new Set([...container.querySelectorAll("details[open]")].map(node => node.dataset.detail));
  const filter = byId("signal-filter").value;
  const visible = filter ? signals.filter(signal => [signal.origin, signal.plan?.direction, signal.latest_result?.status].includes(filter)) : signals;
  byId("signal-count").textContent = "显示 " + visible.length + " 条";
  const cards = visible.map(signal => {
    const plan = signal.plan || {};
    const result = signal.latest_result || {};
    const technical = signal.snapshot || {};
    const direction = plan.direction;
    const card = element("article", "signal-card");
    const header = element("div", "signal-title");
    header.append(element("h3", "", signal.symbol || "—"),
      pill(direction, direction === "LONG" ? "positive" : direction === "SHORT" ? "negative" : "warning"),
      pill(signal.origin));
    card.append(header);
    const event = snapshot.events?.find(item => item.id === signal.event_id);
    const eventTitle = signal.event_title || event?.title;
    if (eventTitle) card.append(element("p", "excerpt", eventTitle));

    const meta = element("div", "card-meta");
    meta.append(element("span", "", [displayName(signal.market), signal.signal_day, displayName(plan.model)].filter(Boolean).join(" · ")));
    const reports = event?.sources || signal.sources || [];
    if (Array.isArray(reports)) meta.append(...reports.map(item => typeof item === "object" ? linkFor(item) : element("span", "", displayName(item))));
    if (plan.evidence_url && !reports.some?.(report => report.url === plan.evidence_url)) {
      meta.append(linkFor({source: plan.evidence_source || "研判依据", url: plan.evidence_url}));
    }
    card.append(meta);

    if (direction === "LONG" || direction === "SHORT") {
      card.append(fields([
        ["模拟入场", number(plan.entry_low) + "–" + number(plan.entry_high)],
        ["盈亏比", number(plan.reward_risk, smallNumbers)],
        ["止盈", number(plan.take_profit)], ["止损", number(plan.stop_loss)],
        ["等待入场", number(plan.entry_wait_sessions) + " 个交易日"],
        ["持有期", number(plan.holding_days) + " 个交易日"],
      ]));
    } else if (numeric(plan.candidate_reward_risk)) {
      card.append(fields([["候选方向", displayName(plan.proposed_direction)], ["候选盈亏比", number(plan.candidate_reward_risk)]]));
    }

    const evidence = element("details");
    evidence.dataset.detail = signal.id + ":evidence";
    evidence.open = expanded.has(evidence.dataset.detail);
    evidence.append(element("summary", "", "研判依据与行情校验"));
    if (plan.reason) evidence.append(element("p", "", plan.reason));
    if (plan.bull_case) evidence.append(element("p", "", "看多依据：" + plan.bull_case));
    if (plan.bear_case) evidence.append(element("p", "", "看空反驳：" + plan.bear_case));
    if (plan.priced_in_note) evidence.append(element("p", "", "计价评估：" + plan.priced_in_note));
    if (plan.instrument_bias) evidence.append(element("p", "", "工具偏好：" + plan.instrument_bias));
    if (plan.evidence_summary && plan.evidence_summary !== plan.reason) evidence.append(element("p", "", plan.evidence_summary));
    if (plan.model_fallback) evidence.append(element("p", "warning", plan.model_fallback));
    if (technical.as_of) evidence.append(fields([
      ["行情截至", technical.as_of], ["来源", displayName(technical.provider)],
      ["收盘", number(technical.close)], ["ATR 14", number(technical.atr14, smallNumbers)],
      ["RSI 14", number(technical.rsi14, smallNumbers)], ["MA 5", number(technical.ma5, smallNumbers)],
      ["支撑", number(technical.support)], ["阻力", number(technical.resistance)],
    ]));
    card.append(evidence);

    if (result.status || direction !== "WATCH") {
      const summary = element("p", "result");
      const status = displayName(result.status || "PENDING");
      const termination = result.exit_reason ? " · " + displayName(result.exit_reason) : "";
      const gap = result.missing_day ? " · " + result.missing_day : "";
      summary.append(status + termination + gap);
      if (numeric(result.return_pct)) summary.append(" · ", element("strong", color(result.return_pct), percent(result.return_pct, true)));
      card.append(summary);
    }
    if (result.entry_day || result.exit_day) {
      card.append(fields([
        ["入场", (result.entry_day || "—") + " · " + number(result.entry_price)],
        ["退出", (result.exit_day || "—") + " · " + number(result.exit_price)],
      ]));
    }
    if (result.marks && (result.entry_day || direction !== "WATCH")) {
      const marks = element("div", "marks");
      for (const label of ["T+1", "T+3", "T+5"]) {
        const mark = result.marks[label];
        const block = element("div");
        block.append(element("span", "", label), element("strong", "numeric " + color(mark?.return_pct), percent(mark?.return_pct, true)));
        if (mark?.day) block.title = mark.day;
        marks.append(block);
      }
      card.append(marks);
    }
    addTools(card, signal, expanded);
    if (direction !== "WATCH" && ["PENDING", "OPEN", "DATA_GAP", undefined].includes(result.status)) {
      const actions = element("div", "result-actions");
      const track = element("button", "plain", "跟踪本条");
      track.type = "button";
      track.addEventListener("click", () => requestAction(track, "/api/track", {signal_id: signal.id}, "已提交跟踪"));
      actions.append(track);
      card.append(actions);
    }
    return card;
  });
  container.replaceChildren(...(cards.length ? cards : [empty("暂无符合条件的信号")]));
}

function renderSources(sources) {
  if (!sources.length) {
    byId("source-list").replaceChildren(empty("等待采集"));
    return;
  }
  byId("source-list").replaceChildren(makeTable(["来源", "条数", "状态"], sources.map(source => [
    displayName(source.source), number(source.received),
    source.error ? element("span", "warning", String(source.error)) : element("span", "positive", "正常"),
  ]), "资讯源状态"));
}

function renderSettings(settings) {
  const value = byId("integration-status");
  value.hidden = !settings.mode;
  const mode = settings.mode === "dry-run" ? "试运行" : settings.mode === "live" ? "发送" : settings.mode;
  value.textContent = [
    "通知 " + mode,
    "Discord " + (settings.discord_configured ? "已配置" : "未配置"),
    "邮件 " + (settings.email_configured ? "已配置" : "未配置"),
    "Webhook " + (settings.webhook_enabled ? "已启用" : "未启用"),
  ].join(" · ");
}

function renderErrors(errors) {
  const rows = Object.entries(errors).filter(([, message]) => message);
  const list = byId("system-errors");
  list.hidden = !rows.length;
  list.replaceChildren(...rows.map(([key, value]) => element("li", "", displayName(key) + " · " + String(value))));
}

function playSound() {
  if (!sound || !audio || audio.state !== "running") return;
  const oscillator = audio.createOscillator();
  const volume = audio.createGain();
  const start = audio.currentTime;
  oscillator.type = "sine";
  oscillator.frequency.setValueAtTime(540, start);
  oscillator.frequency.setValueAtTime(740, start + 0.1);
  volume.gain.setValueAtTime(0.04, start);
  volume.gain.exponentialRampToValueAtTime(0.001, start + 0.27);
  oscillator.connect(volume).connect(audio.destination);
  oscillator.start(start);
  oscillator.stop(start + 0.28);
}

function acceptState(data) {
  const signals = data.signals || [];
  if (Array.isArray(data.signals)) {
    if (knownSignals !== null && signals.some(signal =>
      signal.origin === "live" && ["LONG", "SHORT"].includes(signal.plan?.direction) && !knownSignals.has(signal.id))) playSound();
    knownSignals ??= new Set();
    for (const signal of signals) knownSignals.add(signal.id);
  }
  snapshot = data;
  const updated = byId("updated");
  updated.replaceChildren(data.updated_at ? timeNode(data.updated_at) : "等待刷新");
  if (Array.isArray(data.running) && data.running.length) {
    updated.append(" · " + data.running.map(displayName).join("、") + "中");
  }
  redraw("markets", data.quotes || {}, renderMarkets);
  redraw("stats", data.stats || {}, renderStats);
  redraw("events", data.events || [], renderNews);
  redraw("signals", signals, renderSignals, renderKeys.get("signals") === undefined);
  redraw("sources", data.sources || [], renderSources);
  redraw("errors", data.errors || {}, renderErrors);
  redraw("settings", data.settings || {}, renderSettings);
}

function connection(status, live) {
  const label = byId("connection");
  label.dataset.online = String(live);
  label.textContent = status;
}

async function getState() {
  const startedAt = streamRevision;
  try {
    const response = await fetch(radarUrl("/api/state"), {cache: "no-store"});
    if (!response.ok) throw new Error("状态读取失败");
    const data = await response.json();
    if (startedAt === streamRevision) acceptState(data);
    if (!online) connection("轮询连接", true);
  } catch {
    if (!online) connection("连接中断", false);
  }
}

async function send(path, data) {
  const response = await fetch(radarUrl(path), {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(data),
  });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    const value = payload.detail || payload.error || payload.message;
    throw new Error(typeof value === "string" ? value : "请求失败（HTTP " + response.status + "）");
  }
  return payload;
}

function notify(message) {
  clearTimeout(toastTimer);
  const toast = byId("toast");
  toast.textContent = message;
  toast.hidden = false;
  toastTimer = setTimeout(() => { toast.hidden = true; }, 5000);
}

function loading(button, label) {
  const previous = button.textContent;
  button.disabled = true;
  button.textContent = label;
  return () => {
    button.disabled = false;
    button.textContent = previous;
  };
}

async function requestAction(button, path, data, message) {
  const done = loading(button, "处理中");
  try {
    await send(path, data);
    notify(message);
    await getState();
  } catch (error) {
    notify(error.message);
  } finally {
    done();
  }
}

function showError(id, message) {
  const box = byId(id);
  box.textContent = message;
  box.hidden = !message;
}

function openAnalyze(event) {
  currentEvent = event;
  byId("analyze-event").textContent = event.title;
  const form = byId("analyze-form");
  const source = event.sources?.[0]?.source;
  form.reset();
  form.elements.symbol.value = ["federal_reserve", "cnbc", "finnhub"].includes(source)
    ? "SPY.US" : source === "hkex" ? "02800.HK" : "";
  showError("analyze-error", "");
  const modeHelp = byId("mode-help");
  modeHelp.hidden = !(event.sources || []).some(report => ["manual", "webhook"].includes(report.source));
  modeHelp.textContent = "手动内容在自动模式下使用本地规则。选择模型模式将把当前标题和正文发到已配置的模型。";
  byId("analyze-dialog").showModal();
  form.elements.symbol.focus();
}

byId("news-filter").addEventListener("change", () => renderNews(snapshot.events || []));
byId("signal-filter").addEventListener("change", () => renderSignals(snapshot.signals || []));
byId("collect").addEventListener("click", event => requestAction(event.currentTarget, "/api/collect", {}, "采集已提交"));
byId("track").addEventListener("click", event => requestAction(event.currentTarget, "/api/track", {}, "跟踪已更新"));
byId("sound").addEventListener("click", async event => {
  const button = event.currentTarget;
  if (sound) {
    sound = false;
  } else {
    try {
      const Audio = window.AudioContext || window.webkitAudioContext;
      if (!Audio) throw new Error();
      audio ||= new Audio();
      await audio.resume();
      sound = audio.state === "running";
    } catch {
      notify("浏览器暂时无法启用声音");
    }
  }
  button.textContent = sound ? "声音开" : "声音关";
  button.setAttribute("aria-pressed", String(sound));
});
byId("paste").addEventListener("click", () => {
  const form = byId("paste-form");
  form.reset();
  showError("paste-error", "");
  byId("paste-dialog").showModal();
  form.elements.title.focus();
});
document.querySelectorAll("[data-close]").forEach(button =>
  button.addEventListener("click", () => button.closest("dialog").close()));

byId("paste-form").addEventListener("submit", async event => {
  event.preventDefault();
  const form = event.currentTarget;
  const values = new FormData(form);
  const title = values.get("title").trim();
  if (!title) {
    showError("paste-error", "请输入标题");
    return;
  }
  const done = loading(form.querySelector("[type=submit]"), "保存中");
  showError("paste-error", "");
  try {
    const response = await send("/api/news", {title, url: values.get("url").trim() || null, body: values.get("body")});
    byId("paste-dialog").close();
    const counts = response.result || {};
    notify(counts.already_seen ? "该来源记录已存在" : "快讯已保存");
    await getState();
    const symbol = values.get("symbol").trim().toUpperCase();
    if (symbol && response.event_id) {
      try {
        await send("/api/analyze", {event_id: response.event_id, symbol, mode: "auto"});
        notify("快讯已保存，研判完成");
        await getState();
      } catch (error) {
        notify("快讯已保存。研判失败 · " + error.message);
      }
    }
  } catch (error) {
    showError("paste-error", error.message);
  } finally {
    done();
  }
});

byId("analyze-form").addEventListener("submit", async event => {
  event.preventDefault();
  const form = event.currentTarget;
  const values = new FormData(form);
  const symbol = values.get("symbol").trim().toUpperCase();
  if (!symbol || !currentEvent) return;
  const done = loading(form.querySelector("[type=submit]"), "研判中");
  showError("analyze-error", "");
  try {
    const result = await send("/api/analyze", {event_id: currentEvent.id, symbol, mode: values.get("mode")});
    byId("analyze-dialog").close();
    const direction = result.signal?.plan?.direction;
    notify(direction ? "研判完成 · " + displayName(direction) : "研判完成");
    await getState();
  } catch (error) {
    showError("analyze-error", error.message);
  } finally {
    done();
  }
});

function startFallback() {
  if (fallbackTimer) return;
  fallbackTimer = setInterval(() => { if (!document.hidden) getState(); }, 15000);
}

getState();
if ("EventSource" in window) {
  const stream = new EventSource(radarUrl("/api/stream"));
  stream.addEventListener("open", () => {
    online = true;
    connection("实时连接", true);
    clearInterval(fallbackTimer);
    fallbackTimer = undefined;
  });
  stream.addEventListener("state", event => {
    try {
      acceptState(JSON.parse(event.data));
      streamRevision += 1;
      connection("实时连接", true);
    } catch {
      connection("数据更新失败", false);
    }
  });
  stream.addEventListener("error", () => {
    online = false;
    connection("正在重连", false);
    startFallback();
  });
} else {
  startFallback();
}
