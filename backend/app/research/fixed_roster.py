"""Persistent membership is scheduling input, independent of the screening formula revision."""
from datetime import date, datetime
from pydantic import Field, field_validator
from app.db.models import AppSetting, StockMaster, utc_now
from app.db.write_coordination import run_with_sqlite_write_retry
from app.market.trading_calendar import TAIWAN_TZ
from app.market.tw_universe import list_taiwan_stock_universe
from app.research.trade_proposal import FrozenInput, content_hash
from app.settings.store import get_setting_payload, stage_setting_payload

KEY = "tw_fixed_postclose_research"
DEFAULT_IDS = ("3711", "2327", "2408", "3008", "3037", "8046", "1303")
PRIOR_POLICY = "tw.fixed.prior_policy."
ADOPTION_KEY = "tw_fixed_postclose_adoption"


def retain_previous_policy(db, policy, day):
    """First change of a day preserves the preceding day's policy in the same settings transaction."""
    key = PRIOR_POLICY + day.isoformat()
    if get_setting_payload(key, db=db, fallback_on_error=False) is None:
        stage_setting_payload(db, key, {"revision": policy.revision, "policy": policy.model_dump(mode="json")},
            source="research", description="Pre-change screening policy for missed fixed research sessions.")


def policy_on(db, basis, current):
    import json
    from app.research.screening_frozen_settings import parse_frozen_settings
    record = (db.query(AppSetting.value_json).filter(AppSetting.setting_key.startswith(PRIOR_POLICY),
        AppSetting.setting_key > PRIOR_POLICY + basis.isoformat()).order_by(AppSetting.setting_key).first())
    if record is None:
        return current
    frozen = json.loads(record[0])
    return parse_frozen_settings(frozen["policy"], expected_revision=frozen["revision"])


class FixedStock(FrozenInput):
    stock_id: str = Field(pattern=r"^[0-9]{4}$")
    enabled: bool = Field(default=True, strict=True)


class Roster(FrozenInput):
    stocks: tuple[FixedStock, ...] = Field(default_factory=lambda: tuple(
        FixedStock(stock_id=s) for s in DEFAULT_IDS))

    @field_validator("stocks")
    @classmethod
    def unique(cls, stocks):
        seen = {}
        for stock in stocks:
            if stock.stock_id in seen and seen[stock.stock_id] != stock:
                raise ValueError("CONFLICTING_FIXED_STOCK_ENABLED")
            seen[stock.stock_id] = stock
        return tuple(seen.values())

    @property
    def revision(self):
        return content_hash(self.model_dump(mode="json"))


class RosterUpdate(Roster):
    stocks: tuple[FixedStock, ...]
    expected_revision: str = Field(min_length=64, max_length=64)


def read_timeline(db):
    value = get_setting_payload(KEY, db=db, fallback_on_error=False)
    return value["changes"] if value is not None else []


def roster_on(changes, day: date | None = None):
    for change in reversed(changes):
        if day is None or change["day"] <= day.isoformat():
            return Roster.model_validate(change["roster"])
    return Roster()


def project(db, roster):
    names = dict(db.query(StockMaster.stock_id, StockMaster.stock_name).filter(
        StockMaster.stock_id.in_([s.stock_id for s in roster.stocks])).all()) if roster.stocks else {}
    return {"revision": roster.revision, "stock_names": names, **roster.model_dump(mode="json")}


def save_roster(db, request, *, now: datetime | None = None):
    old = roster_on(read_timeline(db))
    if old.revision != request.expected_revision:
        db.rollback()
        raise ValueError("FIXED_ROSTER_REVISION_CONFLICT")
    roster = Roster(stocks=request.stocks)
    if old == roster:
        db.rollback()
        return project(db, old)
    # Delisted members can still be removed/paused. Validate new membership and reactivation.
    retained = {s.stock_id: s.enabled for s in old.stocks}
    verify = [s.stock_id for s in roster.stocks if s.enabled or s.stock_id not in retained]
    # Venue departure evidence can involve filesystem and historical lineage reads.
    # Take that evidence before write admission; recheck mutable master identity below.
    validated = {s.stock_id: (s.market, s.instrument_type, s.is_active)
                 for s in list_taiwan_stock_universe(db, stock_ids=verify)} if verify else {}
    unknown = sorted(set(verify) - validated.keys())
    if unknown:
        db.rollback()
        raise ValueError("INVALID_ACTIVE_TAIWAN_STOCK:" + ",".join(unknown))

    def persist():
        changes = read_timeline(db)
        if roster_on(changes).revision != request.expected_revision:
            raise ValueError("FIXED_ROSTER_REVISION_CONFLICT")
        if validated:
            rows = db.query(StockMaster.stock_id, StockMaster.market, StockMaster.instrument_type,
                            StockMaster.is_active).filter(StockMaster.stock_id.in_(verify))
            current = {code: (market, kind, active) for code, market, kind, active in rows}
            changed = sorted(code for code in validated if current.get(code) != validated[code])
            if changed:
                raise ValueError("INVALID_ACTIVE_TAIWAN_STOCK:" + ",".join(changed))
        day = (now or utc_now()).astimezone(TAIWAN_TZ).date().isoformat()
        changes = [change for change in changes if change["day"] != day]
        changes.append({"day": day, "roster": roster.model_dump(mode="json")})
        stage_setting_payload(db, KEY, {"changes": changes}, description="Taiwan fixed post-close research membership.")
        db.commit()

    try:
        # One admission and one commit. An uncertain commit is reconciled by GET.
        run_with_sqlite_write_retry(db, persist, reset_session_before_attempt=True,
                                    reserve_writer=True, retry_delays_seconds=())
    except Exception:
        db.rollback()
        raise
    return project(db, roster)
