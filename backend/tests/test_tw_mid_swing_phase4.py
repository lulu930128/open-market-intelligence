"""WP6-WP9: isolated real owners, no formal DB or external transport."""
from datetime import date, timedelta
import json
from threading import Event, Thread, current_thread
from unittest.mock import Mock

import pytest
from sqlalchemy.orm import Session

from app.db.models import JobRun
from app.jobs import service as jobs, scheduler, taiwan_historical_input_repair as repair
from app.jobs import tw_technical_input_readiness as readiness
from r1d_test_support import isolated_job_lifecycle, offline_asyncio  # noqa: F401
from test_job_cooperative_quiescence import database, wait_idle  # noqa: F401
from test_taiwan_mid_swing_scheduler import harness, valid_result
from test_tw_mid_swing_phase3 import make_job, ORIGINAL_PREPARE, ORIGINAL_SCORE, GAP, observation, install_unprepared_cheap
from test_taiwan_historical_input_repair import quality
from test_tw_price_map_screening import sessions, NOW


@pytest.mark.parametrize('branch', ['symbol', 'batch'])
def test_real_admission_closed_preserves_same_basis_same_job(harness, database, monkeypatch, branch):
    harness.score.return_value = dict(GAP)
    factory = lambda: Session(database)
    monkeypatch.setattr(scheduler, 'SessionLocal', factory)
    monkeypatch.setattr(scheduler, '_taiwan_swing_source_versions', lambda basis, ids, **kw: {s: 'v1' for s in ids})
    with factory() as db:
        job_id = make_job(db, '2330', screening_basis=harness.now.date()).id
    if branch == 'batch':
        harness.repair.return_value = {'pending': True, 'job_id': job_id}
        harness.run()
        harness.now += timedelta(minutes=5)
    else:
        monkeypatch.setattr(repair, 'read_due_mid_swing_history_repairs', lambda *a, **kw: {'stock_ids': [], 'examined': 0, 'after_stock': ''})
    monkeypatch.setattr(repair, 'prepare_taiwan_mid_swing_history', ORIGINAL_PREPARE)
    closed = {'once': True}
    def read(*a, **kw):
        value = quality(['2026-08-20'])
        value['repair_scope'] = 'screening_daily'
        if closed['once']:
            closed['once'] = False
            jobs.begin_job_drain()  # Real exception originates inside prepare/admission.
        return value
    monkeypatch.setattr(readiness, 'read_taiwan_historical_repair_input', read)
    def completed_step(db, jid):
        assert jid == job_id
        return {**json.loads(db.get(JobRun, jid).result_json), "next_action": "REVIEW_CANONICAL_BLOCKERS"}
    monkeypatch.setattr(repair, 'repair_taiwan_historical_input_job_step', completed_step)
    harness.run()
    row = harness.read()['deferred']['2330']
    assert row['reason'].startswith('JobAdmissionClosed:')
    assert row['research_attempts'] == 0 and scheduler._taiwan_swing_pending(row)
    checkpoint = harness.path().read_bytes()
    harness.now += timedelta(minutes=5)
    result = harness.run()  # Closed lifecycle must not retry prepare/IO.
    assert result['reason'] == 'JOB_ADMISSION_CLOSED'
    assert harness.path().read_bytes() == checkpoint
    monkeypatch.setattr(jobs, '_admission_closed', False)  # Fixture simulates successor lifecycle.
    harness.now += timedelta(minutes=5)
    harness.run()  # Reloads exact durable checkpoint; same v1, same basis.
    wait_idle()
    row = harness.read()['deferred']['2330']
    assert row['reason'] == 'MID_SWING_HISTORY_REPAIR_PENDING' and row['research_attempts'] == 0
    assert row['repair']['job_id'] == job_id
    with factory() as db:
        assert db.query(JobRun).count() == 1


def test_legacy_admission_error_requeues_unfinished_independent_of_research_attempts(harness, monkeypatch):
    harness.score.return_value = dict(GAP)
    harness.symbols = ['2330', '2331', '2332', '2333']
    harness.repair.return_value = {'pending': True, 'job_id': 17}
    harness.run()
    state = harness.read()
    for symbol, row in state['deferred'].items():
        row.update(reason='JobAdmissionClosed:JOB_ADMISSION_CLOSED: new process lifecycle required',
                   detail_pending=False, operation_pending=False, retryable=False, next_check_at=None)
    state['deferred']['2332']['reason'] = 'RuntimeError:terminal'
    state['deferred']['2333']['research_attempts'] = 2
    harness.path().write_text(json.dumps(state), encoding='utf-8')
    harness.now += timedelta(minutes=5)
    harness.run()
    assert harness.repair.call_count == 7
    assert {c.kwargs['stock_id'] for c in harness.repair.call_args_list[4:]} == {'2330', '2331', '2333'}
    assert harness.read()['deferred']['2333']['research_attempts'] == 2
    assert harness.read()['deferred']['2330']['research_attempts'] == 0
    assert not scheduler._taiwan_swing_pending({'reason': 'RuntimeError:terminal', 'research_attempts': 0})
    assert not scheduler._taiwan_swing_pending({**row, 'research_attempts': 2})


