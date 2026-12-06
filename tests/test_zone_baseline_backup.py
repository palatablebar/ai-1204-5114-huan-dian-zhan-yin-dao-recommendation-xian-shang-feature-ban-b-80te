"""Unit tests for M5 zone_baseline_backup: multi-tier cold-start and offline fallback."""

from __future__ import annotations

import unittest

from charging_rec_feats.battery_norm_encoder import (
    BatteryNormEncoderService,
    FallbackNormReference,
)
from charging_rec_feats.battery_norm_encoder.contracts import EncodedStationFeatures
from charging_rec_feats.station_schema_evolver.contracts import SchemaGenerationSnapshot
from charging_rec_feats.swap_event_window.contracts import StationWindowFeatures
from charging_rec_feats.zone_baseline_backup import (
    FallbackPolicyError,
    StationHealthContext,
    TIER_ORDER,
    ZoneBaselineBackupService,
    ZoneBaselineProfile,
)


def _snapshot(gen: int = 2, digest: str = "abcdef0123456789") -> SchemaGenerationSnapshot:
    return SchemaGenerationSnapshot(
        generation=gen,
        schema_version="v2.1",
        param_digest=digest,
        operator_params={"window_sec": 900},
        bridge_rules=(),
        updated_by="test",
        updated_at=1764842000,
    )


def _win(
    station_id: str,
    zone_id: str,
    bucket_empty: bool = False,
    latest_ts: int | None = 1764842350,
    gen: int = 2,
) -> StationWindowFeatures:
    return StationWindowFeatures(
        station_id=station_id,
        zone_id=zone_id,
        window_start=1764841500,
        window_end=1764842400,
        schema_generation=gen,
        param_digest="abcdef0123456789",
        event_count=0 if bucket_empty else 3,
        dedup_dropped_count=0,
        leaked_blocked_count=0,
        bucket_empty=bucket_empty,
        latest_event_ts=latest_ts,
        canonical_features={
            "full_charged_bays": 11.0,
            "queue_length": 2.0,
            "queue_wait_sec": 170.0,
            "swap_cycle_sec": 215.0,
            "pack_soh_ratio": 0.94,
            "grid_load_kw": 390.0,
        },
    )


def _enc(station_id: str, zone_id: str, ood_rejected: bool = False, readiness: float = 0.78) -> EncodedStationFeatures:
    return EncodedStationFeatures(
        station_id=station_id,
        zone_id=zone_id,
        schema_generation=2,
        param_digest="abcdef0123456789",
        raw_features={"full_charged_bays": 11.0, "queue_length": 2.0, "queue_wait_sec": 170.0},
        normalized_features={"full_charged_bays": 0.6, "queue_length": -0.4, "queue_wait_sec": -0.5},
        zero_variance_guarded_fields=(),
        ood_rejected=ood_rejected,
        ood_alerts=(),
        readiness_score=0.0 if ood_rejected else readiness,
    )


CANONICAL_METRICS = {
    "full_charged_bays": 7.5,
    "queue_length": 4.0,
    "queue_wait_sec": 300.0,
    "swap_cycle_sec": 225.0,
    "pack_soh_ratio": 0.93,
    "grid_load_kw": 470.0,
}

REFERENCE_ROWS = [
    {"full_charged_bays": 12.0, "queue_length": 1.0, "queue_wait_sec": 120.0,
     "swap_cycle_sec": 210.0, "pack_soh_ratio": 0.95, "grid_load_kw": 350.0},
    {"full_charged_bays": 6.0, "queue_length": 5.0, "queue_wait_sec": 360.0,
     "swap_cycle_sec": 230.0, "pack_soh_ratio": 0.92, "grid_load_kw": 480.0},
    {"full_charged_bays": 10.0, "queue_length": 2.0, "queue_wait_sec": 180.0,
     "swap_cycle_sec": 205.0, "pack_soh_ratio": 0.94, "grid_load_kw": 400.0},
    {"full_charged_bays": 8.0, "queue_length": 4.0, "queue_wait_sec": 300.0,
     "swap_cycle_sec": 225.0, "pack_soh_ratio": 0.93, "grid_load_kw": 450.0},
]


