"""Multi-tier zone historical baseline resolver for cold-start and offline stations."""

from __future__ import annotations

import datetime
import math
from typing import Callable, Iterable, Mapping

from charging_rec_feats.battery_norm_encoder.contracts import (
    DEFAULT_PHYSICAL_BOUNDS,
    EncodedStationFeatures,
    FallbackNormReference,
)
from charging_rec_feats.station_schema_evolver.contracts import SchemaGenerationSnapshot
from charging_rec_feats.swap_event_window.contracts import StationWindowFeatures
from charging_rec_feats.zone_baseline_backup.contracts import (
    TIER_CITY_CONSERVATIVE,
    TIER_REALTIME,
    TIER_STATION_RECENT,
    TIER_ZONE_ALLDAY,
    TIER_ZONE_TIMESLOT,
    FallbackPolicyConfig,
    ResolvedStationFeature,
    StationHealthContext,
    ZoneBaselineProfile,
)

# Normalizer injected by the pipeline: maps an arbitrary metric row onto the live Welford scale.
FallbackNormalizer = Callable[
    [Mapping[str, float], FallbackNormReference],
    tuple[dict[str, float], tuple[str, ...]],
]

LEGACY_SCALE_TAG = "legacy_city_heuristic"
REALTIME_SCALE_TAG = "realtime_welford"


def extract_time_slot(request_ts: int, tz_offset_hours: int = 8) -> tuple[int, str]:
    """Convert Unix timestamp to local hour slot (0..23) and day_type (weekday/weekend)."""
    tz = datetime.timezone(datetime.timedelta(hours=tz_offset_hours))
    dt = datetime.datetime.fromtimestamp(int(request_ts), tz=tz)
    day_type = "weekend" if dt.weekday() >= 5 else "weekday"
    return dt.hour, day_type