def test_recovered_lifecycle_prefilter_exclusion_consumes_admission_wait(harness, monkeypatch):
    harness.score.return_value = dict(GAP)
    from types import SimpleNamespace
    from app.market import tw_swing_prefilter as prefilter
    from app.market.tw_swing_screening import SwingReason
    harness.repair.return_value = {'pending': True, 'job_id': 17}
    harness.run()
    state = harness.read()
    state['deferred']['2330'].update(reason='JobAdmissionClosed:JOB_ADMISSION_CLOSED: new process lifecycle required',
        detail_pending=False, operation_pending=False, retryable=False, next_check_at=None)
    harness.path().write_text(json.dumps(state), encoding='utf-8')
    def excluded(db, **kw):
        row = SimpleNamespace(stock_id='2330', market='TWSE', daily_usable=True, status='excluded',
            reason_codes=(SwingReason.LIQUIDITY_BELOW_MINIMUM,), allowed_directions=(),
            reference_close=100, turnover_twd=0, receipt_cutoff_verified=True)
        return SimpleNamespace(checkpoint=SimpleNamespace(rows=[row], model_dump=lambda **kw: {}), top_stock_ids=())
    monkeypatch.setattr(prefilter, 'build_tw_swing_discovery_snapshot', excluded)
    harness.now += timedelta(minutes=5)
    harness.run()
    row = harness.read()['deferred']['2330']
    assert not row.get('lifecycle_pending') and not scheduler._taiwan_swing_pending(row)
    assert row['next_action'] != 'WAIT_JOB_ADMISSION_OPEN' and row['research_attempts'] == 0
    assert harness.repair.call_count == 1 and not harness.discover.called


def repaired_daily_job(db, symbol, basis):
    job = jobs.create_job(db, job_type=repair.JOB_TYPE, target=f"{symbol}:daily:fixture",
        request={"stock_id": symbol, "basis": str(basis), "repair_scope": "screening_daily"})
    jobs.complete_job(db, job.id, result={"status": "repaired", "next_action": "WAIT_ORIGINAL_PRICE_MAP_PRODUCER"})
    return job.id


def seed_handoff(harness, sessions, *, job_basis=None):
    harness.symbols = ['2330', '2331']
    harness.repair.return_value = {'pending': True, 'job_id': 17}
    with pytest.MonkeyPatch.context() as initial:
        initial.setattr(harness.score, 'return_value', {'decision_usable': False, 'missing': ['DAILY_HISTORY_GAP']})
        harness.run()
    with sessions() as db:
        jid = repaired_daily_job(db, '2330', job_basis or harness.now.date())
    state = harness.read()
    state['cursor'], state['recheck_cursor'] = len(harness.symbols), 1
    state['deferred']['2330']['repair'] = {'pending': True, 'job_id': jid}
    state['deferred']['2330']['next_check_at'] = (harness.now + timedelta(hours=6)).isoformat()
    state['deferred']['2331'].update(reason='RESEARCH_SAMPLE_ONLY', operation_pending=False, detail_pending=True)
    harness.path().write_text(json.dumps(state), encoding='utf-8')
    harness.now += timedelta(minutes=5)
    return jid


@pytest.mark.parametrize('interruption', ['deadline', 'discovery'])
def test_handoff_consumed_only_after_observation_result(harness, sessions, monkeypatch, interruption):
    jid = seed_handoff(harness, sessions)
    monkeypatch.setattr(scheduler, 'SessionLocal', sessions)
    install_unprepared_cheap(harness, monkeypatch)
    harness.repair.return_value = {'status': 'ready', 'pending': False}
    timer = {'value': 0}
    monkeypatch.setattr('time.monotonic', lambda: timer['value'])
    assessment = harness.score.return_value
    once = {'value': True}
    def score(*args, **kwargs):
        if interruption == 'deadline' and once['value']:
            once['value'] = False
            timer['value'] = 61
        return dict(assessment)
    harness.score.side_effect = score
    failures = {'remaining': interruption == 'discovery'}
    def discover(db, request):
        if request.stock_ids == ('2330',) and failures['remaining']:
            failures['remaining'] = False
            raise TimeoutError('interrupted before domain result')
        return valid_result(request.stock_ids[0], no_setup=True)
    harness.discover.side_effect = discover
    harness.run()
    row = harness.read()['deferred']['2330']
    # Scoring finished the current stock, even if there is no time for another.
    # Only discovery failing before its domain result leaves the handoff pending.
    assert row['repair_handoff']['status'] == ('completed' if interruption == 'deadline' else 'pending')
    assert row['repair_handoff']['job_id'] == jid
    assert not harness.publications
    harness.now += timedelta(minutes=5)
    timer['value'] = 0
    harness.run()
    row = harness.read()['deferred']['2330']
    assert row['repair_handoff']['status'] == 'completed'
    assert row['research_attempts'] == (2 if interruption == 'discovery' else 1)
    assert all(call.kwargs['budget']['remaining_calls'] == 0 for call in harness.repair.call_args_list[2:] if call.kwargs['stock_id'] == '2330')


