"""The REVIEW_* switches: read, validate, fall back to the defaults.

An unset or empty variable means "use the default" without complaint (GitHub renders an undefined
Variable as an empty string); a value that is present but not valid falls back too, and is reported."""

import os
import re
from dataclasses import dataclass
from typing import Mapping, Optional, Tuple

MODES = ("off", "shadow", "enforce")
HK_MODES = ("off", "log", "inject")   # the HK data step: not fetched / fetched and reported / also given to the models
_TICKER = re.compile(r"[A-Z.^_-]{1,12}")
TRUE, FALSE = ("true", "1", "yes", "on"), ("false", "0", "no", "off")


@dataclass(frozen=True)
class ReviewConfig:
    mode: str = "off"
    perspectives: int = 2          # perspective analysts to run, 0-2
    evidence_steps: int = 2        # max loop steps (= model calls) of the evidence gatherer; 0 disables it
    budget_seconds: int = 480      # time budget of the whole review layer, per stock
    devil_on_watch: bool = False   # False: no devil's advocate once the primary is already at watch or below
    backfill_history: bool = False # True: fetch long K-line history before the primary analysis runs
    hk_data: str = "off"           # one of HK_MODES
    dual_listings: Tuple[Tuple[str, str, Optional[int]], ...] = ()   # (HK code, US ticker, ADS ratio or None)
    hk_history: bool = True        # True: also ask for the history behind the HK data (extra requests, each on a budget)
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


def _opt_bool(raw, name, default, warnings):
    """A true/false variable, spelled in any of the usual ways."""
    text = "" if raw is None else str(raw).strip()
    if not text:
        return default
    if text.lower() in TRUE:
        return True
    if text.lower() in FALSE:
        return False
    warnings.append(f"invalid {name}={text!r}, using {default}")
    return default


def parse_dual_listings(raw, warnings):
    """`09626:BILI, 00700:TCEHY:100` as ((HK code, US ticker, ADS ratio or None), ...); entries that do not
    parse are skipped and reported. The ratio is only used when the quote carries none."""
    out = []
    for entry in str(raw or "").split(","):
        parts = [part.strip() for part in entry.strip().split(":")]
        ratio = parts[2] if len(parts) == 3 else None
        valid = (2 <= len(parts) <= 3 and parts[0].isdigit() and 0 < len(parts[0]) <= 5
                 and _TICKER.fullmatch(parts[1].upper()) and (ratio is None or (ratio.isdigit() and int(ratio) > 0)))
        if not valid:
            if entry.strip():
                warnings.append(f"invalid REVIEW_DUAL_LISTINGS entry {entry.strip()!r}, skipped")
            continue
        out.append((parts[0].zfill(5), parts[1].upper(), int(ratio) if ratio else None))
    return tuple(out)


def load_config(env: Mapping[str, str] = None) -> ReviewConfig:
    env = os.environ if env is None else env
    warnings = []
    mode = str(env.get("REVIEW_MODE") or "").strip().lower()
    if mode and mode not in MODES:
        warnings.append(f"invalid REVIEW_MODE={mode!r}, using off")
        mode = ""
    hk_raw = str(env.get("REVIEW_HK_DATA") or "").strip()
    hk_data = hk_raw.lower()
    if hk_data and hk_data not in HK_MODES:
        warnings.append(f"invalid REVIEW_HK_DATA={hk_raw!r}, using off")
        hk_data = ""
    dual_listings = parse_dual_listings(env.get("REVIEW_DUAL_LISTINGS"), warnings)
    return ReviewConfig(
        mode=mode or "off",
        perspectives=_bounded_int(env.get("REVIEW_PERSPECTIVES"), "REVIEW_PERSPECTIVES", 2, 0, 2, warnings),
        evidence_steps=_bounded_int(env.get("REVIEW_EVIDENCE_STEPS"), "REVIEW_EVIDENCE_STEPS", 2, 0, 2, warnings),
        budget_seconds=_bounded_int(env.get("REVIEW_BUDGET_SECONDS"), "REVIEW_BUDGET_SECONDS", 480, 60, 600, warnings),
        devil_on_watch=_opt_bool(env.get("REVIEW_DEVIL_ON_WATCH"), "REVIEW_DEVIL_ON_WATCH", False, warnings),
        backfill_history=_opt_bool(env.get("REVIEW_BACKFILL_HISTORY"), "REVIEW_BACKFILL_HISTORY", False, warnings),
        hk_data=hk_data or "off",
        dual_listings=dual_listings,
        hk_history=_opt_bool(env.get("REVIEW_HK_HISTORY"), "REVIEW_HK_HISTORY", True, warnings),
        warnings=tuple(warnings),
    )
