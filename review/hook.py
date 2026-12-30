"""Runtime hooks around the upstream pipeline.

Two wrap points, both resolved lazily so that this package imports without the project:
  * observe  GeminiAnalyzer.analyze               -> remember what the primary analysis was given; hand it the HK data
  * review   StockAnalysisPipeline.analyze_stock  -> fetch the HK data, then run the roles on what it returns

The one rule: whatever happens in here, analyze_stock keeps returning what it would have returned
without the review layer, at worst with an extra `multi_agent_review` entry in its dashboard."""

import contextvars
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from . import excerpts, hkdata, merge, report, roles
from .config import ReviewConfig

logger = logging.getLogger("review")

LOG = "[Review] "
MIN_ROLE_SECONDS = 45          # a role that cannot get at least this much time is not started
CALL_MARGIN_SECONDS = 5        # kept between a call's timeout and the deadline
ROLE_TIMEOUT_SECONDS = 300      # a devil's-advocate reply can be 16k tokens of reasoning; run 36: 8k took 96-134 s
STOCK_TIMEOUT_MARGIN_SECONDS = 60
TOOL_TIMEOUT_SECONDS = 20
EVIDENCE_TOOLS = ("get_daily_history", "get_capital_flow", "get_chip_distribution", "get_volume_analysis",
                  "get_sector_rankings", "get_market_indices", "get_stock_info")
CN_ONLY_TOOLS = ("get_capital_flow", "get_chip_distribution", "get_sector_rankings")   # upstream's tools cover A shares only
QUOTA_LOG = "quota exhausted, skipping review for remaining stocks"

now = time.monotonic            # replaced by tests
_observed = contextvars.ContextVar("review_observed", default=None)
_hk = contextvars.ContextVar("review_hk", default=None)   # this stock's HK data, set before the primary analysis runs
LAST_MISSING: List[str] = []
_installed: Dict[str, Any] = {}


@dataclass
class Upstream:
    pipeline: Any               # src.core.pipeline
    analyzer: Any               # src.analyzer
    runner: Any                 # src.agent.runner
    factory: Any                # src.agent.factory
    adapter_cls: Any            # src.agent.llm_adapter.LLMToolAdapter
    registry_cls: Any           # src.agent.tools.registry.ToolRegistry
    resolve_action_fields: Any  # src.services.decision_signal_extractor.resolve_decision_signal_action_fields


@dataclass
class ReviewState:
    config: ReviewConfig
    records: List[Dict[str, Any]] = field(default_factory=list)
    quota_exhausted: bool = False
    report_date: Optional[str] = None
    deps: Optional[Dict[str, Any]] = None
    deps_config: Any = None
    reports_dir: str = "reports"
    hk_cache: Any = None           # hkdata.HkCache once the first HK stock has been fetched


# ------------------------------------------------------------------ the self-check
def _require(missing, name, obj):
    if not callable(obj):
        missing.append(name)


def load_upstream():
    """Import and check the upstream pieces. None (and LAST_MISSING filled in) when any of them is missing."""
    try:
        import importlib
        pipeline = importlib.import_module("src.core.pipeline")
        analyzer = importlib.import_module("src.analyzer")
        runner = importlib.import_module("src.agent.runner")
        factory = importlib.import_module("src.agent.factory")
        adapter_mod = importlib.import_module("src.agent.llm_adapter")
        registry_mod = importlib.import_module("src.agent.tools.registry")
        extractor = importlib.import_module("src.services.decision_signal_extractor")
    except Exception as exc:
        LAST_MISSING[:] = ["import failed: {}".format(repr(exc))]
        return None
    up = Upstream(pipeline, analyzer, runner, factory,
                  getattr(adapter_mod, "LLMToolAdapter", None), getattr(registry_mod, "ToolRegistry", None),
                  getattr(extractor, "resolve_decision_signal_action_fields", None))
    missing: List[str] = []
    _require(missing, "StockAnalysisPipeline.analyze_stock",
             getattr(getattr(pipeline, "StockAnalysisPipeline", None), "analyze_stock", None))
    _require(missing, "GeminiAnalyzer.analyze", getattr(getattr(analyzer, "GeminiAnalyzer", None), "analyze", None))
    _require(missing, "run_agent_loop", getattr(runner, "run_agent_loop", None))
    _require(missing, "try_parse_json", getattr(runner, "try_parse_json", None))
    _require(missing, "get_tool_registry", getattr(factory, "get_tool_registry", None))
    _require(missing, "LLMToolAdapter.call_text", getattr(up.adapter_cls, "call_text", None))
    _require(missing, "LLMToolAdapter.call_with_tools", getattr(up.adapter_cls, "call_with_tools", None))
    _require(missing, "ToolRegistry", up.registry_cls)
    _require(missing, "resolve_decision_signal_action_fields", up.resolve_action_fields)
    LAST_MISSING[:] = missing
    return None if missing else up