def test_old_basis_repaired_handoff_cannot_complete_todays_obligation(harness, sessions, monkeypatch):
    old_basis = harness.now.date() - timedelta(days=1)
    jid = seed_handoff(harness, sessions, job_basis=old_basis)
    monkeypatch.setattr(scheduler, 'SessionLocal', sessions)
    install_unprepared_cheap(harness, monkeypatch)
    budgets = []
    def prepare(db, **kw):
        if kw['stock_id'] == '2330':
            budgets.append(kw['budget']['remaining_calls'])
            assert kw['basis'] == harness.now.date()
            return {'status': 'budget_deferred', 'pending': True, 'job_id': jid, 'canonical_read_observed': True}
        return {'status': 'ready', 'pending': False}
    harness.repair.side_effect = prepare
    harness.run()
    row = harness.read()['deferred']['2330']
    assert not row.get('repair_handoff') and row['research_attempts'] == 0
    assert harness.read()['deferred']['2331']['detail_outcome'] == 'valid_no_setup'
    assert not budgets
    with sessions() as db:
        assert repair.read_mid_swing_repaired_handoff(db, records={'2330': row}, basis=old_basis)['job_id'] == jid


def test_rollover_unfinished_repaired_job_gets_detail_before_cold_primary_tail(harness, sessions, monkeypatch):
    """Rollover's UNFINISHED_BATCH must not hide the completed JobRun wakeup."""
    jid = seed_handoff(harness, sessions)
    state = harness.read()
    cold = [str(8000 + index) for index in range(60)]
    state['universe_stock_ids'] = [*cold, '2330']
    state['cursor'] = state['recheck_cursor'] = state['detail_cursor'] = 0
    state['deferred'] = {symbol: dict(reason='UNFINISHED_BATCH', research_attempts=0,
        detail_pending=True, next_check_at=harness.now.isoformat()) for symbol in cold}
    state['deferred']['2330'] = dict(reason='UNFINISHED_BATCH', research_attempts=0,
        research_evaluated=False, detail_pending=True,
        next_check_at=(harness.now + timedelta(hours=6)).isoformat(),
        repair={'pending': True, 'job_id': jid},
        prior_basis={'basis_trade_date': str(harness.now.date() - timedelta(days=1)),
                     'reason': 'MID_SWING_HISTORY_REPAIR_PENDING'})
    harness.path().write_text(json.dumps(state), encoding='utf-8')
    monkeypatch.setattr(scheduler, 'SessionLocal', sessions)
    ready_score = harness.score.return_value
    harness.score.side_effect = lambda *a, **kw: (ready_score if kw['stock_id'] == '2330'
        else {'decision_usable': False, 'missing': ['DAILY_HISTORY_GAP']})
    budgets = []
    def prepare(db, **kw):
        if kw['stock_id'] != '2330':
            return {'status': 'active', 'pending': True, 'submitted': False}
        budgets.append(kw['budget']['remaining_calls'])
        return ORIGINAL_PREPARE(db, **kw)
    harness.repair.side_effect = prepare
    harness.discover.side_effect = lambda db, request: valid_result(request.stock_ids[0], no_setup=True)
    result = harness.run()
    row = harness.read()['deferred']['2330']
    assert budgets == []  # Already-qualified daily evidence needs no external acquisition.
    assert row['repair_handoff'] == dict(row['repair_handoff'], job_id=jid, status='completed')
    assert row['detail_outcome'] == 'valid_no_setup' and row['research_attempts'] == 1
    assert not harness.publications  # Daily observation does not publish Price Maps.
    counts = result['performance']['stage_counts']
    assert counts['history_pending'] > 0
    assert counts['required_snapshots'] == 0
    assert counts['research_started'] == counts['research_completed'] == 1
    with sessions() as db:
        assert db.query(JobRun).count() == 1


@pytest.mark.parametrize('guard', ['evaluated', 'attempt_limit', 'blocked', 'handoff_consumed'])
def test_rollover_handoff_retains_research_and_blocker_guards(sessions, guard):
    with sessions() as db:
        jid = make_job(db, '2330', domain='repaired', action='WAIT_ORIGINAL_PRICE_MAP_PRODUCER').id
        item = dict(reason='UNFINISHED_BATCH', detail_pending=True, research_attempts=0,
                    research_evaluated=False, repair={'pending': True, 'job_id': jid})
        if guard == 'evaluated':
            item['research_evaluated'] = True
        elif guard == 'attempt_limit':
            item['research_attempts'] = 2
        elif guard == 'blocked':
            item['reason'] = 'MID_SWING_INPUT_BLOCKED'
        else:
            item['repair_handoff'] = {'job_id': jid, 'status': 'completed'}
        assert repair.read_mid_swing_repaired_handoff(db, records={'2330': item}) is None


