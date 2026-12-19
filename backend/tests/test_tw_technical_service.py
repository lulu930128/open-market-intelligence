from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.market.tw_bar_aggregation import observed_trade_coverage
from app.market.tw_bar_contracts import (
    TaiwanBarOutwardState,
    TaiwanBarSeriesRead,
    TaiwanHistoryCoverage,
    TaiwanHistoryStatus,
    TaiwanReconciliationStatus,
    TaiwanReleaseStatus,
)
from app.market.tw_bar_identity import build_taiwan_bar_series_identity
from app.market.tw_technical_service import (
    BarSeriesRevisionConflict,
    TaiwanTechnicalService,
    TaiwanTechnicalStatus,
    build_taiwan_technical_capability_contract,
)
from app.market.technical_evidence import calculate_canonical_indicator_points
from app.market_data.contracts import (
    AuthorityClass,
    BarFinalization,
    BarObservation,
    InstrumentKey,
    InstrumentType,
    Market,
    Quantity,
    QuantityUnit,
    SourceLineage,
)


TAIPEI = timezone(timedelta(hours=8))
INSTRUMENT = InstrumentKey(
    market=Market.TW,
    symbol="2330",
    instrument_type=InstrumentType.STOCK,
    venue="TWSE",
)


def _series(*, technical_eligible: bool = True, count: int = 80) -> TaiwanBarSeriesRead:
    start = datetime(2026, 6, 1, tzinfo=TAIPEI)
    bars: list[BarObservation] = []
    states: list[TaiwanBarOutwardState] = []
    for offset in range(count):
        bar_start = start + timedelta(days=offset)
        price = Decimal("100") + Decimal(offset) / Decimal("2")
        bar = BarObservation(
            instrument=INSTRUMENT,
            lineage=SourceLineage(
                provider="twse_openapi",
                source="twse_daily_ohlcv",
                authority=AuthorityClass.EXCHANGE,
                raw_contract_version="twse.daily.v1",
                event_at=bar_start + timedelta(hours=14),
                received_at=bar_start + timedelta(hours=15),
                fetched_at=bar_start + timedelta(hours=15),
                content_hash=f"hash-{offset}",
            ),
            interval="1d",
            start_at=bar_start,
            end_at=bar_start + timedelta(days=1),
            open_price=price,
            high_price=price + Decimal("2"),
            low_price=price - Decimal("1"),
            close_price=price + Decimal("1"),
            volume=Quantity(
                value=Decimal(10_000 + offset * 100),
                unit=QuantityUnit.SHARE,
            ),
            volume_status="observed",
            price_basis="raw",
            turnover_value=Decimal(1_000_000 + offset * 10_000),
            turnover_currency="TWD",
            trade_count=1_000 + offset,
            finalization=BarFinalization.FINAL,
        )
        bars.append(bar)
        states.append(
            TaiwanBarOutwardState(
                start_at=bar_start,
                finalization=BarFinalization.FINAL,
                authority=AuthorityClass.EXCHANGE,
                official=True,
                release_status=TaiwanReleaseStatus.RELEASED,
                reconciliation_status=TaiwanReconciliationStatus.MATCHED,
                persisted=True,
                source_interval="1d",
                technical_eligible=technical_eligible,
            )
        )
    resolved_bars = tuple(bars)
    coverage = observed_trade_coverage(
        resolved_bars,
        trading_policy_version="tw.trading_policy.daily.v1",
    )
    identity = build_taiwan_bar_series_identity(
        instrument=INSTRUMENT,
        requested_interval="1d",
        base_interval="1d",
        bars=resolved_bars,
        coverage=coverage,
        aggregation_version=None,
        state={"technical_eligible": technical_eligible},
    )
    return TaiwanBarSeriesRead(
        instrument=INSTRUMENT,
        requested_interval="1d",
        base_interval="1d",
        derived=False,
        bars=resolved_bars,
        expected_sessions=tuple(bar.start_at.date() for bar in resolved_bars),
        bar_states=tuple(states),
        bucket_coverage=coverage,
        history=TaiwanHistoryCoverage(
            requested_from=resolved_bars[0].start_at,
            requested_to=resolved_bars[-1].end_at,
            available_from=resolved_bars[0].start_at,
            available_to=resolved_bars[-1].end_at,
            requested_session_count=len(resolved_bars),
            covered_session_count=len(resolved_bars),
            history_status=TaiwanHistoryStatus.READY,
            requested_coverage_satisfied=True,
        ),
        identity=identity,
    )


