"""The three review roles: their prompts, one model call each (the evidence gatherer may loop over tools),
and the parsing of what they return. Every upstream piece is injected through `deps`, so this module
never imports the project.

Statuses: ok, invalid (the reply cannot be used), truncated (cut off at the output cap before any text), timeout,
quota (the plan's 5-hour cap), error, skipped."""

import math
from dataclasses import dataclass, field
from typing import Any, Dict

from . import prompts

OK, INVALID, TRUNCATED, TIMEOUT, QUOTA, ERROR, SKIPPED = (
    "ok", "invalid", "truncated", "timeout", "quota", "error", "skipped")
# The output budget of one text call, thinking included. 8,192 was too little for the devil's advocate: in 4 of 5
# stocks of run 36 (2026-12-22) its reasoning used the whole budget and the reply came back without any text.
MAX_TOKENS = 16384
MAX_ITEMS = 8
EVIDENCE, DEVIL = "evidence", "devil"
PERSPECTIVES = (("perspective_value", prompts.PERSPECTIVE_LENSES[0]), ("perspective_event", prompts.PERSPECTIVE_LENSES[1]))
BEARINGS = ("supports", "contradicts", "neutral")
SIGNALS = ("strong_buy", "buy", "hold", "sell", "strong_sell")
VERDICTS = ("uphold", "downgrade_to_watch", "downgrade_to_reduce", "tighten_stop")
SEVERITIES = ("high", "medium", "low")
NO_EVIDENCE = "（取证员没有取到证据）"
NO_FINDING = "（没有发现问题）"


@dataclass
class RoleOutcome:
    """What one role produced: its status, what it cost, and its parsed output (`data`)."""

    name: str
    status: str
    calls: int = 0
    elapsed_s: float = 0.0
    tokens: int = 0
    data: Dict[str, Any] = field(default_factory=dict)
    raw_head: str = ""      # the first 500 characters of a reply that could not be used
    detail: str = ""        # why the role did not finish

    def as_dict(self):
        return {"status": self.status, "calls": self.calls, "elapsed_s": round(self.elapsed_s, 1),
                "tokens": self.tokens, "data": self.data, "detail": self.detail}


def skipped(name, reason):
    return RoleOutcome(name, SKIPPED, detail=reason)


def classify_error(text):
    """Map an error text to QUOTA, TIMEOUT or ERROR."""
    text = str(text or "")
    if "1308" in text:
        return QUOTA
    lowered = text.lower()
    if "timed out" in lowered or "timeout" in lowered:
        return TIMEOUT
    return ERROR


# ------------------------------------------------------------------ parsing
def _parse(deps, text):
    try:
        payload = deps["try_parse_json"](text)
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def _clean(value, limit):
    return str(value or "").strip()[:limit]


def _strings(value):
    out = []
    for item in value if isinstance(value, list) else []:
        text = _clean(item, 300)
        if text and text not in out:
            out.append(text)
        if len(out) >= MAX_ITEMS:
            break
    return out


