from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app.ai import evidence_builder, technical_analysis
from app.market.technical_evidence import (
    INDICATOR_ALGORITHM_VERSION,
    build_anchored_vwap,
    build_breakout_evidence,
    build_corporate_action_contract,
    build_divergence_evidence,
    build_fibonacci_evidence,
    build_relative_strength,
    build_swing_evidence,
    build_technical_structure_v2,
    build_volume_profile,
    calculate_canonical_indicator_points,
    classify_latest_period,
    indicator_method_catalog,
    _corporate_contract_for_points,
    _snapshot_for_timeframe,
)
from app.market.technical_parameters import get_technical_analysis_parameters
from app.market import technical_report
from app.market.trading_calendar import next_taiwan_trading_day


def _points(
    closes: list[float],
    *,
    start: date = date(2026, 1, 1),
    volumes: list[float] | None = None,
) -> list[dict[str, object]]:
    resolved_volumes = volumes or [1_000 + index * 10 for index in range(len(closes))]
    return [
        {
            "time": start + timedelta(days=index),
            "open": close - 0.5,
            "high": close + 1.0,
            "low": close - 1.0,
            "close": close,
            "volume": resolved_volumes[index],
        }
        for index, close in enumerate(closes)
    ]


class TechnicalEvidenceTests(unittest.TestCase):
    def test_report_preserves_canonical_input_gate(self) -> None:
        result = technical_report._with_evidence_passport({
            "kind": "tw_stock_technical_report", "title": "up", "score": 5,
            "summary": "up", "badges": [{"label": "up"}],
            "data": {"daily_indicator": {"time": "2026-09-09", "input_quality": {
                "decision_usable": False, "available_bars": 15, "required_bars": 60,
                "reason_codes": ["TW_TECHNICAL_INSUFFICIENT_BARS"],
            }}},
        })
        self.assertFalse(result["decision_usable"])
        self.assertIsNone(result["score"])
        self.assertEqual(result["badges"], [])
        self.assertIn("TW_TECHNICAL_INSUFFICIENT_BARS", result["missing"])

    def setUp(self) -> None:
        self.parameters = get_technical_analysis_parameters(persisted_settings={})

    def test_price_evidence_preserves_fractional_values_above_one_hundred(self) -> None:
        for value in (99.95, 100.5, 482.5, 505.5, 1_000.25):
            with self.subTest(value=value):
                self.assertEqual(technical_analysis._round_price(value), value)
                self.assertEqual(evidence_builder.round_price(value), value)

    def test_one_daily_bar_cannot_produce_formal_technical_score(self) -> None:
        chart = {
            "data_quality": "ok",
            "volume_unit": "shares",
            "points": [
                {
                    "time": date(2026, 8, 27),
                    "close": 605,
                    "volume": 11_000_000,
                }
            ],
        }
        sufficiency = technical_analysis.evaluate_technical_evidence_sufficiency(
            chart=chart,
            technical_reports={
                "daily": {
                    "data": {
                        "daily_indicator": {
                            "ma": {},
                            "rsi": {},
                            "macd": {},
                            "kd": {},
                        }
                    }
                }
            },
            requested_horizon="swing",
        )
        gated = technical_analysis.apply_technical_sufficiency_gate(
            {
                "selected_score": 7,
                "selected_summary": "swing 綜合分數 +7，依 daily 證據加權。",
                "selected_confidence": "high",
                "composite_state": "波段偏多（swing 視角）",
                "scores": {"short": 5, "swing": 7},
                "today_state": {
                    "status": "ready",
                    "score": 3,
                    "title": "偏多",
                    "summary": "向上",
                    "confidence": "high",
                },
                "historical_structure": {
                    "status": "ready",
                    "score": 7,
                    "title": "波段偏多",
                    "summary": "向上",
                    "confidence": "high",
                },
                "score_model": {
                    "selected_score": 7,
                    "scores": {"short": 5, "swing": 7},
                    "base_scores": {"short": 4, "swing": 6},
                },
            },
            sufficiency=sufficiency,
        )

        self.assertFalse(sufficiency["decision_usable"])
        self.assertEqual(sufficiency["daily_bar_count"], 1)
        self.assertEqual(sufficiency["required_daily_bar_count"], 60)
        self.assertIsNone(gated["selected_score"])
        self.assertEqual(gated["raw_selected_score"], 7)
        self.assertNotIn("+7", gated["selected_summary"])
        self.assertEqual(gated["composite_state"], "insufficient_evidence")
        self.assertTrue(all(value is None for value in gated["scores"].values()))
        self.assertIsNone(gated["historical_structure"]["score"])
        self.assertIsNone(gated["score_model"]["normalized_decision_score"])

    def test_indicator_snapshot_carries_measurement_lineage_with_volume(self) -> None:
        snapshot = _snapshot_for_timeframe(
            _points([100, 101, 102]),
            timeframe="daily",
            parameters=self.parameters,
            method_catalog=indicator_method_catalog(self.parameters),
            latest_observation_date=date(2026, 1, 3),
        )

        self.assertEqual(snapshot["completed"]["volume_unit"], "shares")
        self.assertEqual(snapshot["completed"]["price_unit"], "TWD")
        self.assertEqual(
            snapshot["completed"]["source_capability"],
            "daily.ohlcv",
        )

    def test_sixty_continuous_daily_bars_allow_swing_score_gate(self) -> None:
        current = date(2026, 5, 4)
        trade_dates: list[date] = []
        for _ in range(60):
            trade_dates.append(current)
            current = next_taiwan_trading_day(current, include_value=False)
        sufficiency = technical_analysis.evaluate_technical_evidence_sufficiency(
            chart={
                "data_quality": "ok",
                "volume_unit": "shares",
                "points": [
                    {"time": trade_date, "close": 100, "volume": 1000}
                    for trade_date in trade_dates
                ],
            },
            technical_reports={
                "daily": {
                    "data": {
                        "daily_indicator": {
                            "ma": {"ma20": 99, "ma60": 95},
                            "rsi": {"rsi14": 55},
                            "macd": {"histogram": 1},
                            "kd": {},
                        }
                    }
                }
            },
            requested_horizon="swing",
        )

        self.assertTrue(sufficiency["decision_usable"])
        self.assertEqual(sufficiency["continuity_status"], "continuous")
        self.assertEqual(sufficiency["available_factor_count"], 3)

    def test_wilder_rsi_and_sma_seeded_ema_have_explicit_warmup(self) -> None:
        closes = [
            44.34,
            44.09,
            44.15,
            43.61,
            44.33,
            44.83,
            45.10,
            45.42,
            45.84,
            46.08,
            45.89,
            46.03,
            45.61,
            46.28,
            46.28,
            46.00,
            46.03,
        ]
        calculated = calculate_canonical_indicator_points(
            _points(closes),
            parameters=self.parameters,
        )

        self.assertIsNone(calculated[13]["rsi"]["rsi14"])
        self.assertAlmostEqual(calculated[14]["rsi"]["rsi14"], 70.4641, places=4)
        self.assertIsNone(calculated[10]["ema"]["ema12"])
        self.assertIsNotNone(calculated[11]["ema"]["ema12"])
        self.assertEqual(calculated[-1]["algorithm_version"], INDICATOR_ALGORITHM_VERSION)
        self.assertEqual(calculated[-1]["price_basis"], "raw_unadjusted")
        self.assertEqual(calculated[-1]["calculation_role"], "backend_authoritative")
        self.assertEqual(calculated[-1]["parameter_contract"]["rsi_period"], 14)
        self.assertEqual(
            calculated[-1]["parameter_contract"]["ma_windows"],
            [5, 20, 60],
        )

    def test_indicator_catalog_discloses_method_parameters_and_warmup(self) -> None:
        methods = indicator_method_catalog(self.parameters)

        self.assertEqual(methods["rsi"]["method"], "wilder_smoothed_gain_loss")
        self.assertEqual(methods["ema_macd"]["method"], "ema_sma_seed")
        self.assertEqual(methods["kd"]["parameters"]["seed"], 50)
        self.assertEqual(methods["kd"]["parameters"]["smooth_period"], 3)
        self.assertEqual(methods["pvo"]["warmup_bars"], 34)

    def test_kdj_j_formula_is_unclamped_and_smoothing_is_configurable(self) -> None:
        points = _points([100, 101, 102, 103, 104, 105, 106, 107, 120, 130, 90, 80])
        smooth3 = calculate_canonical_indicator_points(
            points,
            parameters=get_technical_analysis_parameters(
                persisted_settings={"kd_smooth_period": 3},
            ),
        )[-1]["kd"]
        smooth5_parameters = get_technical_analysis_parameters(
            persisted_settings={"kd_smooth_period": 5},
        )
        smooth5 = calculate_canonical_indicator_points(
            points,
            parameters=smooth5_parameters,
        )[-1]["kd"]

        self.assertNotEqual(smooth3["k9"], smooth5["k9"])
        self.assertNotEqual(smooth3["d9"], smooth5["d9"])
        self.assertAlmostEqual(smooth5["j9"], 3 * smooth5["k9"] - 2 * smooth5["d9"], places=3)
        self.assertEqual(
            indicator_method_catalog(smooth5_parameters)["kd"]["parameters"]["smooth_period"],
            5,
        )

    def test_reference_vector_covers_macd_atr_adx_roc_mfi_bollinger_pvo_and_levels(self) -> None:
        parameters = get_technical_analysis_parameters(
            persisted_settings={
                "macd_fast_period": 2,
                "macd_slow_period": 3,
                "macd_signal_period": 2,
                "pvo_fast_period": 2,
                "pvo_slow_period": 3,
                "pvo_signal_period": 2,
                "atr_period": 3,
                "adx_period": 3,
                "roc_period": 3,
                "mfi_period": 3,
                "donchian_period": 3,
                "bollinger_period": 3,
                "bollinger_std_dev": 2,
                "support_resistance_period": 3,
            },
        )
        points = _points(
            [10, 11, 12, 13, 14, 15],
            volumes=[100, 200, 300, 400, 500, 600],
        )
        calculated = calculate_canonical_indicator_points(
            points,
            parameters=parameters,
        )
        latest = calculated[-1]

        self.assertEqual(latest["ema"], {"ema2": 14.5, "ema3": 14.0})
        self.assertEqual(latest["macd"], {"macd": 0.5, "signal": 0.5, "histogram": 0.0})
        self.assertEqual(latest["atr"]["atr3"], 2.0)
        self.assertEqual(latest["adx"]["plus_di3"], 50.0)
        self.assertEqual(latest["adx"]["minus_di3"], 0.0)
        self.assertEqual(latest["adx"]["adx3"], 100.0)
        self.assertEqual(latest["roc"]["roc3"], 25.0)
        self.assertEqual(latest["mfi"]["mfi3"], 100.0)
        self.assertEqual(latest["donchian"]["upper3"], 16.0)
        self.assertEqual(latest["donchian"]["lower3"], 12.0)
        self.assertAlmostEqual(latest["bollinger"]["middle3"], 14.0, places=4)
        self.assertAlmostEqual(latest["bollinger"]["upper3"], 15.633, places=3)
        self.assertAlmostEqual(latest["bollinger"]["lower3"], 12.367, places=3)
        self.assertEqual(latest["support_resistance"]["support3"], 11.0)
        self.assertEqual(latest["support_resistance"]["resistance3"], 15.0)
        self.assertEqual(latest["pvo"]["pvo"], 10.0)
        self.assertAlmostEqual(latest["pvo"]["signal"], 11.7593, places=4)
        self.assertAlmostEqual(latest["pvo"]["histogram"], -1.7593, places=4)

    def test_divergence_uses_configured_rsi_key(self) -> None:
        parameters = get_technical_analysis_parameters(
            persisted_settings={"rsi_period": 10},
        )
        swings = {
            "pivots": [
                {"type": "low", "price": 100, "pivot_index": 0, "evidence_id": "low-1"},
                {"type": "low", "price": 90, "pivot_index": 1, "evidence_id": "low-2"},
            ]
        }
        result = build_divergence_evidence(
            swings,
            [{"rsi": {"rsi10": 30}}, {"rsi": {"rsi10": 40}}],
            parameters=parameters,
        )

        self.assertEqual(result["divergences"][0]["indicator"], "rsi10")

    def test_recent_capability_coverage_is_not_downgraded_by_old_history(self) -> None:
        points = _points([100 + index for index in range(100)])
        history = {
            "cache_status": "current",
            "coverage_start": points[-40]["time"],
            "coverage_end": points[-1]["time"],
            "results": [],
        }

        full = _corporate_contract_for_points(history, points)
        recent = _corporate_contract_for_points(history, points, lookback_bars=34)

        self.assertEqual(full["coverage_status"], "partial")
        self.assertEqual(recent["coverage_status"], "complete")
        self.assertEqual(recent["relevant_analysis_start"], points[-34]["time"].isoformat())

    def test_current_week_and_month_are_not_mislabeled_completed(self) -> None:
        points = _points([100, 101, 102], start=date(2026, 8, 10))

        weekly = classify_latest_period(points, timeframe="weekly")
        monthly = classify_latest_period(points, timeframe="monthly")
        daily = classify_latest_period(points, timeframe="daily")

        self.assertEqual(weekly["status"], "current_partial")
        self.assertEqual(monthly["status"], "current_partial")
        self.assertEqual(daily["status"], "completed")

    def test_aggregated_report_selects_previous_completed_indicator(self) -> None:
        weekly_points = _points(
            [100 + index for index in range(70)],
            start=date(2025, 4, 14),
        )
        for index, point in enumerate(weekly_points):
            point["time"] = date(2025, 4, 14) + timedelta(weeks=index)
        series = SimpleNamespace(
            bars=[
                SimpleNamespace(
                    start_at=datetime.combine(point["time"], datetime.min.time()),
                    end_at=datetime.combine(point["time"] + timedelta(days=2), datetime.min.time()),
                    open_price=point["open"],
                    high_price=point["high"],
                    low_price=point["low"],
                    close_price=point["close"],
                    volume=SimpleNamespace(value=point["volume"]),
                )
                for point in weekly_points
            ],
            identity=SimpleNamespace(
                series_fingerprint="a" * 64,
                series_revision="b" * 64,
            ),
            analysis_basis=None,
        )
        with (
            patch.object(
                technical_report,
                "TaiwanBarService",
                return_value=SimpleNamespace(read_bars=lambda **_kwargs: series),
            ),
            patch.object(
                technical_report,
                "TaiwanTechnicalService",
                return_value=SimpleNamespace(
                    calculate=lambda *_args, **_kwargs: SimpleNamespace(
                        points=weekly_points, input_quality={"decision_usable": True}, decision_usable=True
                    )
                ),
            ),
        ):
            completed, resolved_chart = technical_report._aggregated_indicator(
                db=object(),
                stock_id="2408",
                timeframe="weekly",
                parameters=self.parameters,
            )

        self.assertEqual(resolved_chart["period"]["status"], "current_partial")
        self.assertEqual(completed["time"], weekly_points[-2]["time"])
        self.assertEqual(
            resolved_chart["current_partial_indicator"]["time"],
            weekly_points[-1]["time"],
        )

    def test_corporate_action_contract_never_claims_unknown_adjustment(self) -> None:
        history = {
            "cache_status": "current",
            "coverage_start": "2026-01-01",
            "coverage_end": "2026-12-31",
            "results": [
                {
                    "event_id": "exd-1",
                    "event_type": "ex_dividend",
                    "start_date": "2026-08-12",
                    "cash_dividend": 3.0,
                    "source_name": "TWSE",
                }
            ],
        }

        contract = build_corporate_action_contract(
            history,
            analysis_start=date(2026, 1, 2),
            analysis_end=date(2026, 8, 12),
        )

        self.assertEqual(contract["coverage_status"], "complete")
        self.assertEqual(contract["price_basis"], "raw_unadjusted")
        self.assertFalse(contract["adjustment_applied"])
        self.assertEqual(contract["affected_dates"], ["2026-08-12"])
        self.assertEqual(contract["checked_through_date"], "2026-12-31")
        self.assertEqual(contract["absence_semantics"], "matching_events_observed")
        self.assertEqual(contract["source_scope"]["providers"], ["TWSE"])

    def test_corporate_action_absence_is_bounded_by_checked_through_date(self) -> None:
        contract = build_corporate_action_contract(
            {
                "cache_status": "current",
                "coverage_start": "2026-01-01",
                "coverage_end": "2026-08-24",
                "sources": ["TWSE", "TPEX"],
                "results": [],
            },
            analysis_start=date(2026, 1, 2),
            analysis_end=date(2026, 8, 28),
        )

        self.assertEqual(contract["coverage_status"], "partial")
        self.assertEqual(contract["checked_through_date"], "2026-08-24")
        self.assertEqual(
            contract["absence_semantics"],
            "unknown_outside_checked_range",
        )
        self.assertEqual(
            contract["source_scope"]["providers"],
            ["TPEX", "TWSE"],
        )

    def test_swing_confirmation_requires_right_hand_observations(self) -> None:
        points = _points([10, 11, 15, 11, 10, 12, 9])

        before_confirmation = build_swing_evidence(points[:4])
        after_confirmation = build_swing_evidence(points[:5])

        self.assertFalse(any(item["pivot_time"] == "2026-01-03" for item in before_confirmation["pivots"]))
        confirmed = next(item for item in after_confirmation["pivots"] if item["pivot_time"] == "2026-01-03")
        self.assertEqual(confirmed["status"], "confirmed")
        self.assertEqual(confirmed["confirmed_at"], "2026-01-05")

    def test_fibonacci_levels_trace_to_confirmed_swing_ids(self) -> None:
        swings = {
            "pivots": [
                {"evidence_id": "low-1", "type": "low", "price": 100.0, "status": "confirmed"},
                {"evidence_id": "high-1", "type": "high", "price": 200.0, "status": "confirmed"},
            ]
        }

        evidence = build_fibonacci_evidence(swings)

        self.assertEqual(evidence["status"], "ready")
        self.assertEqual(evidence["anchor_ids"], ["low-1", "high-1"])
        self.assertEqual(evidence["levels"][0]["price_basis"], "raw_unadjusted")
        self.assertAlmostEqual(
            next(item["price"] for item in evidence["levels"] if item["ratio"] == 0.5),
            150.0,
        )

    def test_same_bar_pierce_and_close_below_is_rejected_attempt(self) -> None:
        points = _points([490, 495, 482.5])
        points[-1].update({"high": 511.0, "low": 480.5, "volume": 1_500})
        canonical = [{}, {}, {"support_resistance": {}, "volume_ma": {"volume_ma20": 1_000}, "pvo": {"pvo": 8.0}}]

        evidence = build_breakout_evidence(
            points,
            canonical,
            corporate_action_contract={"affected_dates": []},
            level=505.0,
        )

        self.assertEqual(evidence["state"], "rejected_attempt")
        self.assertTrue(evidence["wick_rejected"])
        self.assertEqual(evidence["close"], 482.5)

    def test_breakout_confirmation_states_use_declared_thresholds(self) -> None:
        points = _points([490, 510], volumes=[900, 1_300])
        canonical = [
            {},
            {"volume_ma": {"volume_ma20": 1_000}, "pvo": {"pvo": 2.0}},
        ]

        confirmed = build_breakout_evidence(
            points,
            canonical,
            corporate_action_contract={"coverage_status": "complete", "affected_dates": []},
            level=505.0,
            parameters=self.parameters,
        )
        weak = build_breakout_evidence(
            points,
            [canonical[0], {"volume_ma": {"volume_ma20": 1_000}, "pvo": {"pvo": -1.0}}],
            corporate_action_contract={"coverage_status": "complete", "affected_dates": []},
            level=505.0,
            parameters=self.parameters,
        )

        self.assertEqual(confirmed["state"], "confirmed")
        self.assertEqual(weak["state"], "weak_confirmation")
        self.assertEqual(confirmed["parameters"]["volume_ratio_threshold"], 1.2)
        self.assertIsNotNone(confirmed["breakout_event_id"])

    def test_breakout_frozen_level_reaches_retest_failed_and_continuation(self) -> None:
        base_canonical = [
            {},
            {"volume_ma": {"volume_ma20": 1_000}, "pvo": {"pvo": 2.0}},
            {"volume_ma": {"volume_ma20": 1_000}, "pvo": {"pvo": 2.0}},
        ]
        cases = [
            (506.0, 504.0, "retest_held"),
            (500.0, 498.0, "failed"),
            (515.0, 508.0, "continuation"),
        ]

        for close, low, expected in cases:
            with self.subTest(expected=expected):
                points = _points([490, 510, close], volumes=[900, 1_300, 1_100])
                points[-1]["low"] = low
                evidence = build_breakout_evidence(
                    points,
                    base_canonical,
                    corporate_action_contract={"coverage_status": "complete", "affected_dates": []},
                    level=505.0,
                    parameters=self.parameters,
                )

                self.assertEqual(evidence["state"], expected)
                self.assertEqual(evidence["breakout_level"], 505.0)
                self.assertEqual(evidence["breakout_confirmed_at"], "2026-01-02")

    def test_breakout_inside_range_is_reachable(self) -> None:
        evidence = build_breakout_evidence(
            _points([490, 500]),
            [{}, {}],
            corporate_action_contract={"coverage_status": "complete", "affected_dates": []},
            level=505.0,
            parameters=self.parameters,
        )

        self.assertEqual(evidence["state"], "inside_range")

    def test_known_corporate_action_window_suppresses_breakout(self) -> None:
        points = _points([490, 495, 510])
        canonical = [{}, {}, {"support_resistance": {}, "volume_ma": {"volume_ma20": 1_000}, "pvo": {"pvo": 8.0}}]

        evidence = build_breakout_evidence(
            points,
            canonical,
            corporate_action_contract={"affected_dates": ["2026-01-03"]},
            level=505.0,
        )

        self.assertEqual(evidence["state"], "suppressed_corporate_action_window")
        self.assertFalse(evidence["decision_usable"])

    def test_volume_profile_has_ordered_value_area(self) -> None:
        evidence = build_volume_profile(_points([100 + index * 0.5 for index in range(60)]))

        self.assertEqual(evidence["status"], "partial")
        self.assertLessEqual(evidence["val"], evidence["poc"])
        self.assertLessEqual(evidence["poc"], evidence["vah"])
        self.assertEqual(evidence["source_granularity"], "daily_ohlcv")

    def test_anchored_vwap_uses_confirmed_swing_anchor(self) -> None:
        points = _points([100, 105, 110], volumes=[1, 2, 3])
        swings = {
            "pivots": [
                {
                    "evidence_id": "swing:low:1",
                    "type": "low",
                    "price": 99.0,
                    "pivot_time": "2026-01-01",
                    "pivot_index": 0,
                    "status": "confirmed",
                }
            ]
        }

        evidence = build_anchored_vwap(points, swings)

        self.assertEqual(evidence["anchor_evidence_id"], "swing:low:1")
        self.assertAlmostEqual(evidence["value"], (100 * 1 + 105 * 2 + 110 * 3) / 6, places=4)
        self.assertIn("not an official intraday VWAP", evidence["limitations"][0])

    def test_relative_strength_is_excess_price_return_not_rsi(self) -> None:
        stock = _points([100 + index for index in range(70)])
        benchmark = [
            {"time": point["time"], "close": 100 + index * 0.5}
            for index, point in enumerate(stock)
        ]

        evidence = build_relative_strength(stock, benchmark)

        self.assertEqual(evidence["status"], "ready")
        self.assertEqual(evidence["benchmark"], "TAIEX")
        self.assertGreater(evidence["horizons"]["60d"]["excess_return_pct"], 0)
        self.assertIn("not RSI", evidence["limitations"][0])

    def test_relative_strength_includes_aligned_canonical_sector_benchmark(
        self,
    ) -> None:
        stock = _points([100 + index for index in range(70)])
        market = [
            {"time": point["time"], "close": 100 + index * 0.5}
            for index, point in enumerate(stock)
        ]
        sector = [
            {"time": point["time"], "close": 100 + index * 0.75}
            for index, point in enumerate(stock)
        ]

        evidence = build_relative_strength(
            stock,
            market,
            sector_points=sector,
            sector_identity={
                "sector_id": "tw.sector.24",
                "name": "半導體業",
                "identity_status": "canonical",
            },
            sector_metadata={
                "method": "equal_weighted_rebased_canonical_daily_close",
                "member_count": 100,
                "observed_member_count": 98,
                "source": "TaiwanOfficialDailyBarRepository",
            },
        )

        self.assertEqual(evidence["benchmark"], "TAIEX")
        self.assertEqual(evidence["sector"]["status"], "ready")
        self.assertEqual(
            evidence["sector"]["benchmark"],
            "tw.sector.24",
        )
        self.assertEqual(
            evidence["sector"]["horizons"]["60d"]["to_date"],
            evidence["horizons"]["60d"]["to_date"],
        )
        self.assertIsNotNone(
            evidence["sector"]["horizons"]["60d"]["excess_return_pct"]
        )

    def test_structure_v2_is_shadow_only_and_exposes_counter_evidence(self) -> None:
        indicators = {
            "stock_id": "2330",
            "lineage": {"dataset_id": "tw.daily.ohlcv", "series_revision": "completed-fixture"},
            "status": "ready",
            "as_of": "2026-08-12",
            "price_basis": "raw_unadjusted",
            "corporate_action": {"coverage_status": "complete"},
            "warnings": [],
            "timeframes": {
                "daily": {
                    "decision_snapshot": "completed",
                    "decision_usable": True,
                    "period": {"status": "completed"},
                    "completed": {
                        "close": 482.5,
                        "rsi": {"rsi14": 82.0},
                        "macd": {"histogram": -2.0},
                        "pvo": {"pvo": -4.0},
                        "atr": {"atr14": 12.0},
                        "bollinger": {},
                        "support_resistance": {"support20": 470.5, "resistance20": 505.0},
                    },
                }
            },
        }

        result = build_technical_structure_v2(
            indicators=indicators,
            swings={"confirmed_count": 0, "pivots": [], "provisional": []},
            fibonacci={"status": "missing", "levels": []},
            divergence={"divergences": []},
            breakout={"state": "rejected_attempt", "level": 505.0},
            volume_profile={"poc": 490.0, "val": 475.0, "vah": 500.0, "confidence": "low", "source_granularity": "daily_ohlcv"},
            anchored_vwap={"value": None},
            relative_strength={"benchmark": "TAIEX", "horizons": {}, "sector": {"status": "not_available"}},
            parameters=self.parameters,
        )

        self.assertEqual(result["version"], "tw_technical_current_state_v2")
        self.assertEqual(result["symbol"], "2330")
        self.assertEqual(result["market"], "TW")
        self.assertEqual(result["timeframe"], "daily")
        self.assertEqual(result["latest_price"], 482.5)
        self.assertEqual(result["lineage"], indicators["lineage"])
        self.assertEqual(result["mode"], "shadow")
        self.assertFalse(result["active_score_impact"])
        self.assertTrue(result["decision_usable"])
        self.assertEqual(result["levels"]["support"], 470.5)
        self.assertEqual(
            {item["evidence"] for item in result["counter_evidence"]},
            {"negative_macd_histogram", "rsi_overheated", "rejected_attempt"},
        )

    def test_structure_v2_downgrades_incomplete_corporate_action_coverage(self) -> None:
        result = build_technical_structure_v2(
            indicators={
                "status": "partial",
                "as_of": "2026-08-12",
                "price_basis": "raw_unadjusted",
                "corporate_action": {"coverage_status": "partial"},
                "warnings": ["Corporate-action coverage is incomplete."],
                "timeframes": {
                    "daily": {
                        "decision_snapshot": "completed",
                        "period": {"status": "completed"},
                        "completed": {"close": 482.5},
                    }
                },
            },
            swings={"confirmed_count": 0, "pivots": [], "provisional": []},
            fibonacci={"status": "missing", "levels": []},
            divergence={"divergences": []},
            breakout={"state": "rejected_attempt", "level": 502.0},
            volume_profile={},
            anchored_vwap={},
            relative_strength={},
            parameters=self.parameters,
        )

        self.assertEqual(result["status"], "partial")
        self.assertFalse(result["decision_usable"])


if __name__ == "__main__":
    unittest.main()