# ------------------------------------------------------------------ the two wrap points
def _name_wrapper(wrapper, original):
    wrapper._review_wrapped = True
    wrapper.__name__ = getattr(original, "__name__", "wrapped")
    wrapper.__doc__ = getattr(original, "__doc__", None)
    wrapper.__wrapped__ = original
    return wrapper


def _observe(original, state):
    """Around GeminiAnalyzer.analyze: remember its arguments; in `inject` mode append the HK data to what the
    model is given. The roles later get it on a line of their own, so what is remembered here is the news as
    it was before the appending."""
    def wrapper(self, context, *args, **kwargs):
        news = kwargs.get("news_context", args[0] if args else None)
        hk = _hk.get()
        block = hk.text if hk is not None and state.config.hk_data == "inject" else ""
        if block:
            merged = f"{news}\n\n{block}" if news else block
            if args:
                args = (merged,) + args[1:]
            else:
                kwargs["news_context"] = merged
        _observed.set({"context": context, "news_context": news,
                       "pack_summary": kwargs.get("analysis_context_pack_summary"), "hk": hk})
        result = original(self, context, *args, **kwargs)
        if block and not news and getattr(result, "search_performed", None) is True:
            result.search_performed = False   # upstream sets it from bool(news_context); there was no news
        return result
    return _name_wrapper(wrapper, original)


def _review(original, up, state):
    """Around StockAnalysisPipeline.analyze_stock: run the review layer on what it returns."""
    def wrapper(self, code, report_type, *args, **kwargs):
        started = now()
        _observed.set(None)
        _hk.set(None)
        if state.config.backfill_history:
            logger.info("%s%s history backfill before the primary analysis", LOG, code)
            _ensure_history(self, code)
        hk = _hk_data(up, self, state, code)
        if hk is not None:
            _hk.set(hk)
        result = original(self, code, report_type, *args, **kwargs)
        try:
            return review_stock(up, self, state, code, report_type, result, started, hk=hk)
        except Exception:
            logger.exception("%s%s internal error; returning the primary result unchanged", LOG, code)
            return result
    return _name_wrapper(wrapper, original)


def install(config, upstream=None):
    """Wrap the two upstream methods. False, wrapping nothing, when the self-check fails."""
    uninstall()
    up = upstream if upstream is not None else load_upstream()
    if up is None:
        logger.error("%shook NOT installed: %s", LOG, "; ".join(LAST_MISSING))
        return False
    state = ReviewState(config)
    pipeline_cls, analyzer_cls = up.pipeline.StockAnalysisPipeline, up.analyzer.GeminiAnalyzer
    _installed.update(state=state, originals=(pipeline_cls, "analyze_stock", pipeline_cls.analyze_stock,
                                              analyzer_cls, "analyze", analyzer_cls.analyze))
    pipeline_cls.analyze_stock = _review(pipeline_cls.analyze_stock, up, state)
    analyzer_cls.analyze = _observe(analyzer_cls.analyze, state)
    logger.info("%shook installed (mode=%s perspectives=%d evidence_steps=%d budget=%ds devil_on_watch=%s "
                "backfill_history=%s hk_data=%s hk_history=%s)", LOG, config.mode, config.perspectives,
                config.evidence_steps, config.budget_seconds, str(config.devil_on_watch).lower(),
                str(config.backfill_history).lower(), config.hk_data, str(config.hk_history).lower())
    return True


