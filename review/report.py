"""The companion report `reports/multi_agent_review_<date>.md`, rewritten after every stock."""

import os

MODE_LABELS = {"shadow": "影子（只记录意见，不改结论）", "enforce": "启用降级"}
SIGNAL_LABELS = {"strong_buy": "强烈看多", "buy": "看多", "hold": "中性", "sell": "看空", "strong_sell": "强烈看空"}
VERDICT_LABELS = {"uphold": "维持原判", "downgrade_to_watch": "降为观望", "downgrade_to_reduce": "降为减仓",
                  "tighten_stop": "收紧止损"}
BEARING_LABELS = {"supports": "支持", "contradicts": "反驳", "neutral": "无关"}
ROLE_LABELS = {"evidence": "取证员", "devil": "反方复核员", "perspective_value": "视角·估值与基本面",
               "perspective_event": "视角·事件与资金面"}
STATUS_LABELS = {"ok": "完成", "invalid": "输出无效", "truncated": "输出被截断", "timeout": "超时", "quota": "额度用完",
                 "error": "出错", "skipped": "未执行"}
ROLE_ORDER = ("evidence", "devil", "perspective_value", "perspective_event")
NOT_FINISHED = "复核未完成"


def outcome_label(decision, mode):
    action = decision.get("action")
    if action == "downgrade_to_watch":
        return "影子模式下会降级" if mode == "shadow" else "已降级"
    if action == "tighten_stop":
        return "影子模式下会收紧止损" if mode == "shadow" else "已收紧止损"
    if decision.get("reason") == NOT_FINISHED:
        return NOT_FINISHED
    return "未改（{}）".format(decision.get("reason", ""))


def _cell(value):
    return str("" if value is None else value).replace("|", "／").replace("\n", " ") or "—"


def _stock(record):
    return "{} ({})".format(record.get("name") or record.get("code"), record.get("code"))


def _role(record, name):
    return (record.get("roles") or {}).get(name) or {}


def _status(role):
    return STATUS_LABELS.get(role.get("status"), "未执行")


def _devil_label(record):
    role = _role(record, "devil")
    if role.get("status") != "ok":
        return _status(role)
    verdict = (role.get("data") or {}).get("verdict")
    return VERDICT_LABELS.get(verdict, verdict) or "—"


def _perspective_label(record, name):
    role = _role(record, name)
    data = role.get("data") or {}
    if role.get("status") != "ok":
        return _status(role)
    return "{}（{}）".format(SIGNAL_LABELS.get(data.get("signal"), data.get("signal")), data.get("confidence"))


def _role_row(name, role):
    data = role.get("data") or {}
    if name == "evidence":
        signal = "{} 条证据（工具调用 {} 次）".format(len(data.get("evidence") or []), data.get("tool_calls", 0))
    elif name == "devil":
        signal = VERDICT_LABELS.get(data.get("verdict"), "")
    else:
        signal = SIGNAL_LABELS.get(data.get("signal"), data.get("signal"))
    confidence = data.get("confidence", "—") if name.startswith("perspective") and data else "—"
    status = _status(role) + ("（{}）".format(role["detail"]) if role.get("detail") and role.get("status") != "ok" else "")
    return "| {} | {} | {} | {} | {} | {} | {} |".format(
        ROLE_LABELS[name], _cell(status), _cell(signal), confidence, role.get("elapsed_s", 0),
        role.get("calls", 0), role.get("tokens", 0))


def _stock_section(record):
    decision = record.get("decision") or {}
    lines = ["| 角色 | 状态 | 信号／结论 | 置信度 | 耗时（秒） | 调用 | token |", "|---|---|---|---|---|---|---|"]
    for name in ROLE_ORDER:
        role = _role(record, name)
        if role:
            lines.append(_role_row(name, role))
    evidence = _role(record, "evidence").get("data") or {}
    lines += ["", "**取证员的证据**"]
    lines += ["- [{}] {}（来源：{}）{}".format(
        BEARING_LABELS.get(item.get("bearing"), item.get("bearing")), item.get("fact"),
        item.get("source_tool") or "未知", "—{}".format(item["note"]) if item.get("note") else "")
        for item in evidence.get("evidence") or []] or ["- 没有取到证据"]
    if evidence.get("data_gaps"):
        lines += ["", "**数据缺口**：" + "；".join(evidence["data_gaps"])]
    check = record.get("plan_check") or {}
    if check.get("status") == "skipped":
        lines += ["", "**点位自检**：读不出点位，未检查"]
    elif check.get("flags"):
        lines += ["", "**点位自检**：发现 {} 处".format(len(check["flags"]))] + [f"- {flag}" for flag in check["flags"]]
    elif check:
        lines += ["", "**点位自检**：没有发现问题"]
    devil_role = _role(record, "devil")
    devil = devil_role.get("data") or {}
    lines += ["", "**反方的问题清单**"]
    if devil_role.get("status") == "skipped":
        lines.append("- 未运行（{}）".format(devil_role.get("detail") or ""))
    else:
        lines += ["- [{}] {} → {}".format(issue.get("severity"), issue.get("claim") or "（未引原话）", issue.get("problem"))
                  for issue in devil.get("issues") or []] or ["- 没有提出问题"]
    if devil.get("bear_case"):
        lines += ["", "**反面论证**：" + devil["bear_case"]]
    lines += ["", "**旁证**：" + (decision.get("corroboration") or "无"), ""]
    conclusion = outcome_label(decision, record.get("mode"))
    if decision.get("applied") and decision.get("changes"):
        conclusion += "；改动的字段：" + "、".join(decision["changes"])
    lines.append("**结论**：" + conclusion)
    for item in record.get("perspectives") or []:
        reasoning = str(item.get("reasoning") or "").strip().rstrip("。")   # the model usually ends it with one
        lines += ["", "**{}**：{}。什么会改变看法：{}".format(
            item.get("label"), reasoning, item.get("what_would_change_view"))]
    return lines


def render(date, records, config):
    """The whole report for the stocks reviewed so far."""
    lines = [
        "# 多智能体复核 · {}".format(date), "",
        "> 模式：{} · 视角 {} 个 · 取证最多 {} 步 · 每只股票预算 {} 秒".format(
            MODE_LABELS.get(config.mode, config.mode), config.perspectives, config.evidence_steps,
            config.budget_seconds),
        "", "## 汇总", "",
        "| 股票 | 主分析 | 反方结论 | 估值与基本面 | 事件与资金面 | 复核结果 |", "|---|---|---|---|---|---|",
    ]
    for record in records:
        lines.append("| {} | {} | {} | {} | {} | {} |".format(
            _stock(record), _cell((record.get("primary") or {}).get("advice")), _devil_label(record),
            _perspective_label(record, "perspective_value"), _perspective_label(record, "perspective_event"),
            outcome_label(record.get("decision") or {}, record.get("mode", config.mode))))
    for record in records:
        lines += ["", "## " + _stock(record), ""] + _stock_section(record)
    return "\n".join(lines) + "\n"


def write(path, text):
    """Write atomically: a half-written report never replaces a complete one."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)