class TestZoneBaselineBackup(unittest.TestCase):
    def setUp(self) -> None:
        self.request_ts = 1764842400  # 2025-12-04 18:00:00 +08:00 (Thursday weekday, hour 18)
        self.service = ZoneBaselineBackupService(
            profiles=[
                ZoneBaselineProfile(
                    zone_id="zone-chaoyang-cbd",
                    hour_slot=18,
                    day_type="weekday",
                    sample_stations=12,
                    metrics=dict(CANONICAL_METRICS),
                ),
                ZoneBaselineProfile(
                    zone_id="zone-nanshan-hi-tech",
                    hour_slot=None,
                    day_type="all",
                    sample_stations=8,
                    metrics={
                        "full_charged_bays": 10.0,
                        "queue_length": 2.0,
                        "queue_wait_sec": 195.0,
                        "swap_cycle_sec": 220.0,
                        "pack_soh_ratio": 0.94,
                        "grid_load_kw": 410.0,
                    },
                ),
            ]
        )

    def test_healthy_station_serves_l0_realtime_with_full_confidence(self) -> None:
        snap = _snapshot(gen=2)
        resolved = self.service.resolve_station(
            _win("ST-OK", "zone-chaoyang-cbd"),
            _enc("ST-OK", "zone-chaoyang-cbd", readiness=0.81),
            snap,
            request_ts=self.request_ts,
        )
        self.assertEqual(resolved.serving_tier, "L0_REALTIME")
        self.assertFalse(resolved.used_fallback)
        self.assertEqual(resolved.confidence, 1.0)
        self.assertEqual(resolved.schema_generation, 2)
        self.assertAlmostEqual(resolved.recommendation_score, 0.81, places=6)

    def test_offline_station_with_recent_snapshot_uses_l1_station_recent(self) -> None:
        health = StationHealthContext(
            station_id="ST-OFF",
            zone_id="zone-chaoyang-cbd",
            is_offline=True,
            last_heartbeat_ts=self.request_ts - 1200,
            recent_snapshot_ts=self.request_ts - 600,
            recent_healthy_metrics={
                "full_charged_bays": 9.0,
                "queue_length": 2.0,
                "queue_wait_sec": 200.0,
                "swap_cycle_sec": 220.0,
                "pack_soh_ratio": 0.93,
                "grid_load_kw": 380.0,
            },
        )
        resolved = self.service.resolve_station(
            _win("ST-OFF", "zone-chaoyang-cbd", bucket_empty=True, latest_ts=None),
            _enc("ST-OFF", "zone-chaoyang-cbd"),
            _snapshot(gen=3),
            request_ts=self.request_ts,
            health=health,
        )
        self.assertEqual(resolved.serving_tier, "L1_STATION_RECENT")
        self.assertTrue(resolved.used_fallback)
        self.assertIn("station_offline", resolved.fallback_reasons)
        self.assertIn("stale_heartbeat", resolved.fallback_reasons)
        self.assertEqual(resolved.schema_generation, 3)
        self.assertEqual(resolved.effective_metrics["full_charged_bays"], 9.0)

    def test_new_station_cold_start_skips_l1_and_uses_l2_zone_timeslot(self) -> None:
        health = StationHealthContext(
            station_id="ST-NEW",
            zone_id="zone-chaoyang-cbd",
            is_new_station=True,
            recent_healthy_metrics={"full_charged_bays": 99.0},
        )
        resolved = self.service.resolve_station(
            _win("ST-NEW", "zone-chaoyang-cbd", bucket_empty=True, latest_ts=None),
            _enc("ST-NEW", "zone-chaoyang-cbd"),
            _snapshot(gen=2),
            request_ts=self.request_ts,
            health=health,
        )
        self.assertEqual(resolved.serving_tier, "L2_ZONE_TIMESLOT")
        self.assertIn("new_station_cold_start", resolved.fallback_reasons)
        self.assertEqual(resolved.effective_metrics["full_charged_bays"], 7.5)
        self.assertIn("zone_slot:zone-chaoyang-cbd:h18:weekday:g2", resolved.baseline_source_tag)

    def test_ood_rejected_station_falls_back_to_l3_zone_allday_when_slot_absent(self) -> None:
        resolved = self.service.resolve_station(
            _win("ST-NS-OOD", "zone-nanshan-hi-tech"),
            _enc("ST-NS-OOD", "zone-nanshan-hi-tech", ood_rejected=True),
            _snapshot(gen=4),
            request_ts=self.request_ts,
        )
        self.assertEqual(resolved.serving_tier, "L3_ZONE_ALLDAY")
        self.assertTrue(resolved.used_fallback)
        self.assertIn("ood_telemetry_rejected", resolved.fallback_reasons)
        self.assertEqual(resolved.effective_metrics["full_charged_bays"], 10.0)
        self.assertIn(":g4", resolved.baseline_source_tag)

    def test_unknown_zone_cascades_to_l4_city_conservative_baseline(self) -> None:
        resolved = self.service.resolve_station(
            _win("ST-FAR", "zone-unknown-suburb", bucket_empty=True, latest_ts=None),
            _enc("ST-FAR", "zone-unknown-suburb"),
            _snapshot(gen=2),
            request_ts=self.request_ts,
        )
        self.assertEqual(resolved.serving_tier, "L4_CITY_CONSERVATIVE")
        self.assertEqual(resolved.confidence, 0.35)
        self.assertEqual(resolved.effective_metrics["full_charged_bays"], 5.0)
        self.assertGreater(resolved.recommendation_score, 0.0)

    def test_adjacent_hour_slot_matches_l2_when_exact_hour_missing(self) -> None:
        # 19:00 +08:00 is +1 hour from registered 18:00 weekday slot.
        next_hour_ts = self.request_ts + 3600
        resolved = self.service.resolve_station(
            _win("ST-ADJ", "zone-chaoyang-cbd", bucket_empty=True, latest_ts=None),
            _enc("ST-ADJ", "zone-chaoyang-cbd"),
            _snapshot(gen=2),
            request_ts=next_hour_ts,
        )
        self.assertEqual(resolved.serving_tier, "L2_ZONE_TIMESLOT")
        self.assertIn("zone_slot_adj:zone-chaoyang-cbd:h18:weekday", resolved.baseline_source_tag)