def test_mid_scope_due_and_prepare_summary_follow_actual_job(sessions, monkeypatch):
    with sessions() as db:
        mid = make_job(db, '2330')
        daily = make_job(db, '2330', domain='repaired', action='WAIT_ORIGINAL_PRICE_MAP_PRODUCER')
        req = json.loads(daily.request_json)
        req.update(repair_scope='daily', dates={'2026-09-01': ['daily_backfill']})
        daily.request_json = json.dumps(req)
        db.commit()
        probe = repair.read_due_mid_swing_history_repairs(db, stock_ids=['2330'], now=NOW)
        assert probe['stock_ids'] == ['2330']
        value = quality(['2026-08-20']); value['repair_scope'] = 'mid_swing'
        monkeypatch.setattr(readiness, 'read_taiwan_historical_repair_input', lambda *a, **kw: value)
        submitted = Mock()
        monkeypatch.setattr(jobs, 'submit_job_task', submitted)
        result = ORIGINAL_PREPARE(db, stock_id='2330', basis=date(2026, 9, 11), input_revision=1, now=NOW,
            budget={'remaining_calls': 2, 'deadline': float('inf')}, persist=lambda: None)
        assert result['job_id'] == result['latest_job']['job_id'] == mid.id
        assert submitted.call_count == 1 and submitted.call_args.args[1] == mid.id
        assert db.query(JobRun).count() == 2 and db.get(JobRun, daily.id).status == 'success'


@pytest.mark.parametrize('competitor', ['fresh', 'callback'])
def test_selected_history_reserves_slot_against_competing_admission(database, monkeypatch, competitor):
    selected, release = Event(), Event()
    visited, errors = [], []
    with Session(database) as db:
        a = jobs.create_job(db, job_type=repair.JOB_TYPE, target='A').id
        jobs._persist_job_pause(a, repair.run_taiwan_historical_input_repair_job, (), 'default', {'safe_point': 'not_started'})
        if competitor == 'callback':
            b = jobs.create_job(db, job_type=repair.JOB_TYPE, target='B').id
            jobs._persist_job_pause(b, repair.run_taiwan_historical_input_repair_job, (), 'default', {'safe_point': 'not_started'})
    validate = jobs.validate
    def barrier(descriptor):
        if current_thread().name == 'selected-history' and not selected.is_set():
            selected.set()
            assert release.wait(10)
        return validate(descriptor)
    monkeypatch.setattr(jobs, 'validate', barrier)
    monkeypatch.setattr(repair, 'repair_taiwan_historical_input_job_step', lambda db, jid: visited.append(jid) or {'status': 'partial'})
    def resume():
        try:
            jobs._resume_ready_tasks()
        except BaseException as error:
            errors.append(error)
    thread = Thread(target=resume, name='selected-history')
    thread.start()
    try:
        assert selected.wait(5)
        if competitor == 'fresh':
            with Session(database) as db:
                b = jobs.enqueue_job(db, job_type=repair.JOB_TYPE, target='B', task=repair.run_taiwan_historical_input_repair_job)[0].id
        else:
            jobs._resume_ready_tasks()  # Another genuine completion callback's pass.
    finally:
        release.set(); thread.join(10); wait_idle(timeout=20)
    assert not errors and not thread.is_alive()
    assert visited == [a, b], 'Selected older continuation must retain history slot before validation/submit'
    assert not jobs._paused_tasks and not jobs._resuming_jobs


def test_capacity_rejection_releases_reservation_with_late_eod_completion_wakeup(database, monkeypatch):
    from app.jobs import eod_coverage
    from test_job_cooperative_quiescence import DAY
    monkeypatch.setattr("app.market.taiwan_rules.expected_daily_price_date", lambda **kw: DAY)
    normal_started, release_normal, selected, allow_submit = Event(), Event(), Event(), Event()
    rejected, release_error, callback_finished = Event(), Event(), Event()
    visits, errors = [], []
    def normal(jid):
        normal_started.set(); assert release_normal.wait(10)
    monkeypatch.setattr(eod_coverage, 'reconcile_eod_coverage', lambda db, **kw: visits.append('EOD') or {
        'status': 'success', 'market': 'TW', 'postcondition_met': True})
    monkeypatch.setattr(repair, 'repair_taiwan_historical_input_job_step', lambda db, jid: visits.append(jid) or {'status': 'partial'})
    jobs.submit_job_task(normal, 999998)
    assert normal_started.wait(5)
    with Session(database) as db:
        a = jobs.create_job(db, job_type=repair.JOB_TYPE, target='A').id
        jobs._persist_job_pause(a, repair.run_taiwan_historical_input_repair_job, (), 'default', {'safe_point': 'not_started'})
    submit, rearm = jobs.submit_job_task, jobs._resume_ready_tasks
    def barrier(task, jid, *args, **kw):
        if jid == a and current_thread().name == 'rejecting-history' and not rejected.is_set():
            selected.set(); assert allow_submit.wait(10)
            try:
                return submit(task, jid, *args, **kw)
            except jobs.JobExecutionCapacityFull:
                rejected.set(); assert release_error.wait(10)
                raise
        return submit(task, jid, *args, **kw)
    def observed_rearm():
        try:
            return rearm()
        finally:
            if rejected.is_set() and current_thread().name != 'rejecting-history' and not jobs._pending_tasks:
                callback_finished.set()
    monkeypatch.setattr(jobs, 'submit_job_task', barrier)
    monkeypatch.setattr(jobs, '_resume_ready_tasks', observed_rearm)
    def run():
        try:
            jobs._resume_ready_tasks()
        except BaseException as error:
            errors.append(error)
    thread = Thread(target=run, name='rejecting-history'); thread.start()
    try:
        assert selected.wait(5)
        with Session(database) as db:
            eod_coverage.enqueue_eod_coverage_reconcile(db, market='TW', expected_trade_date=DAY)
            b = jobs.enqueue_job(db, job_type=repair.JOB_TYPE, target='late-B', task=repair.run_taiwan_historical_input_repair_job)[0].id
        allow_submit.set(); assert rejected.wait(5)
        release_normal.set(); assert callback_finished.wait(5)
        assert not jobs._pending_tasks and jobs._history_reservation == a
    finally:
        release_normal.set(); allow_submit.set(); release_error.set()
        thread.join(10); wait_idle(timeout=15)
    assert not errors and visits == ['EOD', a, b]
    assert not jobs._paused_tasks and jobs._history_reservation is None


