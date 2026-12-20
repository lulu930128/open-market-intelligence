from __future__ import annotations

import unittest

from app.ai import (
    capability_contract,
    capability_resolution_registry,
    decision_envelope_v4,
    query_plan,
)
from app.ai.schemas import AiAskRequest


TECHNICAL_CAPABILITIES = (
    "technical.indicators",
    "technical.swings",
    "technical.fibonacci",
    "technical.divergence",
    "technical.breakout",
    "technical.volume_profile",
    "technical.anchored_vwap",
    "technical.relative_strength",
    "technical.price_map",
)


class TechnicalCapabilityContractTests(unittest.TestCase):
    def test_technical_capabilities_keep_explicit_market_scopes(self) -> None:
        for capability_id in TECHNICAL_CAPABILITIES:
            with self.subTest(capability_id=capability_id):
                spec = capability_contract.CAPABILITIES[capability_id]
                self.assertEqual(spec.domain, "technical")
                self.assertEqual(spec.slot, "technical")
                if capability_id == "technical.indicators":
                    self.assertEqual(spec.scopes, ("stock", "us_stock", "tw_index"))
                    self.assertEqual(spec.markets, ("TW", "US"))
                elif capability_id in {"technical.breakout", "technical.relative_strength",
                                       "technical.anchored_vwap", "technical.price_map"}:
                    self.assertEqual(spec.scopes, ("stock", "us_stock"))
                    self.assertEqual(spec.markets, ("TW", "US"))
                else:
                    self.assertEqual(spec.scopes, ("stock",))
                    self.assertEqual(spec.markets, ("TW",))
                self.assertEqual(spec.side_effect_policy, "read_only")
                self.assertIn(
                    capability_id,
                    capability_resolution_registry.DERIVED_DEPENDENCIES,
                )

    def test_projection_uses_canonical_compact_paths_without_status_in_payload(self) -> None:
        response = {
            "result": {
                "data": {
                    "compact": {
                        "technical_indicators": {
                            "schema_version": "tw.technical.indicators.v3",
                            "status": "partial",
                            "price_basis": "raw_unadjusted",
                            "methods": {"rsi": {"method": "wilder_smoothed_gain_loss"}},
                            "timeframes": {"daily": {"decision_snapshot": "completed"}},
                            "warnings": ["corporate action coverage partial"],
                            "source_refs": [{"type": "table", "name": "market_daily_price"}],
                        },
                        "technical_advanced": {
                            "breakout": {
                                "algorithm_version": "tw.technical.advanced.v2",
                                "status": "ready",
                                "state": "rejected_attempt",
                                "level": 505.0,
                                "close": 482.5,
                                "price_basis": "raw_unadjusted",
                                "decision_usable": True,
                            }
                        },
                    }
                }
            }
        }
        selection = {
            "required": ["technical.indicators", "technical.breakout"],
            "optional": [],
            "fields": {},
            "limits": {},
        }

        projected, unavailable = capability_contract.project_selected_data(
            response=response,
            selection=selection,
        )

        self.assertEqual(unavailable, [])
        self.assertEqual(
            projected["technical.indicators"]["schema_version"],
            "tw.technical.indicators.v3",
        )
        self.assertEqual(
            projected["technical.indicators"]["timeframes"]["daily"]["decision_snapshot"],
            "completed",
        )
        self.assertEqual(
            projected["technical.breakout"]["state"],
            "rejected_attempt",
        )
        self.assertEqual(projected["technical.breakout"]["close"], 482.5)

    def test_advanced_capabilities_do_not_expand_default_technical_domain(self) -> None:
        self.assertEqual(
            capability_contract.DOMAIN_CAPABILITIES["technical"],
            ("technical.structure",),
        )

    def test_tw_structure_projection_prefers_canonical_v2_with_corporate_actions(self) -> None:
        response = {
            "result": {
                "data": {
                    "compact": {
                        "technical": {"status": "ready", "levels": {}},
                        "technical_advanced": {
                            "structure_v2": {
                                "kind": "tw_technical_current_state_v2",
                                "status": "partial",
                                "decision_usable": False,
                                "as_of": "2026-09-04",
                                "corporate_action": {
                                    "coverage_status": "partial",
                                    "checked_through_date": "2026-09-01",
                                    "relevant_analysis_end": "2026-09-04",
                                },
                                "warnings": [
                                    "Corporate-action coverage is incomplete."
                                ],
                            }
                        },
                    }
                }
            }
        }

        projected, unavailable = capability_contract.project_selected_data(
            response=response,
            selection={
                "required": ["technical.structure"],
                "optional": [],
                "fields": {},
                "limits": {},
            },
        )

        self.assertEqual(unavailable, [])
        structure = projected["technical.structure"]
        self.assertEqual(structure["kind"], "tw_technical_current_state_v2")
        self.assertEqual(structure["status"], "partial")
        self.assertFalse(structure["decision_usable"])
        self.assertEqual(
            structure["corporate_action"]["checked_through_date"],
            "2026-09-01",
        )

    def test_natural_language_routes_to_specific_technical_capability(self) -> None:
        cases = (
            ("2408 RSI 是多少？", "technical.indicators"),
            ("2408 KDJ 現在是多少？", "technical.indicators"),
            ("2408 Fibonacci 位階", "technical.fibonacci"),
            ("2408 是否突破？", "technical.breakout"),
            ("2408 有沒有背離？", "technical.divergence"),
            ("2408 的 POC 成本區", "technical.volume_profile"),
            ("2408 anchored VWAP", "technical.anchored_vwap"),
            ("2408 相對大盤強弱", "technical.relative_strength"),
            ("2408 的 Price Map 價位地圖", "technical.price_map"),
        )
        for question, expected in cases:
            with self.subTest(question=question):
                payload = AiAskRequest(
                    question=question,
                    contract_version="omi.decision.v4",
                    target={"type": "tw_stock", "id": "2408"},
                    mode="data_only",
                    output="evidence_only",
                )
                plan = query_plan.build_query_plan(
                    payload=payload,
                    scope_type="stock",
                    question_intent="general",
                    effective_mode="data_only",
                    target_market="TW",
                )

                self.assertIn(expected, plan.selected_capabilities)
                self.assertEqual(plan.capability_selection_mode, "additive")

    def test_response_budget_summaries_keep_decision_fields_and_bound_large_rows(self) -> None:
        indicator = decision_envelope_v4._brief_capability_summary(
            "technical.indicators",
            {
                "schema_version": "tw.technical.indicators.v3",
                "status": "partial",
                "as_of": "2026-08-12",
                "price_basis": "raw_unadjusted",
                "methods": {"rsi": {"method": "wilder_smoothed_gain_loss"}},
                "timeframes": {
                    "daily": {
                        "decision_snapshot": "completed",
                        "completed": {
                            "close": 482.5,
                            "rsi": {"rsi14": 53.25},
                            "raw_internal_debug": "x" * 10_000,
                        },
                    }
                },
            },
        )
        volume_profile = decision_envelope_v4._brief_capability_summary(
            "technical.volume_profile",
            {
                "status": "partial",
                "volume_unit": "shares",
                "poc": 480.5,
                "val": 455.0,
                "vah": 505.0,
                "bins": [{"index": index, "volume": index * 1000} for index in range(24)],
                "high_volume_nodes": [
                    {"index": index, "mid": 480.0 + index, "volume": 10_000 - index}
                    for index in range(8)
                ],
            },
        )

        self.assertEqual(indicator["projection_level"], "summary")
        self.assertEqual(
            indicator["timeframes"]["daily"]["completed"]["close"],
            482.5,
        )
        self.assertNotIn(
            "raw_internal_debug",
            indicator["timeframes"]["daily"]["completed"],
        )
        self.assertEqual(volume_profile["projection_level"], "summary")
        self.assertEqual(volume_profile["volume_unit"], "shares")
        self.assertEqual(volume_profile["bins_included"], 0)
        self.assertEqual(len(volume_profile["high_volume_nodes"]), 3)

    def test_price_map_projects_from_backend_owner_and_keeps_bounded_summary(self) -> None:
        response = {
            "result": {
                "data": {
                    "compact": {
                        "price_map": {
                            "kind": "tw_stock_price_map",
                            "version": "tw.stock.price_map.v4",
                            "requested_timeframe": "weekly",
                            "structure_timeframe": "weekly",
                            "market": "TW",
                            "stock_id": "2408",
                            "status": "partial",
                            "decision_usable": False,
                            "basis_revision": "basis-1",
                            "reference": {
                                "price": 42.5,
                                "trade_date": "2026-09-04",
                                "freshness_status": "current",
                            },
                            "methodology": {
                                "id": "tw.stock.price_map",
                                "version": "2.0.0",
                            },
                            "zones": [
                                {
                                    "zone_id": f"zone-{index}",
                                    "anchor_price": 42.5 + index,
                                    "lower_bound": 42.0 + index,
                                    "upper_bound": 43.0 + index,
                                    "side": "upside",
                                    "tier_index": index + 1,
                                }
                                for index in range(12)
                            ],
                            "decision_changes": [],
                            "corporate_action": {
                                "coverage_status": "partial",
                                "checked_through_date": "2026-09-01",
                            },
                            "warnings": ["Corporate-action coverage is incomplete."],
                        }
                    }
                }
            }
        }
        selection = {
            "required": ["technical.price_map"],
            "optional": [],
            "fields": {},
            "limits": {},
        }

        projected, unavailable = capability_contract.project_selected_data(
            response=response,
            selection=selection,
        )
        self.assertEqual(unavailable, [])
        self.assertEqual(
            projected["technical.price_map"]["basis_revision"],
            "basis-1",
        )

        brief = decision_envelope_v4._brief_capability_summary(
            "technical.price_map",
            projected["technical.price_map"],
        )
        self.assertEqual(brief["version"], "tw.stock.price_map.v4")
        self.assertEqual(brief["structure_timeframe"], "weekly")
        self.assertEqual(brief["zone_count"], 12)
        self.assertEqual(len(brief["zones"]), 8)
        self.assertEqual(
            brief["corporate_action"]["coverage_status"],
            "partial",
        )

    def test_default_market_selection_uses_screening_not_legacy_sample(self) -> None:
        selection = capability_contract.normalize_selection(
            selection={},
            output="evidence_only",
            realtime_policy="cache_only",
            payload_level="compact",
            scope_type="market",
            target_market="TW",
            question_intent="market_overview",
        )

        self.assertIn("screening.ranking", selection["required"])
        self.assertIn("screening.coverage", selection["required"])
        self.assertNotIn("market.sample_ranking", selection["required"])

    def test_response_budget_keeps_neutral_us_technical_quality(self) -> None:
        indicator = decision_envelope_v4._brief_capability_summary(
            "technical.indicators",
            {
                "schema_version": "omi.research.technical.indicators.v1",
                "market": "US",
                "symbol": "AAPL",
                "status": "partial",
                "as_of": "2026-08-21T16:00:00-04:00",
                "current": {
                    "close": 225.4,
                    "moving_averages": {"ma20": 220.0},
                    "price_vs_ma20_pct": 2.45,
                },
                "quality": {
                    "facts_usable": True,
                    "decision_usable": False,
                    "reason_codes": ["CORPORATE_ACTION_COVERAGE_INCOMPLETE"],
                },
            },
        )
        structure = decision_envelope_v4._brief_capability_summary(
            "technical.structure",
            {
                "schema_version": "omi.research.technical.structure.v1",
                "market": "US",
                "symbol": "AAPL",
                "status": "partial",
                "trend_state": "bullish_stack",
                "metrics": {"price_vs_ma20_pct": 2.45},
                "quality": {"decision_usable": False},
            },
        )

        self.assertEqual(indicator["current"]["moving_averages"]["ma20"], 220.0)
        self.assertFalse(indicator["quality"]["decision_usable"])
        self.assertEqual(structure["trend_state"], "bullish_stack")
        self.assertFalse(structure["quality"]["decision_usable"])


if __name__ == "__main__":
    unittest.main()