class TestFallbackSharedNormalizationScale(unittest.TestCase):
    """Fallback features must enter guidance ranking through the live Welford scale mapping."""

    def setUp(self) -> None:
        self.request_ts = 1764842400
        self.norm_service = BatteryNormEncoderService()
        self.norm_service.fit_reference(REFERENCE_ROWS)
        self.reference: FallbackNormReference = self.norm_service.fallback_reference()
        self.service = ZoneBaselineBackupService(
            profiles=[
                ZoneBaselineProfile(
                    zone_id="zone-chaoyang-cbd",
                    hour_slot=18,
                    day_type="weekday",
                    sample_stations=12,
                    metrics=dict(CANONICAL_METRICS),
                ),
            ]
        )
        self.service.attach_norm_scale(
            self.reference, self.norm_service.encode_fallback_metrics
        )

    def test_fallback_normalized_features_match_live_scale_for_identical_metrics(self) -> None:
        # Same metric row encoded directly via the live encoder path vs the fallback projection.
        direct_norm, _ = self.norm_service.encode_fallback_metrics(
            CANONICAL_METRICS, self.reference
        )
        health = StationHealthContext(
            station_id="ST-FB",
            zone_id="zone-chaoyang-cbd",
            is_new_station=True,
        )
        resolved = self.service.resolve_station(
            _win("ST-FB", "zone-chaoyang-cbd", bucket_empty=True, latest_ts=None),
            _enc("ST-FB", "zone-chaoyang-cbd"),
            _snapshot(gen=2),
            request_ts=self.request_ts,
            health=health,
        )
        self.assertEqual(resolved.serving_tier, "L2_ZONE_TIMESLOT")
        self.assertEqual(resolved.norm_scale_tag, "realtime_welford")
        self.assertEqual(resolved.normalized_features, direct_norm)
        # Every projected z must lie inside the live encoder clamp range.
        for z in resolved.normalized_features.values():
            self.assertGreaterEqual(z, self.reference.z_clamp_min)
            self.assertLessEqual(z, self.reference.z_clamp_max)

    def test_fallback_and_live_station_with_same_metrics_are_rank_comparable(self) -> None:
        # A fallback station and a live station reporting identical canonical metrics must
        # produce identical normalized vectors; only tier confidence may separate their scores.
        shared_metrics = dict(CANONICAL_METRICS)
        live_window = StationWindowFeatures(
            station_id="ST-LIVE",
            zone_id="zone-chaoyang-cbd",
            window_start=1764841500,
            window_end=1764842400,
            schema_generation=2,
            param_digest="abcdef0123456789",
            event_count=4,
            dedup_dropped_count=0,
            leaked_blocked_count=0,
            bucket_empty=False,
            latest_event_ts=1764842350,
            canonical_features=dict(shared_metrics),
        )
        live_encoded = self.norm_service.encode_station(live_window)
        fallback_norm, _ = self.norm_service.encode_fallback_metrics(
            shared_metrics, self.reference
        )
        self.assertEqual(live_encoded.normalized_features, fallback_norm)

    def test_hardcoded_city_heuristic_is_not_used_when_reference_attached(self) -> None:
        legacy = self.service._resolver._synthesize_fallback_norm_legacy(CANONICAL_METRICS)
        health = StationHealthContext(
            station_id="ST-FB2",
            zone_id="zone-chaoyang-cbd",
            is_new_station=True,
        )
        resolved = self.service.resolve_station(
            _win("ST-FB2", "zone-chaoyang-cbd", bucket_empty=True, latest_ts=None),
            _enc("ST-FB2", "zone-chaoyang-cbd"),
            _snapshot(gen=2),
            request_ts=self.request_ts,
            health=health,
        )
        self.assertNotEqual(resolved.normalized_features, legacy)
        self.assertEqual(resolved.norm_scale_tag, "realtime_welford")

    def test_legacy_backstop_tagged_explicitly_without_reference(self) -> None:
        bare_service = ZoneBaselineBackupService(profiles=[])
        health = StationHealthContext(
            station_id="ST-BARE",
            zone_id="zone-nowhere",
            is_new_station=True,
        )
        resolved = bare_service.resolve_station(
            _win("ST-BARE", "zone-nowhere", bucket_empty=True, latest_ts=None),
            _enc("ST-BARE", "zone-nowhere"),
            _snapshot(gen=2),
            request_ts=self.request_ts,
            health=health,
        )
        self.assertEqual(resolved.serving_tier, "L4_CITY_CONSERVATIVE")
        self.assertEqual(resolved.norm_scale_tag, "legacy_city_heuristic")

    def test_zero_variance_reference_field_projects_safe_zero_without_nan(self) -> None:
        # A constant reference stream yields zero variance: fallback projection must stay finite.
        const_norm = BatteryNormEncoderService()
        const_norm.fit_reference(
            [
                {"full_charged_bays": 8.0, "queue_length": 3.0, "queue_wait_sec": 250.0,
                 "swap_cycle_sec": 220.0, "pack_soh_ratio": 0.93, "grid_load_kw": 420.0}
                for _ in range(4)
            ]
        )
        const_ref = const_norm.fallback_reference()
        projected, zero_var = const_norm.encode_fallback_metrics(CANONICAL_METRICS, const_ref)
        self.assertTrue(zero_var)
        for value in projected.values():
            self.assertEqual(value, 0.0)


