#!/usr/bin/env python3
"""Load the INTEL_BUNDLE secret into the project's intelligence pool. Runs inside GitHub Actions right
before `python main.py`. Nothing here may ever fail the analysis: every problem is logged, then exit 0.

This file is pushed to the fork on its own, so it must stay self-contained (standard library only)."""
import base64
import gzip
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 1
SOURCE_TYPE = "dsa_intel"
DEFAULT_MAX_AGE_HOURS = 24.0


def utc_now() -> datetime:
    """Naive UTC, the convention the project stores its timestamps in."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def unpack(text: str) -> dict:
    return json.loads(gzip.decompress(base64.b64decode(text)).decode("utf-8"))


def to_row(item: dict, now: datetime) -> dict:
    """One intelligence_items row. The key names follow IntelligenceService._entry_to_item_fields."""
    return {
        "source_id": None,
        "source_name": item["source"],
        "source_type": SOURCE_TYPE,
        "title": item["title"],
        "summary": item.get("summary", ""),
        "url": item["url"],
        "source": item["source"],
        "published_at": datetime.fromisoformat(item["published_at"]),
        "fetched_at": now,
        "scope_type": item["scope_type"],
        "scope_value": item.get("scope_value") or "",   # the repository fills in its null-scope marker
        "market": item["market"],
        "raw_payload": json.dumps({"category": item.get("category"), "mode": item.get("mode")}, ensure_ascii=False),
    }


def default_repo():
    """The project's repository. Its code only exists inside Actions, so it is imported lazily."""
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    from src.repositories.intelligence_repo import IntelligenceRepository

    return IntelligenceRepository()


def main(env=None, repo_factory=None, out=print) -> int:
    env = os.environ if env is None else env
    raw = (env.get("INTEL_BUNDLE") or "").strip()
    if not raw:
        out("[Intel] no bundle, skipped")
        return 0
    try:
        bundle = unpack(raw)
        if bundle.get("schema_version") != SCHEMA_VERSION:
            raise ValueError(f"unsupported schema_version {bundle.get('schema_version')!r}")
        collected_at = datetime.fromisoformat(bundle["collected_at"])
        age_hours = (utc_now() - collected_at).total_seconds() / 3600
        max_age = float(env.get("INTEL_MAX_AGE_HOURS") or DEFAULT_MAX_AGE_HOURS)
        if age_hours > max_age:
            out(f"[Intel] bundle stale (age={age_hours:.1f}h), skipped")
            return 0
        rows = [to_row(item, utc_now()) for item in bundle["items"]]
        written = (repo_factory or default_repo)().upsert_items(rows)
        out(f"[Intel] bundle collected_at={bundle['collected_at']} age={age_hours:.1f}h "
            f"items={len(rows)} written={written}")
    except Exception as exc:   # never fail the analysis because of the news
        out(f"[Intel] ingest failed, analysis continues ({type(exc).__name__}: {str(exc)[:160]})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