def _number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _count(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def normalize_evidence(payload):
    """The evidence list and the data gaps; None when the payload is not an evidence report at all."""
    items = payload.get("evidence") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return None
    evidence = []
    for raw in items:
        raw = raw if isinstance(raw, dict) else {}
        fact, bearing = _clean(raw.get("fact"), 200), str(raw.get("bearing") or "").strip().lower()
        if not fact or bearing not in BEARINGS:
            continue
        evidence.append({"fact": fact, "source_tool": _clean(raw.get("source_tool"), 60), "bearing": bearing,
                         "note": _clean(raw.get("note"), 120)})
        if len(evidence) >= MAX_ITEMS:
            break
    return {"evidence": evidence, "data_gaps": _strings(payload.get("data_gaps"))}


def normalize_perspective(payload):
    """One perspective's opinion; None when the signal or the confidence is unusable."""
    if not isinstance(payload, dict):
        return None
    signal = str(payload.get("signal") or "").strip().lower()
    confidence = _number(payload.get("confidence"))
    if signal not in SIGNALS or confidence is None:
        return None
    return {"signal": signal, "confidence": round(min(confidence, 1.0), 3),
            "reasoning": _clean(payload.get("reasoning"), 300),
            "what_would_change_view": _clean(payload.get("what_would_change_view"), 200)}


def normalize_devil(payload):
    """The devil's verdict; None when the verdict is missing or unknown."""
    if not isinstance(payload, dict):
        return None
    verdict = str(payload.get("verdict") or "").strip().lower()
    if verdict not in VERDICTS:
        return None
    issues = []
    for raw in payload.get("issues") if isinstance(payload.get("issues"), list) else []:
        raw = raw if isinstance(raw, dict) else {}
        problem = _clean(raw.get("problem"), 300)
        if not problem:
            continue
        severity = str(raw.get("severity") or "").strip().lower()
        issues.append({"claim": _clean(raw.get("claim"), 200), "problem": problem,
                       "severity": severity if severity in SEVERITIES else "medium"})
        if len(issues) >= MAX_ITEMS:
            break
    stop = _number(payload.get("proposed_stop"))
    return {"issues": issues, "bear_case": _clean(payload.get("bear_case"), 600), "verdict": verdict,
            "proposed_stop": stop if stop is not None and stop > 0 else None,
            "reasons": _strings(payload.get("reasons"))}


# ------------------------------------------------------------------ the calls
def _messages(system, user):
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def _total_tokens(usage):
    try:
        return max(0, int((usage or {}).get("total_tokens") or 0))
    except (AttributeError, TypeError, ValueError):
        return 0


def _call_text(deps, name, system, user, timeout, clock):
    """One model call without tools. Returns (outcome so far, reply text); parsing is up to the caller."""
    started = clock()
    try:
        response = deps["adapter"].call_text(_messages(system, user), max_tokens=MAX_TOKENS, timeout=timeout)
    except Exception as exc:  # the transport raises on timeouts and hard failures
        return RoleOutcome(name, classify_error(exc), 1, clock() - started, detail=_clean(exc, 300)), ""
    elapsed = clock() - started
    tokens = _total_tokens(getattr(response, "usage", None))
    if getattr(response, "provider", "") == "error":
        detail = _clean(getattr(response, "content", None), 300)
        return RoleOutcome(name, classify_error(detail), 1, elapsed, tokens, detail=detail), ""
    text = getattr(response, "content", None)
    text = text if isinstance(text, str) else ""
    if not text.strip() and _cut_off(response):
        # Thinking counts towards the output budget: a reasoning model can spend all of it and never reach the text.
        return RoleOutcome(name, TRUNCATED, 1, elapsed, tokens, detail=(
            "输出在 {} token 的上限处被截断（finish_reason={}），没有正文".format(MAX_TOKENS, _cut_off(response)))), ""
    return RoleOutcome(name, OK, 1, elapsed, tokens, raw_head=text[:500]), text


def _cut_off(response):
    """The normalized stop reason when the reply ran into the output cap, else None."""
    reason = str(getattr(response, "finish_reason", None) or "").strip().lower()
    return reason if reason in ("length", "max_tokens") else None


def _finish(outcome, data, text, what):
    """Attach the parsed output, or turn the outcome into INVALID when there is none."""
    if outcome.status != OK:
        return outcome
    if data is None:
        outcome.status = INVALID
        outcome.detail = "没有返回正文" if not text.strip() else f"输出不是有效的{what}"
        outcome.raw_head = text[:500]
        return outcome
    outcome.data = data
    return outcome


def run_devil(deps, *, code, stock_name, conclusion, data, evidence, plan_check=(), timeout, clock):
    found = "\n".join(f"- [{item['bearing']}] {item['fact']}（来源：{item.get('source_tool') or '未知'}）"
                      for item in evidence) or NO_EVIDENCE
    checked = "\n".join(f"- {flag}" for flag in plan_check) or NO_FINDING
    user = prompts.DEVIL_USER.format(code=code, stock_name=stock_name or code, conclusion=conclusion,
                                     data=data, evidence=found, plan_check=checked)
    outcome, text = _call_text(deps, DEVIL, prompts.DEVIL_SYSTEM, user, timeout, clock)
    return _finish(outcome, normalize_devil(_parse(deps, text)), text, "复核结论")


def run_perspective(deps, name, lens, *, code, stock_name, material, timeout, clock):
    user = prompts.PERSPECTIVE_USER.format(lens=lens, code=code, stock_name=stock_name or code, material=material)
    outcome, text = _call_text(deps, name, prompts.perspective_system(lens), user, timeout, clock)
    return _finish(outcome, normalize_perspective(_parse(deps, text)), text, "视角意见")


def run_evidence(deps, *, code, stock_name, price, conclusion, inventory, steps, timeout, clock, market=None):
    started = clock()
    user = prompts.EVIDENCE_USER.format(code=code, stock_name=stock_name or code, price=price,
                                        conclusion=conclusion, inventory=inventory)
    try:
        result = deps["run_agent_loop"](messages=_messages(prompts.evidence_system(market), user),
                                        tool_registry=deps["evidence_registry"](market),
                                        llm_adapter=deps["adapter"], max_steps=steps,
                                        max_wall_clock_seconds=timeout,
                                        tool_call_timeout_seconds=deps["tool_timeout"], emit_stage_events=False)
    except Exception as exc:  # a cancelled stock, a broken registry, a transport that raised
        return RoleOutcome(EVIDENCE, classify_error(exc), 1, clock() - started, detail=_clean(exc, 300))
    elapsed, calls = clock() - started, _count(getattr(result, "total_steps", 0))
    tokens, text = _count(getattr(result, "total_tokens", 0)), str(getattr(result, "content", "") or "")
    if not getattr(result, "success", False):
        detail = _clean(getattr(result, "error", None), 300)
        return RoleOutcome(EVIDENCE, classify_error(detail), calls, elapsed, tokens, detail=detail)
    data = normalize_evidence(_parse(deps, text))
    if data is not None:
        data["tool_calls"] = len(getattr(result, "tool_calls_log", None) or [])
    outcome = RoleOutcome(EVIDENCE, OK, calls, elapsed, tokens, raw_head=text[:500])
    return _finish(outcome, data, text, "证据清单")