class ZoneBaselineResolver:
    """Resolves serving features through L0 -> L1 -> L2 -> L3 -> L4 fallback hierarchy."""

    def __init__(
        self,
        config: FallbackPolicyConfig,
        profiles: Iterable[ZoneBaselineProfile] = (),
        norm_reference: FallbackNormReference | None = None,
        fallback_normalizer: FallbackNormalizer | None = None,
    ) -> None:
        self._config = config
        self._norm_reference = norm_reference
        self._fallback_normalizer = fallback_normalizer
        self._timeslot_index: dict[tuple[str, int, str], ZoneBaselineProfile] = {}
        self._allday_index: dict[str, ZoneBaselineProfile] = {}
        self.register_profiles(profiles)

    def attach_norm_scale(
        self,
        norm_reference: FallbackNormReference | None,
        fallback_normalizer: FallbackNormalizer | None,
    ) -> None:
        """Bind the live Welford scale mapping so fallback tiers normalize on the same scale."""
        self._norm_reference = norm_reference
        self._fallback_normalizer = fallback_normalizer

    def register_profiles(self, profiles: Iterable[ZoneBaselineProfile]) -> None:
        """Index zone timeslot and all-day baselines deterministically."""
        for profile in profiles:
            if profile.hour_slot is not None:
                key = (profile.zone_id, int(profile.hour_slot), profile.day_type)
                self._timeslot_index[key] = profile
            else:
                self._allday_index[profile.zone_id] = profile

        # Derive zone all-day average automatically when only timeslot profiles exist.
        by_zone: dict[str, list[ZoneBaselineProfile]] = {}
        for profile in self._timeslot_index.values():
            by_zone.setdefault(profile.zone_id, []).append(profile)
        for zone_id, zone_profiles in sorted(by_zone.items()):
            if zone_id in self._allday_index:
                continue
            metric_keys = sorted({k for p in zone_profiles for k in p.metrics})
            averaged = {
                k: round(
                    sum(p.metrics[k] for p in zone_profiles if k in p.metrics)
                    / max(1, sum(1 for p in zone_profiles if k in p.metrics)),
                    6,
                )
                for k in metric_keys
            }
            self._allday_index[zone_id] = ZoneBaselineProfile(
                zone_id=zone_id,
                hour_slot=None,
                day_type="all",
                sample_stations=max(p.sample_stations for p in zone_profiles),
                metrics=averaged,
            )

    def detect_fallback_reasons(
        self,
        window_features: StationWindowFeatures,
        encoded_features: EncodedStationFeatures,
        health: StationHealthContext | None,
        request_ts: int,
    ) -> tuple[str, ...]:
        """Inspect station state to identify every reason requiring fallback."""
        reasons: list[str] = []
        if health is not None and health.is_new_station:
            reasons.append("new_station_cold_start")
        if health is not None and health.is_offline:
            reasons.append("station_offline")
        if window_features.bucket_empty or window_features.event_count < self._config.min_station_events:
            reasons.append("empty_time_bucket")
        if encoded_features.ood_rejected:
            reasons.append("ood_telemetry_rejected")

        latest_ts = window_features.latest_event_ts
        if health is not None and health.last_heartbeat_ts is not None:
            latest_ts = (
                health.last_heartbeat_ts
                if latest_ts is None
                else max(latest_ts, health.last_heartbeat_ts)
            )
        if latest_ts is not None and (request_ts - latest_ts) > self._config.stale_heartbeat_sec:
            reasons.append("stale_heartbeat")
        return tuple(reasons)

    def resolve_station(
        self,
        window_features: StationWindowFeatures,
        encoded_features: EncodedStationFeatures,
        snapshot: SchemaGenerationSnapshot,
        request_ts: int,
        health: StationHealthContext | None = None,
    ) -> ResolvedStationFeature:
        """Resolve final features for a station, cascading to zone/city baseline when needed."""
        reasons = self.detect_fallback_reasons(
            window_features=window_features,
            encoded_features=encoded_features,
            health=health,
            request_ts=request_ts,
        )

        if not reasons:
            conf = float(self._config.confidence_by_tier.get(TIER_REALTIME, 1.0))
            rec_score = round(encoded_features.readiness_score * conf, 6)
            return ResolvedStationFeature(
                station_id=window_features.station_id,
                zone_id=window_features.zone_id,
                window_start=window_features.window_start,
                window_end=window_features.window_end,
                schema_generation=snapshot.generation,
                param_digest=snapshot.param_digest,
                serving_tier=TIER_REALTIME,
                used_fallback=False,
                fallback_reasons=(),
                confidence=conf,
                effective_metrics=dict(window_features.canonical_features),
                normalized_features=dict(encoded_features.normalized_features),
                recommendation_score=rec_score,
                baseline_source_tag=f"live:{window_features.station_id}:g{snapshot.generation}",
                norm_scale_tag=REALTIME_SCALE_TAG,
            )

        tier, metrics, source_tag, rejected_reasons = self._select_fallback_tier(
            zone_id=window_features.zone_id,
            request_ts=request_ts,
            health=health,
        )
        all_reasons = tuple(reasons) + tuple(rejected_reasons)
        conf = float(self._config.confidence_by_tier[tier])
        synth_norm, scale_tag, base_readiness = self._project_fallback(metrics)
        rec_score = round(base_readiness * conf, 6)

        return ResolvedStationFeature(
            station_id=window_features.station_id,
            zone_id=window_features.zone_id,
            window_start=window_features.window_start,
            window_end=window_features.window_end,
            schema_generation=snapshot.generation,
            param_digest=snapshot.param_digest,
            serving_tier=tier,
            used_fallback=True,
            fallback_reasons=all_reasons,
            confidence=conf,
            effective_metrics=metrics,
            normalized_features=synth_norm,
            recommendation_score=rec_score,
            baseline_source_tag=f"{source_tag}:g{snapshot.generation}",
            norm_scale_tag=scale_tag,
        )

    def _select_fallback_tier(
        self,
        zone_id: str,
        request_ts: int,
        health: StationHealthContext | None,
    ) -> tuple[str, dict[str, float], str, tuple[str, ...]]:
        rejected: list[str] = []

        # Tier 1: Station own recent healthy metrics (not eligible for newly commissioned stations).
        l1_ok, l1_reasons = self._validate_recent_health(health, request_ts)
        if (
            health is not None
            and not health.is_new_station
            and l1_ok
            and health.recent_healthy_metrics
        ):
            return (
                TIER_STATION_RECENT,
                {
                    k: round(float(v), 6)
                    for k, v in sorted(health.recent_healthy_metrics.items())
                },
                f"station_recent:{health.station_id}",
                (),
            )
        if health is not None and health.recent_healthy_metrics and not health.is_new_station:
            # Own history existed but failed the freshness/bounds gate; record why L1 was skipped.
            rejected.extend(l1_reasons)

        hour_slot, day_type = extract_time_slot(request_ts)

        # Tier 2: Same urban zone + exact hour slot + weekday/weekend profile.
        slot_profile = self._timeslot_index.get((zone_id, hour_slot, day_type))
        if slot_profile is not None:
            return (
                TIER_ZONE_TIMESLOT,
                dict(slot_profile.metrics),
                f"zone_slot:{zone_id}:h{hour_slot:02d}:{day_type}",
                tuple(rejected),
            )

        # Tier 2b: Nearest hour slot within +-1 hour in same zone & day_type.
        for offset in (-1, 1):
            neighbor_hour = (hour_slot + offset) % 24
            neighbor = self._timeslot_index.get((zone_id, neighbor_hour, day_type))
            if neighbor is not None:
                return (
                    TIER_ZONE_TIMESLOT,
                    dict(neighbor.metrics),
                    f"zone_slot_adj:{zone_id}:h{neighbor_hour:02d}:{day_type}",
                    tuple(rejected),
                )

        # Tier 3: Same urban zone all-day aggregated baseline.
        allday_profile = self._allday_index.get(zone_id)
        if allday_profile is not None:
            return (
                TIER_ZONE_ALLDAY,
                dict(allday_profile.metrics),
                f"zone_allday:{zone_id}",
                tuple(rejected),
            )

        # Tier 4: City-wide conservative fallback baseline.
        return (
            TIER_CITY_CONSERVATIVE,
            dict(self._config.city_conservative_defaults),
            "city_conservative:default",
            tuple(rejected),
        )

    def _validate_recent_health(
        self,
        health: StationHealthContext | None,
        request_ts: int,
    ) -> tuple[bool, tuple[str, ...]]:
        """Gate L1: stale or out-of-bounds historical health must never serve as first fallback."""
        if health is None or not health.recent_healthy_metrics:
            return False, ()
        reasons: list[str] = []
        metrics = health.recent_healthy_metrics

        for key, raw_val in sorted(metrics.items()):
            val = float(raw_val)
            if not math.isfinite(val):
                reasons.append("recent_snapshot_non_finite")
                break
            bounds = DEFAULT_PHYSICAL_BOUNDS.get(key)
            if bounds is not None and not (bounds[0] <= val <= bounds[1]):
                reasons.append("recent_snapshot_metrics_out_of_bounds")
                break

        snapshot_ts = health.recent_snapshot_ts
        if snapshot_ts is None:
            snapshot_ts = health.last_heartbeat_ts
        if snapshot_ts is None:
            reasons.append("recent_snapshot_age_unknown")
        elif (request_ts - int(snapshot_ts)) > self._config.recent_snapshot_max_age_sec:
            reasons.append("recent_snapshot_stale")

        return (not reasons), tuple(reasons)

    def _project_fallback(
        self,
        metrics: Mapping[str, float],
    ) -> tuple[dict[str, float], str, float]:
        """Project fallback metrics onto the live normalization scale and derive readiness.

        When the live Welford reference is attached (the serving path), fallback metrics are
        standardized through exactly the same mean/std scale, zero-variance guard and z-clamp
        range as realtime stations, and readiness uses the same logit formula. The legacy
        hardcoded city-center mapping remains only as a backstop for callers without a reference.
        """
        if self._norm_reference is not None and self._fallback_normalizer is not None:
            normalized, _zero_var = self._fallback_normalizer(metrics, self._norm_reference)
            readiness = self._shared_readiness(normalized)
            return normalized, str(self._norm_reference.source_tag), readiness
        legacy_norm = self._synthesize_fallback_norm_legacy(metrics)
        legacy_readiness = self._baseline_readiness(metrics)
        return legacy_norm, LEGACY_SCALE_TAG, legacy_readiness

    @staticmethod
    def _shared_readiness(normalized: Mapping[str, float]) -> float:
        """Same bounded [0, 1] readiness logit as WelfordNormEncoder for live stations."""
        bays_z = float(normalized.get("full_charged_bays", 0.0))
        soh_z = float(normalized.get("pack_soh_ratio", 0.0))
        queue_z = float(normalized.get("queue_length", 0.0))
        wait_z = float(normalized.get("queue_wait_sec", 0.0))
        logit = (0.45 * bays_z) + (0.15 * soh_z) - (0.35 * queue_z) - (0.40 * wait_z)
        logit = max(-20.0, min(20.0, logit))
        return round(1.0 / (1.0 + math.exp(-logit)), 6)

    def _synthesize_fallback_norm_legacy(self, metrics: Mapping[str, float]) -> dict[str, float]:
        """Deprecated backstop: express fallback metrics relative to a hardcoded city center."""
        center = self._config.city_conservative_defaults
        scales = {
            "full_charged_bays": 4.0,
            "queue_length": 3.0,
            "queue_wait_sec": 180.0,
            "swap_cycle_sec": 60.0,
            "pack_soh_ratio": 0.05,
            "grid_load_kw": 150.0,
        }
        result: dict[str, float] = {}
        for key in sorted(center):
            val = float(metrics.get(key, center[key]))
            z_approx = (val - float(center[key])) / scales.get(key, 1.0)
            result[key] = round(max(-2.0, min(2.0, z_approx)), 6)
        return result

    @staticmethod
    def _baseline_readiness(metrics: Mapping[str, float]) -> float:
        bays = float(metrics.get("full_charged_bays", 5.0))
        queue = float(metrics.get("queue_length", 3.0))
        wait = float(metrics.get("queue_wait_sec", 270.0))
        soh = float(metrics.get("pack_soh_ratio", 0.91))
        logit = (0.18 * (bays - 4.0)) - (0.22 * queue) - (0.0025 * (wait - 240.0)) + (4.0 * (soh - 0.9))
        logit = max(-10.0, min(10.0, logit))
        return round(1.0 / (1.0 + math.exp(-logit)), 6)
