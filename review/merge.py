"""Downgrade-only merge: fixed rules, pure code, no model calls.

The verdict comes from the devil's advocate, but it only counts when an independent source
corroborates it (a perspective strictly below the primary, or two contradicting pieces of evidence).
Whatever is changed is changed on a deep copy of the result; the caller swaps the copy in."""

import copy
import re
from dataclasses import dataclass
from typing import Optional, Tuple

ADVICE_RANKS = {"加仓": 6, "买入": 5, "持有": 4, "观望": 3, "减仓": 2, "卖出": 1, "回避": 0}
SIGNAL_RANKS = {"strong_buy": 6, "buy": 5, "hold": 4, "sell": 2, "strong_sell": 1}
MIN_CONTRADICTING = 2
DOWNGRADE, TIGHTEN_STOP, NONE = "downgrade_to_watch", "tighten_stop", "none"
SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}
WATCH = "观望"
WATCH_SIGNAL_TYPE = "🟡持有观望"
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_PRICE_BAND = (0.2, 5.0)       # a number counts as a price only within this band around the current one
_POSITION = re.compile(r"(\d+(?:\.\d+)?)\s*(?:[-~～至到]\s*(\d+(?:\.\d+)?))?\s*成")


@dataclass(frozen=True)
class Decision:
    action: str = NONE
    reason: str = ""              # why nothing changed, or what the devil asked for
    corroboration: str = ""       # the second vote, as shown in the report
    devil_verdict: str = "none"   # the devil's own verdict, kept even when nothing was applied
    new_stop: Optional[float] = None


def advice_rank(advice):
    """The rank of an advice, or None when it is not recognised. An advice that starts with a known one ranks as
    that one ("持有观察" as 持有, which is how the project shows it): a review that could not rank it could never
    act on it. The known word has to come first, so "不建议持有" is not taken for 持有."""
    advice = str(advice or "").strip()
    for known in sorted(ADVICE_RANKS, key=len, reverse=True):
        if advice.startswith(known):
            return ADVICE_RANKS[known]
    return None


def _sub(mapping, key):
    """The dict at mapping[key], created when missing."""
    value = mapping.get(key)
    if not isinstance(value, dict):
        value = {}
        mapping[key] = value
    return value


def _text(result, name):
    return str(getattr(result, name, "") or "")


def _dashboard(result):
    dashboard = getattr(result, "dashboard", None)
    if not isinstance(dashboard, dict):
        dashboard = {}
        setattr(result, "dashboard", dashboard)
    return dashboard


def current_stop(dashboard):
    """The first number in the stop-loss text, and the text itself."""
    battle = _mapping(dashboard).get("battle_plan")
    text = str(_mapping(_mapping(battle).get("sniper_points")).get("stop_loss") or "")
    match = _NUMBER.search(text)
    return (float(match.group()) if match else None), text


def _price(text, price):
    """The first number in `text` that could be a price of this stock; None when there is none (or no price)."""
    if price is None:
        return None
    for match in _NUMBER.finditer(str(text or "")):
        value = float(match.group())
        if _PRICE_BAND[0] * price <= value <= _PRICE_BAND[1] * price:
            return value
    return None


def _min_position(text):
    """The smallest position, in 成, that the text suggests; None when it names none ("2-3成" is 2)."""
    match = _POSITION.search(str(text or ""))
    return float(match.group(1)) if match else None


def check_plan(result):
    """Whether the battle plan adds up, read from its numbers, for a long entry. Pure code: what it finds is
    reported and handed to the devil's advocate, it never changes the result. Never raises."""
    price = getattr(result, "current_price", None)
    price = price if isinstance(price, (int, float)) and not isinstance(price, bool) and price > 0 else None
    dashboard = _mapping(getattr(result, "dashboard", None))
    battle = _mapping(dashboard.get("battle_plan"))
    sniper, strategy = _mapping(battle.get("sniper_points")), _mapping(battle.get("position_strategy"))
    buy = _price(sniper.get("ideal_buy"), price)
    target = _price(sniper.get("take_profit"), price)
    stop = _price(current_stop(dashboard)[1], price)
    if price is None or (buy is None and stop is None):
        return {"status": "skipped", "flags": []}
    flags = []
    if buy is not None and stop is not None and stop >= buy:
        flags.append(f"止损价 {stop:g} 不低于理想买入点 {buy:g}")
    if buy is not None and target is not None and target <= buy:
        flags.append(f"目标位 {target:g} 不高于理想买入点 {buy:g}")
    if None not in (buy, stop, target) and stop < buy < target:
        ratio = (target - buy) / (buy - stop)
        if ratio < 1:
            flags.append(f"首个目标位的盈亏比约 {ratio:.1f}，不足 1")
    if stop is not None and stop >= price:
        flags.append(f"止损价 {stop:g} 不低于现价 {price:g}")
    advice = str(getattr(result, "operation_advice", "") or "")
    position = _min_position(strategy.get("suggested_position"))
    rank = advice_rank(advice)
    if rank is not None and rank <= ADVICE_RANKS[WATCH] and position is not None and position >= 1:
        flags.append(f"操作建议是「{advice}」，仓位建议却是至少 {position:g} 成")
    return {"status": "flagged" if flags else "ok", "flags": flags}


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _corroboration(primary_rank, perspectives, evidence):
    for label, data in perspectives:
        rank = SIGNAL_RANKS.get(_mapping(data).get("signal"))
        if rank is not None and rank < primary_rank:
            return f"{label}：{data['signal']}"
    contradicting = sum(1 for item in evidence if _mapping(item).get("bearing") == "contradicts")
    if contradicting >= MIN_CONTRADICTING:
        return f"{contradicting} 条反驳证据"
    return ""