def _series_with_current_partial(
    *,
    close_adjustment: Decimal = Decimal("0"),
) -> TaiwanBarSeriesRead:
    completed = _series()
    previous = completed.bars[-1]
    bar_start = previous.start_at + timedelta(days=1)
    close = previous.close_price + Decimal("2") + close_adjustment
    partial = BarObservation(
        instrument=INSTRUMENT,
        lineage=SourceLineage(
            provider="omi_taiwan_bar_service",
            source="tw.current_session.daily_projection",
            authority=AuthorityClass.DERIVED,
            raw_contract_version="tw.current_session.daily_projection.v1",
            event_at=bar_start + timedelta(hours=13, minutes=30),
            received_at=bar_start + timedelta(hours=13, minutes=31),
            fetched_at=bar_start + timedelta(hours=13, minutes=31),
            content_hash=f"partial-{close}",
        ),
        interval="1d",
        start_at=bar_start,
        end_at=bar_start + timedelta(days=1),
        open_price=previous.close_price,
        high_price=max(previous.close_price, close),
        low_price=min(previous.close_price, close),
        close_price=close,
        volume=None,
        volume_status="missing",
        price_basis="raw",
        turnover_value=None,
        turnover_currency=None,
        trade_count=None,
        finalization=BarFinalization.PROVISIONAL,
    )
    partial_state = TaiwanBarOutwardState(
        start_at=partial.start_at,
        finalization=BarFinalization.PROVISIONAL,
        authority=AuthorityClass.DERIVED,
        official=False,
        release_status=TaiwanReleaseStatus.PENDING_RELEASE,
        reconciliation_status=TaiwanReconciliationStatus.PENDING,
        persisted=False,
        source_interval="1m",
        technical_eligible=False,
    )
    bars = (*completed.bars, partial)
    states = (*completed.bar_states, partial_state)
    coverage = observed_trade_coverage(
        bars,
        trading_policy_version="tw.trading_policy.daily.v1",
    )
    identity = build_taiwan_bar_series_identity(
        instrument=INSTRUMENT,
        requested_interval="1d",
        base_interval="1d",
        bars=bars,
        coverage=coverage,
        aggregation_version=None,
        state={"current_partial": str(close)},
    )
    return completed.model_copy(
        update={
            "bars": bars,
            "bar_states": states,
            "bucket_coverage": coverage,
            "history": completed.history.model_copy(
                update={
                    "requested_to": partial.end_at,
                    "available_to": partial.end_at,
                    "requested_session_count": len(bars),
                    "covered_session_count": len(bars),
                }
            ),
            "identity": identity,
        }
    )


def test_input_recheck_preserves_fingerprint_and_full_quality_in_same_scope():
    from app.market.technical_read_contract import technical_input_fingerprint
    from app.market.tw_bar_service import taiwan_bar_read_scope
    from app.market.tw_daily_day_state import TaiwanDailyDayState, TaiwanDailyState

    series = _series()
    missing = TaiwanDailyDayState(
        instrument=series.instrument, trade_date=series.bars[-1].start_at.date(),
        state=TaiwanDailyState.MISSING_EVIDENCE, market_open=None,
        expected_session=True, blockers=("MISSING_EVIDENCE",),
    )
    series = series.model_copy(update={"day_states": (missing,)})
    service = TaiwanTechnicalService()
    with taiwan_bar_read_scope():
        compact = service.calculate(series, include_day_state_details=False)
        full = service.calculate(series)
    assert full.input_quality["day_states"] == [missing.model_dump(mode="json")]
    assert full.input_quality["day_state_blockers"]
    assert compact.input_quality == {**full.input_quality, "day_states": [], "day_state_blockers": []}
    assert compact.model_copy(update={"input_quality": full.input_quality}) == full
    assert technical_input_fingerprint(series, full) == technical_input_fingerprint(series, compact)


