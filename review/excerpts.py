"""Shape what the primary analysis was given and concluded into short material for the review roles.

Everything here works on plain JSON-like values and never raises on odd shapes: a missing item is shown
as 缺失 rather than dropped, so the roles can tell "absent" from "not shown"."""

import json
import re

NEWS_LIMIT = 1500
PACK_LIMIT = 600
FUNDAMENTAL_LIMIT = 3000   # 800 cut the fundamentals inside revenue_yoy in run 38 (2026-12-22)
HK_LIMIT = 1600            # the HK data text is about 700 characters; the limit only guards against growth
LONG_ENOUGH_BARS = 130     # MA60 and a 60-day change or drawdown all fit inside this many bars
MISSING = "缺失"
_ITEM = re.compile(r"^\s*\d+\.\s", re.M)


def truncate(text, limit):
    text = "" if text is None else str(text)
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def compact(value, limit):
    """One compact line for any JSON-like value; long values are cut at `limit` characters."""
    if value is None or value == "" or value == {} or value == []:
        return MISSING
    if isinstance(value, str):
        return truncate(value, limit)
    try:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        text = str(value)
    return truncate(text, limit)


def _block(sections):
    return "\n".join(f"{name}：{value}" for name, value in sections)


def _mapping(value):
    return value if isinstance(value, dict) else {}


def clip(value, limit):
    """A text field: cut to `limit` characters; 缺失 when empty."""
    return truncate(value, limit) or MISSING


def conclusion_excerpt(result):
    """The primary analysis's final conclusion, read from the result the pipeline returns."""
    dashboard = _mapping(getattr(result, "dashboard", None))
    core = _mapping(dashboard.get("core_conclusion"))
    battle = _mapping(dashboard.get("battle_plan"))
    sniper = _mapping(battle.get("sniper_points"))
    strategy = _mapping(battle.get("position_strategy"))
    position = _mapping(core.get("position_advice"))
    intelligence = _mapping(dashboard.get("intelligence"))
    alerts = intelligence.get("risk_alerts")
    alerts = "；".join(str(item) for item in alerts) if isinstance(alerts, list) else alerts
    return _block([
        ("操作建议", clip(getattr(result, "operation_advice", None), 50)),
        ("趋势", clip(getattr(result, "trend_prediction", None), 50)),
        ("评分", clip(getattr(result, "sentiment_score", None), 20)),
        ("置信度", clip(getattr(result, "confidence_level", None), 20)),
        ("一句话决策", clip(core.get("one_sentence"), 200)),
        ("空仓者建议", clip(position.get("no_position"), 300)),
        ("持仓者建议", clip(position.get("has_position"), 300)),
        ("理想买入点", clip(sniper.get("ideal_buy"), 200)),
        ("止损位", clip(sniper.get("stop_loss"), 200)),
        ("目标位", clip(sniper.get("take_profit"), 200)),
        ("仓位建议", clip(strategy.get("suggested_position"), 200)),
        ("风险警报", clip(alerts, 400)),
        ("买入理由", clip(getattr(result, "buy_reason", None), 300)),
        ("核心看点", clip(getattr(result, "key_points", None), 400)),
    ])


def data_excerpt(context, news_context, pack_summary, hk_block=""):
    """The numbers behind the primary analysis: what it was given, not what it wrote."""
    context = _mapping(context)
    trend = _mapping(context.get("trend_analysis"))
    return _block([
        ("实时行情", compact(context.get("realtime"), 400)),
        ("今日K线", compact(context.get("today"), 400)),
        ("昨日K线", compact(context.get("yesterday"), 300)),
        ("趋势预判", compact({key: value for key, value in trend.items() if key != "quant_factors"}, 700)),
        ("量化因子", compact(trend.get("quant_factors"), 1200)),
        ("筹码", compact(context.get("chip"), 300)),
        ("资金流", compact(context.get("capital_flow"), 300)),
        ("估值与财务", compact(context.get("fundamental_context"), FUNDAMENTAL_LIMIT)),
        ("市场阶段", compact(context.get("market_phase_context"), 300)),
        ("大盘环境", compact(context.get("daily_market_context"), 400)),
        ("新闻情报", truncate(news_context, NEWS_LIMIT) or MISSING),
        ("数据块状态", truncate(pack_summary, PACK_LIMIT) or MISSING),
        ("港股扩展数据", truncate(hk_block, HK_LIMIT) or MISSING),
    ])