def evaluate(primary_advice, devil, perspectives, evidence, *, old_stop, current_price):
    """Decide what (if anything) to change. `perspectives` is a list of (label, parsed output)."""
    rank = advice_rank(primary_advice)
    if rank is None:
        return Decision(reason="操作建议无法识别")
    if rank < ADVICE_RANKS["持有"]:
        return Decision(reason="主分析已在观望及以下")
    if not devil:
        return Decision(reason="复核未完成")
    verdict = str(devil.get("verdict") or "")
    if verdict == "uphold":
        return Decision(reason="反方维持原判", devil_verdict=verdict)
    corroboration = _corroboration(rank, perspectives, evidence)
    if not corroboration:
        return Decision(reason="缺少旁证", devil_verdict=verdict)
    if verdict in ("downgrade_to_watch", "downgrade_to_reduce"):
        asked = "反方主张降为观望" if verdict == "downgrade_to_watch" else "反方主张减仓，第一版按观望处理"
        return Decision(DOWNGRADE, asked, corroboration, verdict)
    if verdict == "tighten_stop":
        new_stop = devil.get("proposed_stop")
        if new_stop is None or old_stop is None or current_price is None or not old_stop < new_stop < current_price:
            return Decision(reason="止损价不合理", corroboration=corroboration, devil_verdict=verdict)
        return Decision(TIGHTEN_STOP, "反方主张收紧止损", corroboration, verdict, float(new_stop))
    return Decision(reason="反方结论无法识别", corroboration=corroboration, devil_verdict=verdict)


# ------------------------------------------------------------------ applying a decision
def _first_reason(devil):
    reasons = devil.get("reasons") or []
    return str(reasons[0]) if reasons else ""


def _top_issues(devil, limit=3):
    ordered = sorted(devil.get("issues") or [], key=lambda issue: SEVERITY_ORDER.get(issue.get("severity"), 1))
    return ordered[:limit]


def _add_limitation(dashboard, line):
    phase = _sub(dashboard, "phase_decision")
    items = phase.get("data_limitations")
    if not isinstance(items, list):
        items = []
    if line not in items:
        items.append(line)
    phase["data_limitations"] = items


def _downgrade(result, devil, decision):
    dashboard, changes = _dashboard(result), []
    original = _text(result, "operation_advice")
    reason = _first_reason(devil)
    result.operation_advice = WATCH
    changes.append("operation_advice")
    result.decision_type = "hold"
    changes.append("decision_type")
    if _text(result, "trend_prediction") in ("强烈看多", "看多"):
        result.trend_prediction = "震荡"
        changes.append("trend_prediction")
    score = getattr(result, "sentiment_score", None)
    if isinstance(score, (int, float)) and not isinstance(score, bool) and score > 60:
        result.sentiment_score = 60
        changes.append("sentiment_score")
    if _text(result, "confidence_level") == "高":
        result.confidence_level = "中"
        changes.append("confidence_level")
    core = _sub(dashboard, "core_conclusion")
    core["one_sentence"] = f"（复核降级，原建议：{original}）{_mapping(core).get('one_sentence') or '缺失'}"
    core["signal_type"] = WATCH_SIGNAL_TYPE
    position = _sub(core, "position_advice")
    position["no_position"] = f"空仓者建议：暂不介入。多智能体复核将原建议「{original}」降为观望，理由：{reason}"
    position["has_position"] = "持仓者建议：不加仓，持股观察；跌破止损位按原计划执行"
    changes.append("dashboard.core_conclusion")
    _sub(_sub(dashboard, "battle_plan"), "position_strategy")["suggested_position"] = "建议仓位：0成（复核降级）"
    changes.append("dashboard.battle_plan.position_strategy.suggested_position")
    issues = _top_issues(devil)
    if issues:
        warning = _text(result, "risk_warning").rstrip()
        block = "多智能体复核质疑：\n" + "\n".join(f"- {issue.get('problem') or ''}" for issue in issues)
        result.risk_warning = f"{warning}\n\n{block}" if warning else block
        changes.append("risk_warning")
    _add_limitation(dashboard, f"多智能体复核：{original}→观望。反方：{reason}；旁证：{decision.corroboration}")
    changes.append("dashboard.phase_decision.data_limitations")
    return changes


def _resolve_action(result, resolve_action_fields, report_type):
    """Upstream clears these after a guardrail rewrites the advice, then resolves them again."""
    result.action = None
    result.action_label = None
    fields = resolve_action_fields(result, report_type=report_type) or {}
    result.action = fields.get("action")
    result.action_label = fields.get("action_label")


def apply(decision, result, devil, *, resolve_action_fields, report_type):
    """Return (a deep copy of `result` with `decision` applied, the names of the fields that changed)."""
    new = copy.deepcopy(result)
    dashboard = _dashboard(new)
    if decision.action == DOWNGRADE:
        changes = _downgrade(new, devil, decision)
        _resolve_action(new, resolve_action_fields, report_type)
        changes.append("action")
    elif decision.action == TIGHTEN_STOP:
        old_stop, old_text = current_stop(dashboard)
        _sub(_sub(dashboard, "battle_plan"), "sniper_points")["stop_loss"] = (
            f"止损位：{decision.new_stop:.2f}元（多智能体复核收紧；原：{old_text}）")
        _add_limitation(dashboard, f"多智能体复核：止损由 {old_stop:.2f} 收紧至 {decision.new_stop:.2f}。"
                                   f"反方：{_first_reason(devil)}；旁证：{decision.corroboration}")
        changes = ["dashboard.battle_plan.sniper_points.stop_loss", "dashboard.phase_decision.data_limitations"]
    else:
        changes = []
    return new, changes
