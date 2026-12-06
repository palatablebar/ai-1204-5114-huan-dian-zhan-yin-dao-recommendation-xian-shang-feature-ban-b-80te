"""Contracts for multi-tier cold-start and offline swap station fallback."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

TIER_REALTIME = "L0_REALTIME"
TIER_STATION_RECENT = "L1_STATION_RECENT"
TIER_ZONE_TIMESLOT = "L2_ZONE_TIMESLOT"
TIER_ZONE_ALLDAY = "L3_ZONE_ALLDAY"
TIER_CITY_CONSERVATIVE = "L4_CITY_CONSERVATIVE"

# Canonical fallback cascade order; confidence MUST strictly decay along this sequence.
TIER_ORDER: tuple[str, ...] = (
    TIER_REALTIME,
    TIER_STATION_RECENT,
    TIER_ZONE_TIMESLOT,
    TIER_ZONE_ALLDAY,
    TIER_CITY_CONSERVATIVE,
)

DEFAULT_TIER_CONFIDENCE: dict[str, float] = {
    TIER_REALTIME: 1.0,
    TIER_STATION_RECENT: 0.85,
    TIER_ZONE_TIMESLOT: 0.72,
    TIER_ZONE_ALLDAY: 0.55,
    TIER_CITY_CONSERVATIVE: 0.35,
}

# Default freshness window for a station's own healthy snapshot to qualify as L1 fallback.
DEFAULT_RECENT_SNAPSHOT_MAX_AGE_SEC = 72 * 3600


class FallbackPolicyError(ValueError):
    """Raised at the build entry when the fallback policy violates structural invariants."""


def validate_tier_confidence_order(
    confidence_by_tier: Mapping[str, float],
    configured_tiers: frozenset[str] | None = None,
) -> None:
    """Reject configs whose confidence does not strictly decay along L0 -> L1 -> L2 -> L3 -> L4.

    The guidance ranker compares fallback stations against live stations in one list, so the
    confidence discount must be a strictly monotone, bounded function of fallback depth: a deeper
    tier may never carry equal or higher confidence than a shallower one. When
    ``configured_tiers`` is supplied, every canonical tier must be present in the override.
    """
    if configured_tiers is not None:
        missing = [tier for tier in TIER_ORDER if tier not in configured_tiers]
        if missing:
            raise FallbackPolicyError(
                "zone_fallback.confidence_by_tier missing required tier(s): " + ", ".join(missing)
            )
    values: list[float] = []
    for tier in TIER_ORDER:
        if tier not in confidence_by_tier:
            raise FallbackPolicyError(
                f"zone_fallback.confidence_by_tier missing required tier: {tier}"
            )
        val = float(confidence_by_tier[tier])
        if not (0.0 < val <= 1.0):
            raise FallbackPolicyError(
                f"confidence for {tier} must be within (0.0, 1.0], got {val}"
            )
        values.append(val)
    for shallower, deeper, idx in zip(values, values[1:], range(1, len(values))):
        if deeper >= shallower:
            raise FallbackPolicyError(
                "confidence_by_tier must strictly decay along "
                f"L0->L1->L2->L3->L4, but {TIER_ORDER[idx]}={deeper} "
                f">= {TIER_ORDER[idx - 1]}={shallower}"
            )

DEFAULT_CITY_BASELINE: dict[str, float] = {
    "full_charged_bays": 5.0,
    "queue_length": 3.0,
    "queue_wait_sec": 270.0,
    "swap_cycle_sec": 240.0,
    "pack_soh_ratio": 0.91,
    "grid_load_kw": 320.0,
}


@dataclass(frozen=True)
class FallbackPolicyConfig:
    """Policy parameters controlling station fallback trigger and confidence decay."""

    stale_heartbeat_sec: int = 600
    min_station_events: int = 1
    recent_snapshot_max_age_sec: int = DEFAULT_RECENT_SNAPSHOT_MAX_AGE_SEC
    confidence_by_tier: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_TIER_CONFIDENCE))
    city_conservative_defaults: dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_CITY_BASELINE)
    )

    @classmethod
    def from_policy(cls, policy: dict[str, Any] | None) -> "FallbackPolicyConfig":
        section = (policy or {}).get("zone_fallback", {})
        raw_conf = section.get("confidence_by_tier")
        configured: frozenset[str] | None = None
        conf = dict(DEFAULT_TIER_CONFIDENCE)
        if raw_conf:
            configured = frozenset(str(k) for k in raw_conf)
            for key, val in raw_conf.items():
                conf[str(key)] = float(val)
        # Build entry must refuse broken tier ordering before any feature batch is served.
        validate_tier_confidence_order(conf, configured_tiers=configured)
        city_defaults = dict(DEFAULT_CITY_BASELINE)
        for key, val in (section.get("city_conservative_defaults") or {}).items():
            city_defaults[str(key)] = float(val)
        max_age = int(
            section.get("recent_snapshot_max_age_sec", DEFAULT_RECENT_SNAPSHOT_MAX_AGE_SEC)
        )
        if max_age <= 0:
            raise FallbackPolicyError(
                f"recent_snapshot_max_age_sec must be positive, got {max_age}"
            )
        stale_heartbeat = int(section.get("stale_heartbeat_sec", 600))
        if stale_heartbeat <= 0:
            raise FallbackPolicyError(
                f"stale_heartbeat_sec must be positive, got {stale_heartbeat}"
            )
        return cls(
            stale_heartbeat_sec=stale_heartbeat,
            min_station_events=int(section.get("min_station_events", 1)),
            recent_snapshot_max_age_sec=max_age,
            confidence_by_tier=conf,
            city_conservative_defaults=city_defaults,
        )


@dataclass(frozen=True)
class ZoneBaselineProfile:
    """Historical swap queue baseline for a zone + hour slot or zone all-day scope."""

    zone_id: str
    hour_slot: int | None
    day_type: str
    sample_stations: int
    metrics: dict[str, float]

    def to_dict(self) -> dict[str, Any]:
        return {
            "zone_id": self.zone_id,
            "hour_slot": self.hour_slot,
            "day_type": self.day_type,
            "sample_stations": self.sample_stations,
            "metrics": dict(self.metrics),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ZoneBaselineProfile":
        raw_hour = payload.get("hour_slot")
        return cls(
            zone_id=str(payload["zone_id"]),
            hour_slot=None if raw_hour is None else int(raw_hour),
            day_type=str(payload.get("day_type", "weekday")),
            sample_stations=int(payload.get("sample_stations", 1)),
            metrics={str(k): float(v) for k, v in (payload.get("metrics") or {}).items()},
        )


@dataclass(frozen=True)
class StationHealthContext:
    """Operational status metadata for a swap station at recommendation time."""

    station_id: str
    zone_id: str
    is_new_station: bool = False
    is_offline: bool = False
    last_heartbeat_ts: int | None = None
    recent_healthy_metrics: dict[str, float] | None = None
    recent_snapshot_ts: int | None = None


@dataclass(frozen=True)
class ResolvedStationFeature:
    """Final serving-ready swap station feature bundle after fallback resolution."""

    station_id: str
    zone_id: str
    window_start: int
    window_end: int
    schema_generation: int
    param_digest: str
    serving_tier: str
    used_fallback: bool
    fallback_reasons: tuple[str, ...]
    confidence: float
    effective_metrics: dict[str, float]
    normalized_features: dict[str, float]
    recommendation_score: float
    baseline_source_tag: str
    norm_scale_tag: str = "realtime_welford"

    def to_dict(self) -> dict[str, Any]:
        return {
            "station_id": self.station_id,
            "zone_id": self.zone_id,
            "window_start": self.window_start,
            "window_end": self.window_end,
            "schema_generation": self.schema_generation,
            "param_digest": self.param_digest,
            "serving_tier": self.serving_tier,
            "used_fallback": self.used_fallback,
            "fallback_reasons": list(self.fallback_reasons),
            "confidence": self.confidence,
            "effective_metrics": dict(self.effective_metrics),
            "normalized_features": dict(self.normalized_features),
            "recommendation_score": self.recommendation_score,
            "baseline_source_tag": self.baseline_source_tag,
            "norm_scale_tag": self.norm_scale_tag,
        }