@pytest.mark.parametrize('gate', ['abort_resume', 'still_paused', 'terminal_closed'])
def test_abort_resume_during_admission_exception_keeps_wakeup(database, monkeypatch, gate):
    selected, allow_submit, rejected, release_error = Event(), Event(), Event(), Event()
    visits, errors = [], []
    with Session(database) as db:
        jid = jobs.create_job(db, job_type=repair.JOB_TYPE, target='abort-resume').id
        jobs._persist_job_pause(jid, repair.run_taiwan_historical_input_repair_job, (), 'default', {'safe_point': 'not_started'})
    submit = jobs.submit_job_task
    def barrier(task, job_id, *args, **kw):
        if current_thread().name == 'aborting-history' and not rejected.is_set():
            selected.set(); assert allow_submit.wait(10)
            try:
                return submit(task, job_id, *args, **kw)
            except jobs.JobAdmissionClosed:
                rejected.set(); assert release_error.wait(10)
                raise
        return submit(task, job_id, *args, **kw)
    monkeypatch.setattr(jobs, 'submit_job_task', barrier)
    monkeypatch.setattr(repair, 'repair_taiwan_historical_input_job_step', lambda db, job_id: visits.append(job_id) or {'status': 'partial'})
    def resume():
        try:
            jobs._resume_ready_tasks()
        except BaseException as error:
            errors.append(error)
    thread = Thread(target=resume, name='aborting-history'); thread.start()
    try:
        assert selected.wait(5)
        lease = jobs.request_job_pause()
        allow_submit.set(); assert rejected.wait(5)
        if gate == 'abort_resume':
            jobs.resume_jobs(lease)  # Real restart-abort undo while reservation is held.
        elif gate == 'terminal_closed':
            jobs.begin_job_drain()
        assert not visits and not jobs._pending_tasks
    finally:
        allow_submit.set(); release_error.set(); thread.join(10); wait_idle()
    assert not errors and jobs._history_reservation is None
    if gate == 'abort_resume':
        assert visits == [jid] and not jobs._paused_tasks
    else:
        assert not visits and jid in jobs._paused_tasks
        if gate == 'still_paused':
            jobs.resume_jobs(lease); wait_idle()
            assert visits == [jid]


def test_handoff_entry_deadline_before_canonical_read_keeps_priority(harness, sessions, monkeypatch):
    jid = seed_handoff(harness, sessions)
    monkeypatch.setattr(scheduler, 'SessionLocal', sessions)
    monkeypatch.setattr(repair, 'prepare_taiwan_mid_swing_history', ORIGINAL_PREPARE)
    timer, once = {'value': 0}, {'value': True}
    monkeypatch.setattr('time.monotonic', lambda: timer['value'])
    original = scheduler._read_taiwan_swing_released
    def expire(ids, *args):
        value = original(ids, *args)
        if '2330' in ids and once['value']:
            once['value'] = False; timer['value'] = 61
        return value
    monkeypatch.setattr(scheduler, '_read_taiwan_swing_released', expire)
    install_unprepared_cheap(harness, monkeypatch)
    harness.run()
    row = harness.read()['deferred']['2330']
    assert row['repair_handoff']['status'] == 'pending' and row['repair_handoff']['job_id'] == jid
    with sessions() as db:
        assert repair.read_mid_swing_repaired_handoff(db, records=harness.read()['deferred']) == {'job_id': jid, 'stock_id': '2330'}
    assert row['research_attempts'] == 0