def uninstall():
    """Put the original methods back (tests; a second install)."""
    originals = _installed.pop("originals", None)
    _installed.pop("state", None)
    if originals:
        owner, name, original, owner2, name2, original2 = originals
        setattr(owner, name, original)
        setattr(owner2, name2, original2)


def state():
    return _installed.get("state")


# ------------------------------------------------------------------ reviewing one stock
def _cancelled(up):
    check = getattr(up.pipeline, "_is_current_stock_cancelled", None)
    if not callable(check):
        return False
    try:
        return bool(check())
    except Exception:
        return False


def _per_stock_timeout(pipeline):
    try:
        return max(0, int(getattr(getattr(pipeline, "config", None), "per_stock_timeout_seconds", 0) or 0))
    except (TypeError, ValueError):
        return 0


def _market(up, code):
    """The stock's market by the project's own rule; None when that rule is not where we expect it."""
    normalize, resolve = (getattr(up.pipeline, "normalize_stock_code", None),
                          getattr(up.pipeline, "get_market_for_stock", None))
    if not callable(normalize) or not callable(resolve):
        return None
    try:
        return resolve(normalize(code))
    except Exception:
        return None


def _deps(up, pipeline, state):
    """The roles' dependencies, built once per pipeline configuration."""
    config = getattr(pipeline, "config", None)
    if state.deps is None or state.deps_config is not config:
        adapter = up.adapter_cls(config)
        full = up.factory.get_tool_registry(config)

        def evidence_registry(market=None, full=full):
            """The gatherer's tools: the whitelist, without the A-share-only ones for any other market."""
            filtered = up.registry_cls(category_timeout_map=full.category_timeout_map)
            for name in EVIDENCE_TOOLS:
                tool = full.get(name)
                if tool is not None and not (market not in (None, "cn") and name in CN_ONLY_TOOLS):
                    filtered.register(tool)
            return filtered

        state.deps = {"adapter": adapter, "run_agent_loop": up.runner.run_agent_loop,
                      "try_parse_json": up.runner.try_parse_json, "evidence_registry": evidence_registry,
                      "tool_timeout": TOOL_TIMEOUT_SECONDS}
        state.deps_config = config
    return state.deps


def _hk_data(up, pipeline, state, code):
    """This stock's HK data, or None when there is nothing to do: the switch is off, the stock is not a HK
    stock, or the layer failed (which is logged and costs the stock nothing else)."""
    config = state.config
    if config.hk_data == "off" or _market(up, code) != "hk":
        return None
    try:
        if state.hk_cache is None:
            state.hk_cache = hkdata.HkCache()
        hk = hkdata.collect(code, config, state.hk_cache, clock=now)   # the clock the budgets are kept on
    except Exception:
        logger.exception("%s%s hk data failed; the analysis continues without it", LOG, code)
        return None
    if not hk.sections:
        return None
    slots = []
    for name in hkdata.ORDER:
        section = hk.sections.get(name)
        if section:
            parts = ["{:.1f}s".format(section["elapsed_s"])] if section["status"] not in ("not_configured", "no_time") else []
            parts.append(section.get("note") or "")   # what the extra requests came to: 历史9期, 日K15日
            slots.append("{}={}{}".format(name, section["status"], "({})".format(",".join(part for part in parts if part))
                                          if any(parts) else ""))
    logger.info("%s%s hk_data mode=%s %s flags=%d elapsed=%.1fs", LOG, code, hk.mode, " ".join(slots),
                len(hk.flags), hk.elapsed_s)
    return hk


