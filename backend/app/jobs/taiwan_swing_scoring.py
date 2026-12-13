"""Ordered read-ahead for the existing TW rotation. The scheduler alone writes."""

from datetime import datetime
import logging
import os
from time import perf_counter

from app.jobs.postgres_readers import admitted_release, reader_pool, snapshot_session

logger = logging.getLogger(__name__)


def _read_score(publication, stock_id, basis, cutoff, frozen):
    """One CPU-bound projection. No claims, provider calls, or persistence."""
    from app.research import observation_screening as screening
    from app.research.screening_frozen_settings import parse_frozen_settings

    with snapshot_session(publication) as db:
        policy = parse_frozen_settings(frozen[0], expected_revision=frozen[1]) if frozen else None
        start = perf_counter()
        value = screening.evaluate_observation(db, stock_id=stock_id, basis=basis, cutoff=cutoff,
                                               frozen_policy=policy)
        return value, perf_counter() - start


def ordered_scores(symbols, *, basis, frozen_policy, records, enabled, can_submit, stats):
    """One window of disposable reads. Stop before the owning tick can return."""
    from app.config import settings
    from app.market.trading_calendar import TAIWAN_TZ

    release = admitted_release()
    publication = settings.postgres_publication_id
    # 24 production projections measured 27/52/72/84 per minute at 1/2/4/6.
    # Keep the default at four to leave room for interactive and ingestion IO.
    width = min(settings.taiwan_swing_research_score_workers, os.cpu_count() or 1, len(symbols))
    if not (enabled and width > 1 and release):
        yield from ((symbol, None) for symbol in symbols)
        return
    frozen = ((frozen_policy.model_dump(mode="json"), frozen_policy.revision) if frozen_policy else None)
    pending = {}
    pool = None
    exhausted = False
    try:
        for i, symbol in enumerate(symbols):
            if not exhausted:
                for candidate in symbols[i:i + width]:
                    saved = records[candidate].get("observation_assessment")
                    if candidate in pending or (saved and not saved.get("checkpoint_projection")):
                        continue
                    if not can_submit():
                        exhausted = True
                        break
                    try:
                        if pool is None:
                            pool = reader_pool(release, width)
                            stats.update(read_workers=width, read_submitted=0, read_used=0)
                        pending[candidate] = pool.submit(
                            _read_score, publication, candidate, basis, datetime.now(TAIWAN_TZ), frozen)
                        stats["read_submitted"] += 1
                    except Exception as exc:
                        # No database outcome can be lost. Each consumed stock
                        # still goes through normal evaluation in the owner.
                        stats["reader_unavailable"] = type(exc).__name__
                        logger.warning("Screening reader unavailable: %s", type(exc).__name__)
                        exhausted = True
                        break
            yield symbol, pending.pop(symbol, None)
    finally:
        if pool is not None:
            start = perf_counter()
            pool.shutdown(wait=True, cancel_futures=True)
            stats["read_drain_seconds"] = round(perf_counter() - start, 6)


def consume_score(db, task, *, stock_id, basis, frozen_policy, stats):
    """Discard a superseded read before a no-setup, history or journal decision."""
    from app.market.price_map_snapshot_repository import read_input_revisions, read_price_map_external_revision
    from app.research import observation_screening as screening
    from app.market.technical_parameters import get_technical_analysis_parameters

    try:
        value, seconds = task.result()
    except Exception as exc:
        stats["read_failed"] = stats.get("read_failed", 0) + 1
        stats["reader_error"] = type(exc).__name__
        logger.warning("Screening pre-read failed stock=%s type=%s", stock_id, type(exc).__name__)
        return None
    stats["reader_seconds"] = round(stats.get("reader_seconds", 0) + seconds, 6)
    policy = frozen_policy or screening.read_settings(db)
    if (value.get("stock_id") != stock_id or value.get("basis_date") != str(basis)
            or value.get("settings_revision") != policy.revision
            or value.get("technical_parameter_revision") != get_technical_analysis_parameters().revision
            or value.get("input_revision") != read_input_revisions(db, [stock_id]).get(stock_id, 0)
            or value.get("external_revision") != read_price_map_external_revision()):
        stats["read_changed"] = stats.get("read_changed", 0) + 1
        return None
    stats["read_used"] += 1
    return value