@pytest.mark.parametrize('backlog', [20, 120])
def test_full_history_slot_skips_per_candidate_validate_submit(database, monkeypatch, backlog):
    started, release = Event(), Event()
    visited = []
    def step(db, jid):
        visited.append(jid)
        if len(visited) == 1:
            started.set(); assert release.wait(15)
        return {'status': 'partial'}
    monkeypatch.setattr(repair, 'repair_taiwan_historical_input_job_step', step)
    try:
        with Session(database) as db:
            jobs.enqueue_job(db, job_type=repair.JOB_TYPE, target='running', task=repair.run_taiwan_historical_input_repair_job)
            assert started.wait(5)
            for index in range(backlog):
                jid = jobs.create_job(db, job_type=repair.JOB_TYPE, target=str(index)).id
                jobs._persist_job_pause(jid, repair.run_taiwan_historical_input_repair_job, (), 'default', {'safe_point': 'not_started'})
        validate, submit = Mock(wraps=jobs.validate), Mock(wraps=jobs.submit_job_task)
        monkeypatch.setattr(jobs, 'validate', validate)
        monkeypatch.setattr(jobs, 'submit_job_task', submit)
        jobs._resume_ready_tasks()
        observed = (validate.call_count, submit.call_count)
    finally:
        release.set(); wait_idle(timeout=30)
    assert observed == (0, 0), 'A full history slot must not validate/submit/replay every paused history'
    assert len(visited) == backlog + 1 and len(set(visited)) == backlog + 1


def test_reentering_older_job_does_not_overtake_already_waiting_step(database, monkeypatch):
    visits = []
    monkeypatch.setattr(repair, 'repair_taiwan_historical_input_job_step', lambda db, jid: visits.append(jid) or {'status': 'partial'})
    with Session(database) as db:
        old = jobs.create_job(db, job_type=repair.JOB_TYPE, target='old-id').id
        job = db.get(JobRun, old); job.status = 'success'; job.result_json = json.dumps({'status': 'partial'})
        db.commit()
        waiting = jobs.create_job(db, job_type=repair.JOB_TYPE, target='already-waiting').id
        jobs._persist_job_pause(waiting, repair.run_taiwan_historical_input_repair_job, (), 'default', {'safe_point': 'not_started'})
        assert jobs.continue_job(db, job_id=old, task=repair.run_taiwan_historical_input_repair_job)
    wait_idle()
    assert visits == [waiting, old], 'FIFO is waiting-operation order, not perpetual priority for the oldest Job ID'


def test_older_history_progresses_after_two_eod_interferences(database, monkeypatch):
    from app.jobs import eod_coverage
    from test_job_cooperative_quiescence import DAY
    monkeypatch.setattr("app.market.taiwan_rules.expected_daily_price_date", lambda **kw: DAY)
    normal_started, eod_started, release_normal, release_eod = Event(), Event(), Event(), Event()
    visits = []
    def normal(jid):
        normal_started.set(); assert release_normal.wait(10)
    def reconcile(db, **kw):
        visits.append('EOD')
        if visits.count('EOD') == 1:
            eod_started.set(); assert release_eod.wait(10)
        return {'status': 'success', 'market': 'TW', 'postcondition_met': True}
    monkeypatch.setattr(eod_coverage, 'reconcile_eod_coverage', reconcile)
    monkeypatch.setattr(repair, 'repair_taiwan_historical_input_job_step', lambda db, jid: visits.append(jid) or {'status': 'partial'})
    try:
        jobs.submit_job_task(normal, 999999)
        assert normal_started.wait(5)
        with Session(database) as db:
            a = jobs.create_job(db, job_type=repair.JOB_TYPE, target='older').id
            jobs._persist_job_pause(a, repair.run_taiwan_historical_input_repair_job, (), 'default', {'safe_point': 'not_started'})
            eod_coverage.enqueue_eod_coverage_reconcile(db, market='TW', expected_trade_date=DAY)
            b = jobs.enqueue_job(db, job_type=repair.JOB_TYPE, target='fresh', task=repair.run_taiwan_historical_input_repair_job)[0].id
        release_normal.set()
        assert eod_started.wait(5)
        with Session(database) as db:
            jobs.enqueue_job(db, job_type='market_data.eod_coverage_reconcile', target='TW:second-fixture',
                task=eod_coverage.run_eod_coverage_reconcile_job,
                task_args=('TW', True, DAY, 2, 60, 0.0, 2, 900, False), dedupe_active=False)
    finally:
        release_normal.set(); release_eod.set(); wait_idle(timeout=20)
    assert visits == ['EOD', 'EOD', a, b]
    assert not jobs._paused_tasks and not jobs._resuming_jobs


@pytest.mark.parametrize('primary_overlap', [False, True])
def test_repaired_handoff_precedes_due_cursor_and_deduplicates_fresh(harness, sessions, monkeypatch, primary_overlap):
    harness.symbols = ['2330', *[str(x) for x in range(3000, 3060)]]
    harness.repair.return_value = {'pending': True, 'job_id': 17}
    with monkeypatch.context() as initial:
        initial.setattr(harness.score, 'return_value', {'decision_usable': False, 'missing': ['DAILY_HISTORY_GAP']})
        harness.run()
    state = harness.read()
    with sessions() as db:
        jid = repaired_daily_job(db, '2330', harness.now.date())
    state['deferred']['2330']['repair'] = {'pending': True, 'job_id': jid}
    state['cursor'] = 0 if primary_overlap else len(harness.symbols)
    state['recheck_cursor'] = 1
    for row in state['deferred'].values():
        row['next_check_at'] = (harness.now + timedelta(hours=6)).isoformat()
    harness.path().write_text(json.dumps(state), encoding='utf-8')
    monkeypatch.setattr(scheduler, 'SessionLocal', sessions)
    monkeypatch.setattr(scheduler.settings, 'taiwan_swing_research_external_calls', 0)
    harness.repair.return_value = {'status': 'ready', 'pending': False}
    install_unprepared_cheap(harness, monkeypatch)
    harness.now += timedelta(minutes=5)
    harness.run()
    row = harness.read()['deferred']['2330']
    assert row['research_attempts'] == 1 and row['detail_outcome'] == 'valid_no_setup'
    assert row['repair_handoff']['job_id'] == jid and row['repair_handoff']['status'] == 'completed'
    assert not harness.publications
    selected = harness.read()['last_batch']['stock_ids']
    assert len(selected) == len(set(selected))