def test_technical_uses_exact_bar_series_identity_and_backend_math() -> None:
    bars = _series()

    result = TaiwanTechnicalService().calculate(
        bars,
        expected_series_revision=bars.identity.series_revision,
    )

    assert result.bar_series_fingerprint == bars.identity.series_fingerprint
    assert result.bar_lineage_digest == bars.identity.lineage_digest
    assert result.bar_state_digest == bars.identity.state_digest
    assert result.bar_series_revision == bars.identity.series_revision
    assert result.status is TaiwanTechnicalStatus.AVAILABLE
    assert result.points[-1]["algorithm_version"] == "tw.technical.indicators.v5"
    assert result.points[-1]["ma"]
    assert result.points[-1]["ema"]
    assert result.points[-1]["rsi"]
    assert result.points[-1]["macd"]
    assert result.points[-1]["kd"]
    assert result.points[-1]["atr"]
    assert result.points[-1]["adx"]
    assert result.points[-1]["bollinger"]
    assert result.points[-1]["donchian"]
    assert result.points[-1]["mfi"]
    assert result.points[-1]["roc"]
    assert result.points[-1]["vwap"] is None
    assert result.warmup["vwap"]["status"] == "unavailable"
    assert result.points[-1]["obv"] is not None


def test_response_limit_does_not_shrink_technical_calculation_window() -> None:
    bars = _series()

    result = TaiwanTechnicalService().calculate(bars, response_limit=8)

    assert result.calculation_bar_count == 80
    assert result.response_point_count == 8
    assert len(result.points) == 8
    assert result.warmup["ma"]["available_bars"] == 80
    assert result.warmup["ma"]["status"] == "ready"
    assert result.points[-1]["ma"]["ma60"] is not None


def test_revision_pin_mismatch_fails_closed() -> None:
    bars = _series()

    with pytest.raises(BarSeriesRevisionConflict) as exc_info:
        TaiwanTechnicalService().calculate(
            bars,
            expected_series_revision="0" * 64,
        )

    assert exc_info.value.current == bars.identity.series_revision


def test_ineligible_bar_state_returns_unavailable_without_local_fallback() -> None:
    result = TaiwanTechnicalService().calculate(_series(technical_eligible=False))

    assert result.status is TaiwanTechnicalStatus.UNAVAILABLE
    assert result.points == ()
    assert "TW_TECHNICAL_BAR_STATE_NOT_ELIGIBLE" in result.limitations


