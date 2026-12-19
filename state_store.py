"""Persistent 36-hour state management and 75/25 Kyiv/Ukraine quota scheduler for Київ.PLAN."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

KYIV_TZ = ZoneInfo("Europe/Kyiv")
STATE_SCHEMA_VERSION = 1
RETENTION_HOURS = 36
SEEN_RETENTION_HOURS = 72
DIGEST_RETENTION_DAYS = 7

# 75% Київ (55% @KyivCityOfficial + 20% @suspilnenews digests)
# 25% Україна (15% sud.ua + 10% epravda.com.ua)
RUBRIC_CONFIG: dict[str, dict[str, Any]] = {
    "kyiv_utility": {
        "region": "kyiv",
        "source": "KyivCityOfficial",
        "label": "Київ • Місто",
        "target_share": 0.55,
    },
    "kyiv_digest": {
        "region": "kyiv",
        "source": "suspilnenews",
        "label": "Київ • Дайджест",
        "target_share": 0.20,
    },
    "ua_laws": {
        "region": "ukraine",
        "source": "sud.ua",
        "label": "Україна • Закони і гроші",
        "target_share": 0.15,
    },
    "ua_business": {
        "region": "ukraine",
        "source": "epravda.com.ua",
        "label": "Україна • ФОП і бізнес",
        "target_share": 0.10,
    },
}

REGION_TARGET_SHARES: dict[str, float] = {
    "kyiv": 0.75,
    "ukraine": 0.25,
}

# Digest windows in Europe/Kyiv time (inclusive start, exclusive end)
DIGEST_WINDOWS: dict[str, tuple[tuple[int, int], tuple[int, int]]] = {
    "morning_0655": ((6, 45), (7, 35)),
    "evening_2100": ((20, 50), (21, 45)),
}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def to_iso_utc(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso_utc(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        cleaned = value.strip()
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def default_state() -> dict[str, Any]:
    return {
        "schema_version": STATE_SCHEMA_VERSION,
        "last_post_at": None,
        "last_alert_at": None,
        "consecutive_pillow_fallbacks": 0,
        "seen_urls": {},
        "published_36h": [],
        "digests_sent": {},
        "quota_stats": {
            "window_hours": RETENTION_HOURS,
            "total_36h": 0,
            "by_region": {"kyiv": 0, "ukraine": 0},
            "by_rubric": {k: 0 for k in RUBRIC_CONFIG},
            "kyiv_share": 0.0,
            "ukraine_share": 0.0,
        },
    }


@dataclass(frozen=True)
class ScheduleDecision:
    should_run: bool
    mode: str  # "digest" | "regular" | "skip"
    digest_slot: str | None = None
    reason: str = ""


class StateCorruptionError(RuntimeError):
    """Raised when data/state.json exists but cannot be parsed as valid JSON."""


class StateStore:
    def __init__(self, path: str | Path = "data/state.json") -> None:
        self.path = Path(path)
        self.state: dict[str, Any] = default_state()

    def load(self, now: datetime | None = None) -> dict[str, Any]:
        if not self.path.exists():
            self.state = default_state()
            self.recompute_quota_stats()
            return self.state

        raw = self.path.read_text(encoding="utf-8").strip()
        if not raw:
            self.state = default_state()
            self.recompute_quota_stats()
            return self.state

        try:
            loaded = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise StateCorruptionError(f"Invalid JSON in {self.path}: {exc}") from exc

        if not isinstance(loaded, dict):
            raise StateCorruptionError(f"Expected JSON object in {self.path}")

        merged = default_state()
        merged.update(loaded)
        if not isinstance(merged.get("seen_urls"), dict):
            merged["seen_urls"] = {}
        if not isinstance(merged.get("published_36h"), list):
            merged["published_36h"] = []
        if not isinstance(merged.get("digests_sent"), dict):
            merged["digests_sent"] = {}

        self.state = merged
        self.prune(now=now)
        return self.state

    def prune(self, now: datetime | None = None) -> None:
        now_utc = now.astimezone(timezone.utc) if now else utc_now()
        pub_cutoff = now_utc - timedelta(hours=RETENTION_HOURS)
        seen_cutoff = now_utc - timedelta(hours=SEEN_RETENTION_HOURS)
        digest_cutoff = (now_utc.astimezone(KYIV_TZ) - timedelta(days=DIGEST_RETENTION_DAYS)).date()

        # 1. Prune published_36h strictly to 36 hours
        fresh_published: list[dict[str, Any]] = []
        for entry in self.state.get("published_36h", []):
            if not isinstance(entry, dict):
                continue
            ts = parse_iso_utc(entry.get("published_at"))
            if ts is not None and ts >= pub_cutoff:
                fresh_published.append(entry)
        fresh_published.sort(key=lambda item: item.get("published_at", ""))
        self.state["published_36h"] = fresh_published

        # 2. Prune seen_urls older than SEEN_RETENTION_HOURS
        fresh_seen: dict[str, str] = {}
        for key, ts_str in self.state.get("seen_urls", {}).items():
            ts = parse_iso_utc(ts_str)
            if ts is not None and ts >= seen_cutoff:
                fresh_seen[str(key)] = to_iso_utc(ts)
        self.state["seen_urls"] = dict(sorted(fresh_seen.items()))

        # 3. Prune digests_sent older than 7 days
        fresh_digests: dict[str, dict[str, bool]] = {}
        for date_str, slots in self.state.get("digests_sent", {}).items():
            try:
                day = datetime.strptime(date_str, "%Y-%m-%d").date()
            except ValueError:
                continue
            if day >= digest_cutoff and isinstance(slots, dict):
                fresh_digests[date_str] = {
                    "morning_0655": bool(slots.get("morning_0655", slots.get("morning_0815", False))),
                    "evening_2100": bool(slots.get("evening_2100", False)),
                }
        self.state["digests_sent"] = dict(sorted(fresh_digests.items()))

        self.recompute_quota_stats()

    def recompute_quota_stats(self) -> dict[str, Any]:
        by_region = {"kyiv": 0, "ukraine": 0}
        by_rubric = {k: 0 for k in RUBRIC_CONFIG}
        published = self.state.get("published_36h", [])

        for item in published:
            rubric = item.get("rubric")
            if rubric in by_rubric:
                by_rubric[rubric] += 1
            region = item.get("region") or RUBRIC_CONFIG.get(rubric, {}).get("region")
            if region in by_region:
                by_region[region] += 1

        total = len(published)
        stats = {
            "window_hours": RETENTION_HOURS,
            "total_36h": total,
            "by_region": by_region,
            "by_rubric": by_rubric,
            "kyiv_share": round(by_region["kyiv"] / total, 4) if total else 0.0,
            "ukraine_share": round(by_region["ukraine"] / total, 4) if total else 0.0,
        }
        self.state["quota_stats"] = stats
        return stats

    def save(self, now: datetime | None = None) -> None:
        self.prune(now=now)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.state, ensure_ascii=False, indent=2, sort_keys=True) + "\n"

        fd, tmp_name = tempfile.mkstemp(
            prefix=".state_",
            suffix=".tmp",
            dir=str(self.path.parent),
            text=True,
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(payload)
            os.replace(tmp_name, self.path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    def is_seen(self, *keys: str | None) -> bool:
        seen = self.state.get("seen_urls", {})
        return any(k and k in seen for k in keys)

    def mark_seen(self, *keys: str | None, now: datetime | None = None) -> None:
        ts = to_iso_utc(now or utc_now())
        seen = self.state.setdefault("seen_urls", {})
        for key in keys:
            if key:
                seen[key] = ts

    def record_publication(
        self,
        *,
        item_id: str,
        source: str,
        rubric: str,
        url: str,
        title: str,
        summary: str,
        telegram_message_id: int | None,
        photo_source: str,
        digest_slot: str | None = None,
        now: datetime | None = None,
    ) -> None:
        now_utc = now.astimezone(timezone.utc) if now else utc_now()
        ts_str = to_iso_utc(now_utc)
        region = RUBRIC_CONFIG.get(rubric, {}).get("region", "kyiv")

        self.state.setdefault("published_36h", []).append(
            {
                "id": item_id,
                "source": source,
                "rubric": rubric,
                "region": region,
                "url": url,
                "title": title,
                "summary": summary,
                "published_at": ts_str,
                "telegram_message_id": telegram_message_id,
                "photo_source": photo_source,
            }
        )
        self.state["last_post_at"] = ts_str
        if digest_slot:
            # Never store a channel root URL (e.g. https://t.me/suspilnenews) in seen_urls
            self.mark_seen(item_id, now=now_utc)
        else:
            self.mark_seen(url, item_id, now=now_utc)

        if digest_slot:
            kyiv_day = now_utc.astimezone(KYIV_TZ).strftime("%Y-%m-%d")
            day_slots = self.state.setdefault("digests_sent", {}).setdefault(
                kyiv_day, {"morning_0655": False, "evening_2100": False}
            )
            day_slots[digest_slot] = True

        if photo_source == "pillow_fallback":
            self.state["consecutive_pillow_fallbacks"] = (
                int(self.state.get("consecutive_pillow_fallbacks", 0)) + 1
            )
        else:
            self.state["consecutive_pillow_fallbacks"] = 0

        self.recompute_quota_stats()

    def get_published_context_for_llm(self) -> list[dict[str, str]]:
        """Compact 36h memory payload for DeepSeek deduplication."""
        return [
            {
                "id": str(item.get("id", "")),
                "rubric": str(item.get("rubric", "")),
                "title": str(item.get("title", "")),
                "summary": str(item.get("summary", "")),
                "published_at": str(item.get("published_at", "")),
            }
            for item in self.state.get("published_36h", [])
        ]

    def count_posts_today_kyiv(self, now: datetime | None = None) -> int:
        now_kyiv = (now.astimezone(timezone.utc) if now else utc_now()).astimezone(KYIV_TZ)
        today_str = now_kyiv.strftime("%Y-%m-%d")
        count = 0
        for item in self.state.get("published_36h", []):
            ts = parse_iso_utc(item.get("published_at"))
            if ts and ts.astimezone(KYIV_TZ).strftime("%Y-%m-%d") == today_str:
                count += 1
        return count

    def active_digest_slot(self, now: datetime | None = None) -> str | None:
        now_kyiv = (now.astimezone(timezone.utc) if now else utc_now()).astimezone(KYIV_TZ)
        today_str = now_kyiv.strftime("%Y-%m-%d")
        sent_today = self.state.get("digests_sent", {}).get(today_str, {})
        current_hm = (now_kyiv.hour, now_kyiv.minute)

        for slot, (start_hm, end_hm) in DIGEST_WINDOWS.items():
            if start_hm <= current_hm < end_hm and not sent_today.get(slot, False):
                return slot
        return None

    def is_quiet_hours(
        self,
        now: datetime | None = None,
        quiet_start_hour: int = 23,
        quiet_end_hour: int = 7,
        quiet_end_minute: int = 0,
    ) -> bool:
        now_kyiv = (now.astimezone(timezone.utc) if now else utc_now()).astimezone(KYIV_TZ)
        hm = (now_kyiv.hour, now_kyiv.minute)
        start = (quiet_start_hour, 0)
        end = (quiet_end_hour, quiet_end_minute)
        if start > end:
            return hm >= start or hm < end
        return start <= hm < end

    def evaluate_schedule(
        self,
        *,
        now: datetime | None = None,
        mode: str = "auto",
        force: bool = False,
        min_interval_minutes: int = 25,
        max_posts_per_day: int = 22,
        quiet_start_hour: int = 23,
        quiet_end_hour: int = 7,
        quiet_end_minute: int = 0,
    ) -> ScheduleDecision:
        now_utc = now.astimezone(timezone.utc) if now else utc_now()

        if mode == "digest":
            slot = self.active_digest_slot(now_utc) or (
                "morning_0655" if now_utc.astimezone(KYIV_TZ).hour < 15 else "evening_2100"
            )
            return ScheduleDecision(True, "digest", digest_slot=slot, reason="Explicit digest mode")

        if mode == "auto":
            slot = self.active_digest_slot(now_utc)
            if slot:
                return ScheduleDecision(
                    True, "digest", digest_slot=slot, reason=f"Scheduled digest window ({slot})"
                )

        if force:
            return ScheduleDecision(True, "regular", reason="Forced regular run")

        if self.is_quiet_hours(now_utc, quiet_start_hour, quiet_end_hour, quiet_end_minute):
            return ScheduleDecision(False, "skip", reason="Quiet hours in Europe/Kyiv")

        posts_today = self.count_posts_today_kyiv(now_utc)
        if posts_today >= max_posts_per_day:
            return ScheduleDecision(
                False,
                "skip",
                reason=f"Daily cap reached ({posts_today}/{max_posts_per_day})",
            )

        last_post = parse_iso_utc(self.state.get("last_post_at"))
        if last_post is not None:
            elapsed_min = (now_utc - last_post).total_seconds() / 60.0
            if elapsed_min < min_interval_minutes:
                return ScheduleDecision(
                    False,
                    "skip",
                    reason=(
                        f"Cooldown active ({elapsed_min:.1f}m < {min_interval_minutes}m since last post)"
                    ),
                )

        return ScheduleDecision(True, "regular", reason="Ready for regular post")

    def rubric_priority_score(self, rubric: str) -> float:
        """
        Compute priority score favoring the 75% Kyiv / 25% Ukraine split
        and exact rubric quotas (55% kyiv_utility, 20% kyiv_digest, 15% ua_laws, 10% ua_business).
        Higher score = higher priority.
        """
        stats = self.recompute_quota_stats()
        total = stats["total_36h"]
        cfg = RUBRIC_CONFIG[rubric]
        region = cfg["region"]

        actual_region_share = stats["by_region"][region] / total if total > 0 else 0.0
        actual_rubric_share = stats["by_rubric"][rubric] / total if total > 0 else 0.0

        region_deficit = REGION_TARGET_SHARES[region] - actual_region_share
        rubric_deficit = cfg["target_share"] - actual_rubric_share

        # Anti-streak penalty if the exact same rubric was posted twice in a row
        published = self.state.get("published_36h", [])
        streak_penalty = 0.0
        if len(published) >= 2 and all(p.get("rubric") == rubric for p in published[-2:]):
            streak_penalty = -0.35
        elif len(published) >= 1 and published[-1].get("rubric") == rubric and region == "ukraine":
            streak_penalty = -0.20

        # Region balance (75/25) weighs heavily so Kyiv stays dominant
        return round(2.0 * region_deficit + 1.5 * rubric_deficit + streak_penalty, 4)

    def prioritize_candidates(self, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """
        Prioritize rubrics by 75/25 quota deficit + anti-streak, then interleave candidates
        round-robin across rubrics (freshest first within each rubric) to prevent starvation.
        """
        buckets: dict[str, list[dict[str, Any]]] = {}
        for item in candidates:
            rubric = str(item.get("rubric", "kyiv_utility"))
            buckets.setdefault(rubric, []).append(item)

        def _recency(it: dict[str, Any]) -> float:
            ts = parse_iso_utc(it.get("published_at"))
            return ts.timestamp() if ts else 0.0

        for rubric_items in buckets.values():
            rubric_items.sort(key=_recency, reverse=True)

        ordered_rubrics = sorted(
            buckets.keys(),
            key=lambda r: (self.rubric_priority_score(r), _recency(buckets[r][0])),
            reverse=True,
        )

        interleaved: list[dict[str, Any]] = []
        max_len = max((len(v) for v in buckets.values()), default=0)
        for idx in range(max_len):
            for rubric in ordered_rubrics:
                if idx < len(buckets[rubric]):
                    interleaved.append(buckets[rubric][idx])
        return interleaved

    def can_send_alert(self, now: datetime | None = None, cooldown_minutes: int = 60) -> bool:
        now_utc = now.astimezone(timezone.utc) if now else utc_now()
        last_alert = parse_iso_utc(self.state.get("last_alert_at"))
        if last_alert is None:
            return True
        return (now_utc - last_alert).total_seconds() >= cooldown_minutes * 60

    def mark_alert_sent(self, now: datetime | None = None) -> None:
        self.state["last_alert_at"] = to_iso_utc(now or utc_now())