class TestRecentSnapshotL1EligibilityGate(unittest.TestCase):
    def setUp(self) -> None:
        self.request_ts = 1_000_000
        self.service = ZoneBaselineBackupService(profiles=[])

    def _resolve(self, health: StationHealthContext) -> object:
        return self.service.resolve_station(
            _win(health.station_id, "zone-x", bucket_empty=True, latest_ts=None),
            _enc(health.station_id, "zone-x"),
            _snapshot(gen=1),
            request_ts=self.request_ts,
            health=health,
        )

    def test_stale_snapshot_cannot_serve_as_l1_and_cascades(self) -> None:
        health = StationHealthContext(
            station_id="ST-STALE",
            zone_id="zone-x",
            is_offline=True,
            recent_snapshot_ts=self.request_ts - (3 * 24 * 3600 + 60),
            recent_healthy_metrics={"full_charged_bays": 9.0, "queue_length": 2.0},
        )
        resolved = self._resolve(health)
        self.assertNotEqual(resolved.serving_tier, "L1_STATION_RECENT")
        self.assertIn("recent_snapshot_stale", resolved.fallback_reasons)

    def test_snapshot_with_unknown_age_is_refused_l1(self) -> None:
        health = StationHealthContext(
            station_id="ST-NOAGE",
            zone_id="zone-x",
            is_offline=True,
            recent_healthy_metrics={"full_charged_bays": 9.0},
        )
        resolved = self._resolve(health)
        self.assertNotEqual(resolved.serving_tier, "L1_STATION_RECENT")
        self.assertIn("recent_snapshot_age_unknown", resolved.fallback_reasons)

    def test_out_of_bounds_snapshot_metrics_are_refused_l1(self) -> None:
        health = StationHealthContext(
            station_id="ST-OOB",
            zone_id="zone-x",
            is_offline=True,
            recent_snapshot_ts=self.request_ts - 60,
            recent_healthy_metrics={"full_charged_bays": 999.0},
        )
        resolved = self._resolve(health)
        self.assertNotEqual(resolved.serving_tier, "L1_STATION_RECENT")
        self.assertIn("recent_snapshot_metrics_out_of_bounds", resolved.fallback_reasons)

    def test_fresh_in_bounds_snapshot_remains_eligible_l1(self) -> None:
        health = StationHealthContext(
            station_id="ST-FRESH",
            zone_id="zone-x",
            is_offline=True,
            recent_snapshot_ts=self.request_ts - 60,
            recent_healthy_metrics={"full_charged_bays": 9.0, "queue_length": 2.0},
        )
        resolved = self._resolve(health)
        self.assertEqual(resolved.serving_tier, "L1_STATION_RECENT")
        self.assertNotIn("recent_snapshot_stale", resolved.fallback_reasons)


