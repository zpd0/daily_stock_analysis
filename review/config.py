"""The REVIEW_* switches: read, validate, fall back to the defaults.

An unset or empty variable means "use the default" without complaint (GitHub renders an undefined
Variable as an empty string); a value that is present but not valid falls back too, and is reported."""

import os
from dataclasses import dataclass
from typing import Mapping, Tuple

MODES = ("off", "shadow", "enforce")


@dataclass(frozen=True)
class ReviewConfig:
    mode: str = "off"
    perspectives: int = 2          # perspective analysts to run, 0-2
    evidence_steps: int = 2        # max loop steps (= model calls) of the evidence gatherer; 0 disables it
    budget_seconds: int = 480      # time budget of the whole review layer, per stock
    warnings: Tuple[str, ...] = ()


def _bounded_int(raw, name, default, low, high, warnings):
    text = "" if raw is None else str(raw).strip()
    if not text:
        return default
    try:
        value = int(text)
    except ValueError:
        value = None
    if value is None or not low <= value <= high:
        warnings.append(f"invalid {name}={text!r}, using {default}")
        return default
    return value


def load_config(env: Mapping[str, str] = None) -> ReviewConfig:
    env = os.environ if env is None else env
    warnings = []
    mode = str(env.get("REVIEW_MODE") or "").strip().lower()
    if mode and mode not in MODES:
        warnings.append(f"invalid REVIEW_MODE={mode!r}, using off")
        mode = ""
    return ReviewConfig(
        mode=mode or "off",
        perspectives=_bounded_int(env.get("REVIEW_PERSPECTIVES"), "REVIEW_PERSPECTIVES", 2, 0, 2, warnings),
        evidence_steps=_bounded_int(env.get("REVIEW_EVIDENCE_STEPS"), "REVIEW_EVIDENCE_STEPS", 2, 0, 2, warnings),
        budget_seconds=_bounded_int(env.get("REVIEW_BUDGET_SECONDS"), "REVIEW_BUDGET_SECONDS", 480, 60, 600, warnings),
        warnings=tuple(warnings),
    )