def test_daily_overlay_uses_qualified_seed_and_only_the_target_session():
    combined = _series_with_current_partial()
    seed = _series()
    current = combined.model_copy(update={"bars": combined.bars[-1:], "bar_states": combined.bar_states[-1:]})
    target = current.bars[0].start_at.date()
    from app.market.technical_parameters import get_technical_analysis_parameters
    parameters = get_technical_analysis_parameters(persisted_settings={})
    service = TaiwanTechnicalService()
    options = {"parameters": parameters, "method_ids": frozenset({"rsi", "ma", "obv"})}
    expected = service.calculate(combined, **options).current_partial
    result = service.daily_overlay_observation(seed, current, session_date=target, **options)
    assert result.point == expected.point
    assert result.point["ma"]["ma5"] == pytest.approx(sum(float(b.close_price) for b in combined.bars[-5:]) / 5)
    assert result.point["obv"] is None and not result.decision_usable
    assert service.daily_overlay_observation(seed, current, session_date=target + timedelta(days=1), **options) is None
    assert service.daily_overlay_observation(_series(technical_eligible=False), current, session_date=target, **options) is None
    final_bar = current.bars[0].model_copy(update={"finalization": BarFinalization.FINAL})
    final_state = current.bar_states[0].model_copy(update={"finalization": BarFinalization.FINAL, "missing_evidence_count": 0})
    at_close = current.model_copy(update={"bars": (final_bar,), "bar_states": (final_state,)})
    assert service.daily_overlay_observation(seed, at_close, session_date=target, **options).point == result.point
    incomplete = at_close.model_copy(update={"bar_states": (final_state.model_copy(update={"missing_evidence_count": 1}),)})
    assert service.daily_overlay_observation(seed, incomplete, session_date=target, **options) is None
    regular = final_bar.model_copy(update={
        "derivation_kind": "official_regular_session", "limitations": ("OFFICIAL_FINAL_PENDING",),
        "lineage": final_bar.lineage.model_copy(update={"authority": AuthorityClass.EXCHANGE, "raw_receipt_id": "raw_fetch_result:45"})})
    research = final_state.model_copy(update={"official": True, "persisted": True, "research_eligible": True,
        "source_interval": "1d", "authority": AuthorityClass.EXCHANGE})
    released_regular = current.model_copy(update={"bars": (regular,), "bar_states": (research,)})
    projection = service.daily_overlay_observation(seed, released_regular, session_date=target, **options)
    assert projection.point == result.point and not projection.decision_usable
    for change in ({"research_eligible": False}, {"official": False}, {"persisted": False}):
        unqualified = released_regular.model_copy(update={"bar_states": (research.model_copy(update=change),)})
        assert service.daily_overlay_observation(seed, unqualified, session_date=target, **options) is None


def test_terminal_current_partial_preserves_finalized_decision_points() -> None:
    result = TaiwanTechnicalService().calculate(_series_with_current_partial())

    assert result.status is TaiwanTechnicalStatus.PARTIAL
    assert result.calculation_bar_count == 81
    assert result.decision_bar_count == 80
    assert len(result.points) == 80
    assert result.points[-1]["ma"]["ma60"] is not None
    assert result.current_partial is not None
    assert result.current_partial.decision_usable is False
    assert result.current_partial.price_based_observation_usable is True
    assert result.current_partial.volume_based_observation_usable is False
    assert result.current_partial.point["ma"]["ma60"] is not None
    assert result.current_partial.point["volume_ma"] is None
    assert result.current_partial.point["pvo"] is None
    assert result.current_partial.point["mfi"] is None
    assert result.current_partial.point["obv"] is None
    assert (
        result.current_partial.indicator_applicability["pvo"]
        == "not_applicable_missing_final_volume"
    )


def test_current_partial_changes_observation_not_finalized_decision_revision() -> None:
    first = TaiwanTechnicalService().calculate(
        _series_with_current_partial(close_adjustment=Decimal("0"))
    )
    second = TaiwanTechnicalService().calculate(
        _series_with_current_partial(close_adjustment=Decimal("1"))
    )

    assert first.technical_revision == second.technical_revision
    assert first.current_partial is not None
    assert second.current_partial is not None
    assert (
        first.current_partial.observation_revision
        != second.current_partial.observation_revision
    )


def test_capability_and_parameter_contract_are_backend_owned() -> None:
    contract = build_taiwan_technical_capability_contract()

    assert contract["calculation_owner"] == "TaiwanTechnicalService"
    assert contract["frontend_fallback_allowed"] is False
    assert contract["parameter_contract"]["authority"] == "backend"
    assert contract["indicators"]["ma"]["status"] == "available"
    assert contract["indicators"]["vwap"]["status"] == "available"
    assert contract["indicators"]["vwap"]["non_applicable_intervals"] == [
        "1d",
        "1w",
        "1mo",
    ]
    assert contract["indicators"]["obv"]["status"] == "available"
    assert contract["indicators"]["psar"]["status"] == "pending"