class TestTierConfidenceOrderValidation(unittest.TestCase):
    def test_default_tier_order_strictly_decays(self) -> None:
        service = ZoneBaselineBackupService()
        conf = service.config.confidence_by_tier
        values = [conf[tier] for tier in TIER_ORDER]
        for earlier, later in zip(values, values[1:]):
            self.assertGreater(earlier, later)

    def test_non_monotone_override_rejected_at_build_entry(self) -> None:
        with self.assertRaises(FallbackPolicyError):
            ZoneBaselineBackupService(
                policy={"zone_fallback": {"confidence_by_tier": {
                    "L0_REALTIME": 0.5,
                    "L1_STATION_RECENT": 0.9,
                    "L2_ZONE_TIMESLOT": 0.4,
                    "L3_ZONE_ALLDAY": 0.3,
                    "L4_CITY_CONSERVATIVE": 0.2,
                }}}
            )

    def test_equal_adjacent_tier_confidence_rejected(self) -> None:
        with self.assertRaises(FallbackPolicyError):
            ZoneBaselineBackupService(
                policy={"zone_fallback": {"confidence_by_tier": {
                    "L0_REALTIME": 1.0,
                    "L1_STATION_RECENT": 1.0,
                    "L2_ZONE_TIMESLOT": 0.72,
                    "L3_ZONE_ALLDAY": 0.55,
                    "L4_CITY_CONSERVATIVE": 0.35,
                }}}
            )

    def test_partial_tier_override_rejected(self) -> None:
        with self.assertRaises(FallbackPolicyError):
            ZoneBaselineBackupService(
                policy={"zone_fallback": {"confidence_by_tier": {"L0_REALTIME": 1.0}}}
            )

    def test_out_of_range_confidence_rejected(self) -> None:
        with self.assertRaises(FallbackPolicyError):
            ZoneBaselineBackupService(
                policy={"zone_fallback": {"confidence_by_tier": {
                    "L0_REALTIME": 1.0,
                    "L1_STATION_RECENT": 0.85,
                    "L2_ZONE_TIMESLOT": 0.72,
                    "L3_ZONE_ALLDAY": 0.55,
                    "L4_CITY_CONSERVATIVE": 1.2,
                }}}
            )


if __name__ == "__main__":
    unittest.main()