def _ensure_history(pipeline, code):
    ensure = getattr(pipeline, "_ensure_agent_history", None)  # what the agent path does before its tools run
    if not callable(ensure):
        return
    try:
        ensure(code)
    except Exception as exc:
        logger.warning("%s%s history prefetch failed: %s", LOG, code, exc)


def _run(state, code, deadline, name, role):
    """Start one role if the budget allows; log what it produced."""
    remaining = deadline - now()
    if state.quota_exhausted:
        outcome = roles.skipped(name, "额度已用完")
    elif remaining < MIN_ROLE_SECONDS:
        outcome = roles.skipped(name, "剩余时间不足（{:.0f} 秒）".format(remaining))
    else:
        outcome = role(min(ROLE_TIMEOUT_SECONDS, remaining - CALL_MARGIN_SECONDS))
        if outcome.status == roles.QUOTA and not state.quota_exhausted:
            state.quota_exhausted = True
            logger.error("%s%s", LOG, QUOTA_LOG)
        if outcome.status == roles.INVALID and outcome.raw_head:
            logger.info("%s%s role=%s raw reply head: %s", LOG, code, name, outcome.raw_head)
    _log_outcome(code, name, outcome)
    return outcome


def _log_outcome(code, name, outcome):
    """The one line per role: its status, what it cost, and why it did not finish."""
    logger.info("%s%s role=%s status=%s calls=%d elapsed=%ds tokens=%d%s", LOG, code, name, outcome.status,
                outcome.calls, int(outcome.elapsed_s), outcome.tokens,
                " | {}".format(outcome.detail) if outcome.detail and outcome.status != roles.OK else "")


def _slot(outcome):
    """How one role shows in the per-stock line: its call count, or why it did not run."""
    if outcome is None:
        return "off"
    return str(outcome.calls) if outcome.status == roles.OK else outcome.status


def _write_report(state):
    try:
        if state.report_date is None:
            state.report_date = time.strftime("%Y%m%d")  # the same clock the main report's name uses
        report.write(os.path.join(state.reports_dir, "multi_agent_review_{}.md".format(state.report_date)),
                     report.render(state.report_date, state.records, state.config))
    except Exception:
        logger.exception("%sfailed to write the companion report (the reviewed result is kept)", LOG)


def _primary(result):
    """What the primary analysis concluded, as the record shows it."""
    return {"advice": str(getattr(result, "operation_advice", "") or ""),
            "trend": str(getattr(result, "trend_prediction", "") or ""),
            "score": getattr(result, "sentiment_score", None),
            "confidence": str(getattr(result, "confidence_level", "") or "")}