def test_vwap_and_obv_do_not_carry_through_missing_volume() -> None:
    points = [
        {
            "time": datetime(2026, 6, 1, 9, 0, tzinfo=TAIPEI),
            "open": 10,
            "high": 11,
            "low": 9,
            "close": 10,
            "volume": 100,
        },
        {
            "time": datetime(2026, 6, 1, 9, 1, tzinfo=TAIPEI),
            "open": 10,
            "high": 12,
            "low": 10,
            "close": 11,
            "volume": None,
        },
        {
            "time": datetime(2026, 6, 1, 9, 2, tzinfo=TAIPEI),
            "open": 11,
            "high": 13,
            "low": 11,
            "close": 12,
            "volume": 200,
        },
    ]

    calculated = calculate_canonical_indicator_points(points)

    assert calculated[0]["vwap"] == 10.0
    assert calculated[0]["obv"] == 0.0
    assert calculated[1]["vwap"] is None
    assert calculated[1]["obv"] is None
    assert calculated[2]["vwap"] == 12.0
    assert calculated[2]["obv"] == 0.0


def test_canonical_daily_series_does_not_publish_session_vwap() -> None:
    result = TaiwanTechnicalService().calculate(_series())

    assert result.points
    assert all(point["vwap"] is None for point in result.points)
    assert result.warmup["vwap"]["status"] == "unavailable"
    assert "TW_VWAP_NOT_APPLICABLE_FOR_INTERVAL" in result.limitations
    assert result.availability.methods["vwap"].reason_codes == ("TW_VWAP_NOT_APPLICABLE_FOR_INTERVAL",)


def test_recovered_volume_window_does_not_requalify_a_broken_volume_seed():
    series = _series()
    bars = list(series.bars)
    bars[2] = bars[2].model_copy(update={"volume": None, "volume_status": "missing"})
    result = TaiwanTechnicalService().calculate(series.model_copy(update={"bars": tuple(bars)}),
        method_ids=frozenset({"volume_ma", "pvo", "obv"}))
    methods = result.availability.methods
    assert methods["volume_ma"].numeric_status == "available"
    assert "TW_TECHNICAL_WINDOW_VOLUME_MISSING" not in methods["volume_ma"].reason_codes
    for name in ("pvo", "obv"):
        assert methods[name].numeric_status == "available"
        assert not methods[name].research_usable
        assert "TW_TECHNICAL_SEED_VOLUME_MISSING" in methods[name].reason_codes


def test_williams_percent_r_zero_range_has_a_specific_reason():
    series = _series()
    bars = tuple(bar.model_copy(update={k: Decimal("100") for k in
        ("open_price", "high_price", "low_price", "close_price")}) for bar in series.bars)
    result = TaiwanTechnicalService().calculate(series.model_copy(update={"bars": bars}),
                                                method_ids=frozenset({"williams_r"}))
    assert "TW_WILLIAMS_R_ZERO_PRICE_RANGE" in result.availability.methods["williams_r"].reason_codes


def test_intraday_vwap_resets_on_new_taiwan_session() -> None:
    points = [
        {
            "time": datetime(2026, 6, 1, 13, 24, tzinfo=TAIPEI),
            "open": 10,
            "high": 11,
            "low": 9,
            "close": 10,
            "volume": 100,
        },
        {
            "time": datetime(2026, 6, 2, 9, 0, tzinfo=TAIPEI),
            "open": 20,
            "high": 21,
            "low": 19,
            "close": 20,
            "volume": 100,
        },
    ]

    calculated = calculate_canonical_indicator_points(points, interval="1m")

    assert calculated[0]["vwap"] == 10.0
    assert calculated[1]["vwap"] == 20.0