def test_real_dispatcher_cross_month_repair_keeps_unqualified_observation_pending(harness, database, monkeypatch):
    """Real repair ownership does not turn unresolved evidence into an observation.

    No readiness or result quality is injected. The fixture lacks enough
    qualified history for research, even after the two recent gaps are filled.
    Worker Events only coordinate the test; the real Job owner performs repair.
    """
    from datetime import datetime, timezone
    import importlib.util
    from pathlib import Path
    from types import SimpleNamespace
    from urllib.parse import parse_qs, urlparse
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from app.db.models import MarketDailyPrice, RawFetchResult, SourceRegistry, StockMaster, TaiwanPriceMapSnapshot
    from app.market import backfill, tw_corporate_events, tw_swing_prefilter as prefilter
    from app.market.price_map_snapshot_repository import read_input_revisions
    from app.market.trading_calendar import TAIWAN_TZ, is_taiwan_trading_day
    from app.jobs import taiwan_price_map_snapshot_scheduler as producer
    from app.sources.defaults import TWSE_DAILY_TRADING_SOURCE_NAME
    from app.market.providers.tw_official_daily import TWSE_DAILY_PARSER_VERSION
    from test_tw_mid_swing_phase3 import ORIGINAL_CHEAP
    from test_tw_mid_swing_phase3 import isolate_repair_sources
    isolate_repair_sources(monkeypatch, scheduler.PROJECT_ROOT)

    factory = lambda: Session(database)
    harness.now = datetime(2026, 11, 10, 18, tzinfo=TAIWAN_TZ)
    harness.symbols = ['2330', '1101']
    basis = harness.now.date()
    missing = [date(2026, 10, 15), date(2026, 11, 5)]
    class ReceiptClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return harness.now.astimezone(tz) if tz else harness.now.replace(tzinfo=None)
    # Align fixture receipt/read cutoffs at both actual owners; production gates
    # and temporal algorithms are unchanged. No global clock or formal data.
    monkeypatch.setattr(backfill, 'datetime', ReceiptClock)
    monkeypatch.setattr(readiness, 'datetime', ReceiptClock)
    monkeypatch.setattr(jobs, 'utc_now', lambda: harness.now.astimezone(timezone.utc))
    clock = Mock(wraps=jobs.time)
    clock.time.side_effect = lambda: harness.now.timestamp()
    monkeypatch.setattr(jobs, 'time', clock)
    from app.research.journal_projection import metadata as projection_metadata
    projection_metadata.create_all(database)
    from app.research.trade_journal import metadata as journal_metadata
    journal_metadata.create_all(database)
    migration_root = Path(__file__).parents[1] / 'alembic/versions'
    with database.begin() as connection:
        for filename in ['20260914_0087_tw_price_map_snapshots.py', '20261006_0091_tw_intraday_revision.py',
                         '20261101_0097_tw_snapshot_source_revision.py', '20261101_0098_tw_daily_semantic_revision.py']:
            spec = importlib.util.spec_from_file_location('fixture_migration', migration_root / filename)
            module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
            with Operations.context(MigrationContext.configure(connection)):
                module.upgrade()
    days, cursor = [], basis
    while len(days) < 350:
        if is_taiwan_trading_day(cursor):
            days.append(cursor)
        cursor -= timedelta(days=1)
    with factory() as db:
        source = SourceRegistry(source_name=TWSE_DAILY_TRADING_SOURCE_NAME, source_type='official', category='market', reliability_level='official')
        db.add(source); db.flush()
        raw = RawFetchResult(source_id=source.id, fetched_at=(harness.now - timedelta(hours=2)).astimezone(timezone.utc),
            url='https://www.twse.com.tw/exchangeReport/STOCK_DAY', status_code=200,
            content_hash='phase4-original', parser_version=TWSE_DAILY_PARSER_VERSION, raw_text='[]')
        db.add(raw); db.flush()
        for symbol in [*harness.symbols, '6488']:
            if db.query(StockMaster).filter_by(stock_id=symbol).first() is None:
                db.add(StockMaster(stock_id=symbol, stock_name=symbol, market='TWSE',
                    instrument_type='stock', is_active=True))
            for day in days:
                if symbol == '2330' and day in missing:
                    continue
                if symbol == '6488' and day == date(2026, 11, 6):
                    continue
                db.add(MarketDailyPrice(stock_id=symbol, source_id=source.id, raw_result_id=raw.id, trade_date=day,
                    authority="exchange", official=True, release_status="released", finalization="final",
                    open_price=100, high_price=102, low_price=98, close_price=100,
                    trade_volume=100000, trade_value=10000000, transaction_count=100))
        db.commit()
        initial_revision = read_input_revisions(db, ['2330'])['2330']
    monkeypatch.setattr(scheduler, 'SessionLocal', factory)
    monkeypatch.setattr(repair, 'prepare_taiwan_mid_swing_history', ORIGINAL_PREPARE)
    monkeypatch.setattr(readiness, 'refresh_taiwan_instrument_event_history', lambda **kw: {
        'status': 'unresolved', 'reason': 'OFFICIAL_INSTRUMENT_HISTORY_NOT_IN_RESPONSE'})
    monkeypatch.setattr(tw_corporate_events, 'read_taiwan_corporate_event_cache', lambda **kw: tw_corporate_events._empty_cache())
    monkeypatch.setattr(backfill, 'expected_daily_price_date', lambda: basis)
    http_months, starts, started_stocks = [], [], []
    entered, release = Event(), Event()
    original_step = repair.repair_taiwan_historical_input_job_step
    def observed_step(db, jid):
        symbol = json.loads(db.get(JobRun, jid).request_json)['stock_id']
        if symbol == '6488':
            entered.set(); assert release.wait(15)
        else:
            starts.append(jid)
            started_stocks.append((symbol, jid))
        return original_step(db, jid, clock=lambda: harness.now.astimezone(timezone.utc))
    monkeypatch.setattr(repair, 'repair_taiwan_historical_input_job_step', observed_step)
    def http_get(url, **kw):
        month = parse_qs(urlparse(url).query)['date'][0]
        http_months.append(month)
        assert kw['timeout'] == 8
        day = next(day for day in missing if f'{day.year}{day.month:02}01' == month)
        return SimpleNamespace(text=json.dumps({'stat': 'OK', 'data': [[
            f'{day.year-1911}/{day.month:02}/{day.day:02}', '100000', '10000000', '100', '102', '98', '100', '0', '100']]}),
            headers={'content-type': 'application/json'}, status_code=200, ok=True)
    monkeypatch.setattr(backfill, 'http_get', http_get)
    monkeypatch.setattr(prefilter, 'read_price_map_external_revision', lambda: 'phase4-corp')
    monkeypatch.setattr(producer, 'produce_taiwan_price_map_snapshots',
        Mock(side_effect=AssertionError('automatic observation cannot publish Price Maps')))
    monkeypatch.setattr(prefilter, 'build_tw_swing_discovery_snapshot', ORIGINAL_CHEAP)
    monkeypatch.setattr(observation, 'evaluate_observation', ORIGINAL_SCORE)
    with factory() as db:
        occupied_revision = read_input_revisions(db, ['6488'])['6488']
    with factory() as db:
        occupant = ORIGINAL_PREPARE(db, stock_id='6488', basis=basis, input_revision=occupied_revision,
            now=harness.now, budget={'remaining_calls': 2, 'deadline': float('inf')}, persist=lambda: None)
        assert occupant['submitted']
    try:
        assert entered.wait(5)
        harness.run()
        assert not harness.discover.called, 'unresolved technical evidence must not create an observation'
        with factory() as db:
            cold = db.query(JobRun).filter(JobRun.target.startswith('2330:daily:')).one_or_none()
            assert cold is None and not starts
            assert harness.read()['deferred']['2330']['repair']['status'] == 'budget_deferred'
    finally:
        release.set(); wait_idle(timeout=20)
    for _ in range(6):
        harness.now += timedelta(minutes=5)
        harness.run()
        wait_idle(timeout=20)
    cold_ids = {jid for symbol, jid in started_stocks if symbol == '2330'}
    assert len(cold_ids) == 1
    assert '20261101' in http_months and '20261001' in http_months
    assert not harness.discover.called and not harness.publications
    row = harness.read()['deferred']['2330']
    assert row['research_attempts'] == 1 and not row['repair']['pending']
    assert row['detail_outcome'] == 'data_blocked'
    assert 'SCREENING_METHOD_NOT_USABLE:ma' in row['reason_codes']
    with factory() as db:
        assert db.query(JobRun).count() == 3  # Capacity occupant plus bounded jobs for both selected stocks.
        job = db.get(JobRun, next(iter(cold_ids))); state = json.loads(job.result_json)
        assert state['status'] == 'partial' and state['remaining']['dates']
        assert state['next_action'] == 'REVIEW_CANONICAL_BLOCKERS'
        assert db.query(RawFetchResult).count() >= 3
        assert db.query(MarketDailyPrice).filter(MarketDailyPrice.stock_id == '2330').count() >= 350
        current_revision = read_input_revisions(db, ['2330'])['2330']
        assert current_revision > initial_revision
        for frame in ('daily', 'weekly'):
            assert db.get(TaiwanPriceMapSnapshot, ('2330', frame)) is None
    assert harness.read()['progress']['valid_completed'] == 0