def review_stock(up, pipeline, state, code, report_type, result, started, hk=None):
    """Run the roles on one stock's final result. Always returns a result; never raises."""
    if result is None or not getattr(result, "success", False) or state.quota_exhausted or _cancelled(up):
        return result
    config, review_started = state.config, now()
    hk_block = hk.text if hk is not None and config.hk_data == "inject" else ""   # what the roles may see
    # The devil's advocate and the event perspective read it against the clock: they get the flags first, so
    # that a cut at the limit never drops them.
    role_block = hkdata.for_roles(hk) if hk_block else ""
    deadline = review_started + config.budget_seconds
    per_stock = _per_stock_timeout(pipeline)
    if per_stock:
        deadline = min(deadline, started + per_stock - STOCK_TIMEOUT_MARGIN_SECONDS)
    deps = _deps(up, pipeline, state)
    note = _observed.get() or {}
    context, news = note.get("context"), note.get("news_context")
    stock_name = str(getattr(result, "name", "") or "")
    price = getattr(result, "current_price", None)
    price = "未知" if price is None else str(price)
    conclusion = excerpts.conclusion_excerpt(result)
    primary = _primary(result)
    plan_check = merge.check_plan(result)
    # Nothing the devil says can change a primary that is already at watch or below: merge.evaluate returns
    # before it reads the verdict. By default that call is not made.
    rank = merge.advice_rank(primary["advice"])
    skip_devil = not config.devil_on_watch and rank is not None and rank < merge.ADVICE_RANKS["持有"]

    outcomes: Dict[str, roles.RoleOutcome] = {}
    evidence_items: List[Dict[str, Any]] = []
    if config.evidence_steps > 0:
        _ensure_history(pipeline, code)
        outcome = _run(state, code, deadline, roles.EVIDENCE, lambda timeout: roles.run_evidence(
            deps, code=code, stock_name=stock_name, price=price, conclusion=conclusion,
            inventory=excerpts.known_data_inventory(context, news, hk_data=bool(hk_block), hk_block=hk_block), steps=config.evidence_steps,
            timeout=timeout, clock=now, market=_market(up, code)))
        outcomes[roles.EVIDENCE] = outcome
        if outcome.status == roles.OK:
            evidence_items = outcome.data["evidence"]
    if skip_devil:
        devil = outcomes[roles.DEVIL] = roles.skipped(roles.DEVIL, "主分析已在观望及以下")
        _log_outcome(code, roles.DEVIL, devil)
    else:
        devil = outcomes[roles.DEVIL] = _run(state, code, deadline, roles.DEVIL, lambda timeout: roles.run_devil(
            deps, code=code, stock_name=stock_name, conclusion=conclusion,
            data=excerpts.data_excerpt(context, news, note.get("pack_summary"), role_block), evidence=evidence_items,
            plan_check=plan_check["flags"], timeout=timeout, clock=now))
    perspectives: List[Tuple[str, Dict[str, Any]]] = []
    for index, (name, lens) in enumerate(roles.PERSPECTIVES[:config.perspectives]):
        material = (excerpts.value_excerpt(context) if index == 0
                    else excerpts.event_excerpt(context, news, evidence_items, role_block))
        outcome = _run(state, code, deadline, name, lambda timeout, name=name, lens=lens, material=material:
                       roles.run_perspective(deps, name, lens, code=code, stock_name=stock_name, material=material,
                                             timeout=timeout, clock=now))
        outcomes[name] = outcome
        if outcome.status == roles.OK:
            perspectives.append((lens, outcome.data))

    decision = merge.evaluate(
        primary["advice"], devil.data if devil.status == roles.OK else None, perspectives, evidence_items,
        old_stop=merge.current_stop(getattr(result, "dashboard", None))[0],
        current_price=getattr(result, "current_price", None))
    applied, changes = False, []
    if decision.action != merge.NONE and config.mode == "enforce":
        result, changes = merge.apply(decision, result, devil.data,
                                      resolve_action_fields=up.resolve_action_fields,
                                      report_type=str(getattr(report_type, "value", report_type)))
        applied = True
    record = {
        "schema_version": 1, "mode": config.mode, "code": code, "name": stock_name, "primary": primary,
        "plan_check": plan_check,
        "hk_data": hk.as_dict() if hk is not None else None,
        "roles": {name: outcome.as_dict() for name, outcome in outcomes.items()},
        "perspectives": [dict(label=label, **data) for label, data in perspectives],
        "decision": {"action": decision.action, "reason": decision.reason, "corroboration": decision.corroboration,
                     "devil_verdict": decision.devil_verdict, "would_apply": decision.action != merge.NONE,
                     "applied": applied, "changes": changes},
        "elapsed_s": int(now() - review_started),
    }
    dashboard = getattr(result, "dashboard", None)
    if not isinstance(dashboard, dict):
        dashboard = {}
        setattr(result, "dashboard", dashboard)
    dashboard["multi_agent_review"] = record
    state.records.append(record)
    _write_report(state)
    logger.info("%s%s mode=%s primary=%s evidence=%s devil=%s perspectives=%d/%d verdict=%s applied=%s elapsed=%ds",
                LOG, code, config.mode, primary["advice"], _slot(outcomes.get(roles.EVIDENCE)), _slot(devil),
                len(perspectives), config.perspectives,
                devil.data.get("verdict", "none") if devil.status == roles.OK else "none",
                "yes" if applied else "no", record["elapsed_s"])
    return result