@pytest.mark.parametrize("gap_index,research_usable", [(2, True), (77, False)])
def test_intraday_gap_preserves_observed_prices_and_qualifies_only_its_window(gap_index, research_usable):
    from app.market.tw_bar_contracts import BarBucketCoverageStatus
    original = _series(count=80)
    start = datetime(2026, 6, 1, 9, tzinfo=TAIPEI)
    bars = tuple(bar.model_copy(update={"interval": "1m", "start_at": start + timedelta(minutes=i),
                                        "end_at": start + timedelta(minutes=i + 1)})
                 for i, bar in enumerate(original.bars))
    states = tuple(state.model_copy(update={"start_at": bar.start_at, "source_interval": "1m",
                                            "technical_eligible": i != gap_index})
                   for i, (bar, state) in enumerate(zip(bars, original.bar_states)))
    coverage = list(observed_trade_coverage(bars, trading_policy_version="fixture"))
    coverage[gap_index] = coverage[gap_index].model_copy(update={"status": BarBucketCoverageStatus.MISSING_EVIDENCE})
    series = original.model_copy(update={"base_interval": "1m", "requested_interval": "1m",
        "bars": bars, "bar_states": states, "bucket_coverage": tuple(coverage),
        "history": original.history.model_copy(update={"requested_from": start,
            "requested_to": bars[-1].end_at, "requested_coverage_satisfied": False})})
    result = TaiwanTechnicalService().calculate(series, method_ids=frozenset({"ma","rsi"}))
    prices = [float(bar.close_price) for i, bar in enumerate(bars) if i != gap_index]
    assert result.decision_bar_count == 79
    assert result.points[-1]["ma"]["ma5"] == pytest.approx(sum(prices[-5:]) / 5)
    assert result.availability.methods["ma"].research_usable is research_usable
    assert "TW_TECHNICAL_SEED_GAP" in result.availability.methods["rsi"].reason_codes


@pytest.mark.parametrize("missing", [True, False])
def test_session_vwap_needs_evidence_before_first_trade(missing):
    from app.market.tw_bar_contracts import BarBucketCoverageStatus

    original = _series(count=80)
    opening = datetime(2026, 6, 1, 9, tzinfo=TAIPEI)
    minutes = tuple(bar.model_copy(update={
        "interval": "1m", "start_at": opening + timedelta(minutes=i),
        "end_at": opening + timedelta(minutes=i + 1),
    }) for i, bar in enumerate(original.bars))
    states = tuple(state.model_copy(update={"start_at": bar.start_at, "source_interval": "1m"})
                   for state, bar in zip(original.bar_states, minutes, strict=True))
    coverage = list(observed_trade_coverage(minutes, trading_policy_version="fixture"))
    coverage[0] = type(coverage[0]).model_validate({
        **coverage[0].model_dump(), "source_observation_count": 0 if missing else 2,
        "status": BarBucketCoverageStatus.MISSING_EVIDENCE if missing else BarBucketCoverageStatus.VERIFIED_NO_TRADE,
        "evidence_refs": () if missing else ("quote:opening", "quote:before-first-print"),
        "reason_code": "MISSING_EVIDENCE" if missing else "VERIFIED_NO_TRADE",
        "qualification_method": None if missing else "same_scope_cumulative_unchanged",
        "verified_by": None if missing else "fixture",
    })
    series = original.model_copy(update={
        "base_interval": "1m", "requested_interval": "1m", "bars": minutes[1:],
        "bar_states": states[1:], "bucket_coverage": tuple(coverage),
        "history": original.history.model_copy(update={
            "requested_from": opening, "requested_to": minutes[-1].end_at,
            "requested_coverage_satisfied": not missing,
        }),
    })
    result = TaiwanTechnicalService().calculate(series, method_ids=frozenset({"vwap", "ma"}))
    vwap = result.availability.methods["vwap"]
    assert result.points[-1]["vwap"] is not None
    assert vwap.research_usable == (not missing)
    assert ("TW_TECHNICAL_SEED_GAP" in vwap.reason_codes) == missing
    assert result.availability.methods["ma"].research_usable


def test_short_history_is_observable_but_not_decision_usable() -> None:
    series = _series()
    short = series.model_copy(update={"bars": series.bars[:15], "bar_states": series.bar_states[:15]})
    result = TaiwanTechnicalService().calculate(short)
    assert result.points
    assert not result.decision_usable
    assert result.input_quality["available_bars"] == 15
    assert "TW_TECHNICAL_INSUFFICIENT_BARS" in result.input_quality["reason_codes"]