def value_excerpt(context):
    """Valuation and fundamentals for the first perspective analyst."""
    context = _mapping(context)
    realtime = _mapping(context.get("realtime"))
    pricing = {key: realtime[key] for key in ("price", "change_pct", "change_60d", "pe_ratio", "pb_ratio",
                                              "total_mv", "circ_mv", "currency")
               if realtime.get(key) is not None}
    return _block([
        ("当前行情", compact(pricing, 300)),
        ("估值与财务", compact(context.get("fundamental_context"), 1500)),
        ("业绩", compact(context.get("earnings"), 500)),
        ("机构持仓", compact(context.get("institution"), 300)),
        ("上市地", context.get("market") or "未知"),
        ("今日K线", compact(context.get("today"), 300)),
    ])


def event_excerpt(context, news_context, evidence, hk_block=""):
    """News, flows and market background for the second perspective analyst."""
    context = _mapping(context)
    flow_tools = ("capital_flow", "sector", "market_indices")
    flows = [item for item in evidence
             if any(tag in str(_mapping(item).get("source_tool")) for tag in flow_tools)]
    return _block([
        ("新闻情报", truncate(news_context, NEWS_LIMIT) or MISSING),
        ("资金与板块证据", compact(flows, 800)),
        ("大盘环境", compact(context.get("daily_market_context"), 500)),
        ("市场阶段", compact(context.get("market_phase_context"), 300)),
        ("资金流", compact(context.get("capital_flow"), 300)),
        ("港股扩展数据", truncate(hk_block, HK_LIMIT) or MISSING),
        ("当前价", compact(realtime_price(context), 50)),
    ])


def realtime_price(context):
    return _mapping(_mapping(context).get("realtime")).get("price")


def _kline_line(quant):
    """How many bars the primary analysis had, and what cannot be computed from too few of them."""
    bars = quant.get("bars_analyzed")
    count = bars if isinstance(bars, int) and not isinstance(bars, bool) and bars > 0 else None
    if count is None:
        return "K线：根数未知（MA60、60 日涨跌幅和最大回撤可能算不出来）"
    note = "" if count >= LONG_ENOUGH_BARS else f"（不足 {LONG_ENOUGH_BARS} 根，MA60、60 日涨跌幅和最大回撤可能算不出来）"
    return f"K线：{count} 根{note}"


HK_TEXT_LEAD = "港股扩展数据原文（主分析已经拿到；主分析引用的数字以它为准，不必重新取数）："


def known_data_inventory(context, news_context, hk_data=False, hk_block=""):
    """What the primary analysis already had, so the evidence gatherer looks elsewhere. The HK data it is also
    given as text, when there is any: it is what the primary quoted, and the gatherer has no tool for it."""
    context = _mapping(context)
    today = _mapping(context.get("today"))
    quant = _mapping(_mapping(context.get("trend_analysis")).get("quant_factors"))
    news = news_context if isinstance(news_context, str) else ""

    def yes(present):
        return "有" if present else "无"

    lines = [
        f"分析日期：{today.get('date') or context.get('date') or '未知'}",
        _kline_line(quant),
        f"实时行情：{yes(context.get('realtime'))}",
        f"趋势预判和量化因子：{yes(context.get('trend_analysis'))}",
        f"筹码分布：{yes(context.get('chip'))}",
        f"资金流：{yes(context.get('capital_flow'))}",
        f"估值与财务数据：{yes(context.get('fundamental_context'))}",
        f"新闻情报：{len(_ITEM.findall(news))} 条",
        f"港股扩展数据（卖空、港股通、美股对应）：{yes(hk_data)}",
    ]
    if hk_block:
        lines.append(HK_TEXT_LEAD + "\n" + truncate(hk_block, HK_LIMIT))
    return "\n".join(lines)
