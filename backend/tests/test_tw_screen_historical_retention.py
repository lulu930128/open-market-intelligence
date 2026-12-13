"""Historical-only TW program output still uses the observation writer."""
import json
import pytest
from sqlalchemy.orm import Session

from app.db.models import JobRun
from app.research import trade_journal as journal
from test_research_retention import database, engine, known_calendar, local, proposal, rejection
from test_tw_screen_reclamation import finish


@pytest.mark.parametrize("relationship", ["private","released_fixed","bound_fixed","canonical_plan","wrong_hash","active"])
def test_historical_only_owner_closure(database, relationship):
    with Session(database) as db, db.begin():
        parent = proposal(db,identifier="screen")
        binding = {"creation_id":parent.creation_id,"evidence_hash":parent.evidence_hash}
        snapshot = {"request":{"nomination_origin":"OMI_SCREEN"},"observation_source":binding,
                    "historical_research":{"reason_codes":["HISTORICAL_ENTRY_SESSION_PASSED"]}}
        if relationship=="wrong_hash":
            snapshot["observation_source"]={**binding,"evidence_hash":"other"}
        item = parent.evidence.items[0].model_copy(update={"snapshot_json":json.dumps(snapshot)})
        child = journal.create_observation(db,symbol=parent.symbol,
            evidence=parent.evidence.model_copy(update={"items":(item,)}),strategy=parent.strategy,
            creation_id="historical-child",now=local(14))
        attempt = rejection(db,parent)
        result = {"observation_source":binding,"status":"historical_research","proposal_refs":[],
                  "historical_refs":[{"creation_id":child.creation_id,"revision_id":child.revision_id}]}
        if relationship in ("bound_fixed","released_fixed"):
            attempt.request_json=json.dumps({**binding,"fixed_selection_reassessment":parent.evidence_hash})
            if relationship=="bound_fixed":
                conn=db.connection()
                basis=parent.evidence.as_of_trade_date.isoformat()
                conn.exec_driver_sql("INSERT INTO tw_fixed_research_session VALUES (?, '{}','p','r','[]')",(basis,))
                conn.exec_driver_sql("""INSERT INTO tw_fixed_research_result
                    (basis,stock_id,position,status,attempts,summary_json) VALUES (?,?,1,'OBSERVED',1,?)""",
                    (basis,parent.symbol,json.dumps({"fixed_plan_bindings":{parent.creation_id:parent.evidence_hash}})))
        if relationship=="canonical_plan":
            plan=proposal(db,"program",identifier="plan")
            result.update(status="nominated",proposal_refs=[{"creation_id":plan.creation_id,"revision_id":plan.revision_id}])
        if relationship=="active":
            rejection(db,child,status="running")
        attempt.result_json=json.dumps(result)
        db.add(JobRun(job_type="unrelated",status="success"))
    finish(database)
    with Session(database) as db:
        expired=relationship in ("private","released_fixed")
        assert bool(journal.expired(db,parent.creation_id)) is expired
        assert bool(journal.expired(db,child.creation_id)) is expired
        assert db.query(JobRun).filter_by(target=parent.creation_id).count() == (0 if expired else 1)