def test_recent_gap_blocks_even_when_indicator_warmup_is_complete() -> None:
    series = _series()
    # July 15 is a trading day inside the latest 60-bar dependency window.
    gapped = series.model_copy(update={
        "bars": series.bars[:44] + series.bars[45:],
        "bar_states": series.bar_states[:44] + series.bar_states[45:],
    })
    result = TaiwanTechnicalService().calculate(gapped)
    assert result.warmup["ma"]["status"] == "ready"
    assert result.input_quality["missing_trading_day_count"] == 1
    assert not result.decision_usable
    assert "TW_TECHNICAL_DECISION_WINDOW_GAP" in result.input_quality["reason_codes"]


def test_early_gap_is_history_warning_outside_current_decision_window() -> None:
    series = _series(count=400)
    gapped = series.model_copy(update={
        "bars": series.bars[:9] + series.bars[11:],
        "bar_states": series.bar_states[:9] + series.bar_states[11:],
        "history": series.history.model_copy(update={"requested_coverage_satisfied": False}),
    })
    recursive = TaiwanTechnicalService().calculate(gapped)
    assert not recursive.decision_usable
    assert "TW_TECHNICAL_SEED_GAP" in recursive.input_quality["reason_codes"]
    result = TaiwanTechnicalService().calculate(gapped, method_ids=frozenset({"ma"}))
    assert result.decision_usable
    assert result.input_quality["status"] == "ready"
    assert result.input_quality["decision_window"]["available_bars"] == 60
    assert result.input_quality["decision_window"]["missing_trading_day_count"] == 0
    assert result.input_quality["history_coverage"]["missing_trading_day_count"] == 2
    assert result.input_quality["history_coverage"]["status"] == "partial"
    assert "TW_TECHNICAL_HISTORY_GAP_OUTSIDE_DECISION_WINDOW" in result.warnings


def _period_series(interval: str, count: int = 80) -> TaiwanBarSeriesRead:
    series = _series(count=count)
    bars, states = [], []
    for index, (bar, state) in enumerate(zip(series.bars, series.bar_states)):
        if interval == "1w":
            start = datetime(2020, 1, 6, tzinfo=TAIPEI) + timedelta(weeks=index)
            end = start + timedelta(days=4, hours=13, minutes=30)
        else:
            year, month = divmod(2020 * 12 + index, 12)
            start = datetime(year, month + 1, 1, tzinfo=TAIPEI)
            end = (start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        bars.append(bar.model_copy(update={"interval": interval, "start_at": start, "end_at": end}))
        states.append(state.model_copy(update={"start_at": start, "component_missing_trading_day_count": 0}))
    return series.model_copy(update={
        "requested_interval": interval, "derived": True,
        "bars": tuple(bars), "bar_states": tuple(states),
        "expected_sessions": tuple(
            (bars[0].start_at + timedelta(days=offset)).date()
            for offset in range((bars[-1].end_at - bars[0].start_at).days + 1)
            if (bars[0].start_at + timedelta(days=offset)).weekday() < 5
        ),
        "history": series.history.model_copy(update={"requested_coverage_satisfied": False}),
    })


@pytest.mark.parametrize("interval,count", [("1w", 179), ("1mo", 119)])
def test_period_history_shortfall_does_not_block_completed_warmup(interval, count) -> None:
    result = TaiwanTechnicalService().calculate(_period_series(interval, count))
    assert result.decision_usable
    assert result.input_quality["decision_window"]["continuous"]
    assert result.input_quality["history_coverage"]["requested_complete"] is False
    assert "TW_TECHNICAL_HISTORY_INCOMPLETE" in result.warnings


@pytest.mark.parametrize("interval", ["1w", "1mo"])
@pytest.mark.parametrize("offset,usable", [(5, True), (-5, False)])
def test_period_component_gap_qualifies_only_recent_window(interval, offset, usable) -> None:
    series = _period_series(interval)
    states = list(series.bar_states)
    states[offset] = states[offset].model_copy(update={"component_missing_trading_day_count": 1})
    gapped = series.model_copy(update={"bar_states": tuple(states)})
    assert not TaiwanTechnicalService().calculate(gapped).decision_usable
    result = TaiwanTechnicalService().calculate(gapped, method_ids=frozenset({"ma"}))
    assert result.decision_usable is usable
    assert result.input_quality["history_coverage"]["missing_trading_day_count"] == 1
    if not usable:
        assert "TW_TECHNICAL_DECISION_WINDOW_GAP" in result.input_quality["reason_codes"]


@pytest.mark.parametrize("interval", ["1w", "1mo"])
def test_missing_whole_period_inside_window_blocks(interval) -> None:
    series = _period_series(interval)
    result = TaiwanTechnicalService().calculate(series.model_copy(update={
        "bars": series.bars[:40] + series.bars[41:],
        "bar_states": series.bar_states[:40] + series.bar_states[41:],
    }))
    assert not result.decision_usable
    assert "TW_TECHNICAL_DECISION_WINDOW_GAP" in result.input_quality["reason_codes"]


@pytest.mark.parametrize("interval", ["1w", "1mo"])
def test_current_period_does_not_complete_decision_warmup(interval) -> None:
    series = _period_series(interval, 60)
    last = series.bars[-1]
    partial = last.model_copy(update={"end_at": last.start_at + timedelta(days=1, hours=13)})
    result = TaiwanTechnicalService().calculate(series.model_copy(update={"bars": (*series.bars[:-1], partial)}))
    assert result.decision_bar_count == 59
    assert not result.decision_usable
    assert "TW_TECHNICAL_INSUFFICIENT_BARS" in result.input_quality["reason_codes"]


@pytest.mark.parametrize("interval", ["1w", "1mo"])
def test_unknown_recent_period_component_coverage_fails_closed(interval) -> None:
    series = _period_series(interval)
    state = series.bar_states[-3].model_copy(update={"component_missing_trading_day_count": None})
    result = TaiwanTechnicalService().calculate(series.model_copy(update={
        "bar_states": (*series.bar_states[:-3], state, *series.bar_states[-2:]),
    }))
    assert not result.decision_usable
    assert "TW_TECHNICAL_COMPONENT_COVERAGE_UNKNOWN" in result.input_quality["reason_codes"]


def test_recent_bar_order_is_blocking_even_with_enough_history() -> None:
    series = _series()
    bars = (*series.bars[:-3], series.bars[-2], series.bars[-3], series.bars[-1])
    result = TaiwanTechnicalService().calculate(series.model_copy(update={"bars": bars}))
    assert not result.decision_usable
    assert "TW_TECHNICAL_BAR_ORDER_INVALID" in result.input_quality["reason_codes"]


@pytest.mark.parametrize("interval", ["1w", "1mo"])
def test_partial_period_changes_observation_not_completed_structures_or_revision(interval) -> None:
    series = _period_series(interval)
    last = series.bars[-1]
    partial = last.model_copy(update={"end_at": last.start_at + timedelta(days=1, hours=13)})
    first = TaiwanTechnicalService().calculate(series.model_copy(update={"bars": (*series.bars[:-1], partial)}))
    changed = partial.model_copy(update={"close_price": partial.close_price + Decimal("2")})
    second = TaiwanTechnicalService().calculate(series.model_copy(update={"bars": (*series.bars[:-1], changed)}))
    assert first.decision_bar_count == 79
    assert first.decision_usable and second.decision_usable
    assert first.technical_revision == second.technical_revision
    assert first.structures == second.structures
    assert first.signals == second.signals
    assert first.points[-1]["close"] != second.points[-1]["close"]


def test_request_memo_detaches_indicator_points_and_quality_without_changing_types():
    from app.market.tw_bar_service import taiwan_bar_read_scope

    series = _series()
    service = TaiwanTechnicalService()
    original = service.calculate(series)
    with taiwan_bar_read_scope():
        first = service.calculate(series)
        assert first == original
        first.points[-1].clear()
        first.input_quality.clear()
        assert service.calculate(series) == original
