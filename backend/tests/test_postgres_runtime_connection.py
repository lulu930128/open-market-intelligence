import time
from types import SimpleNamespace

import psycopg
import pytest
from sqlalchemy import create_engine

from app.db.admission import EngineAdmission, EngineAdmissionClosed
from app.db.postgres_runtime_connection import RuntimeConnection


@pytest.mark.parametrize("requested,expected", [(None, 240), (600, 240), (2, 2)])
def test_wait_timeout_closes_only_failed_driver_without_replay(monkeypatch, requested, expected):
    attempts = []
    timeouts = []

    class Driver(RuntimeConnection):
        @classmethod
        def connect(cls, **kwargs):
            timeouts.append(kwargs["connect_timeout"])
            obj = object.__new__(cls)
            obj.pgconn = SimpleNamespace(status=psycopg.pq.ConnStatus.OK)
            obj.pgconn.finish = lambda: setattr(obj.pgconn, "status", psycopg.pq.ConnStatus.BAD)
            return obj

    def stalled(self, gen, interval, timeout):
        attempts.append((gen, timeout))
        raise psycopg.errors._WaitTimeout()

    monkeypatch.setattr(psycopg.Connection, "wait", stalled)
    engine = create_engine("postgresql+psycopg://")
    owner = EngineAdmission(engine, runtime_driver=Driver)
    record = object()
    first = owner._connect(engine.dialect, record, [], {})
    with pytest.raises(psycopg.errors._WaitTimeout):
        first.wait("commit", timeout=requested)
    assert attempts == [("commit", expected)]
    assert first.closed
    owner._uncertain(first, record)
    status = owner.status(deadline=time.monotonic() + 1)
    assert status.unknown_connections == status.active_connections == 0
    second = owner._connect(engine.dialect, record, [], {"connect_timeout": 3})
    assert timeouts == [10, 3]
    owner._uncertain(first, record)
    assert owner.status(deadline=time.monotonic() + 1).active_connections == 1
    owner.begin_drain()
    with pytest.raises(EngineAdmissionClosed):
        owner._connect(engine.dialect, object(), [], {})
    assert timeouts == [10, 3]
    second.close()
    assert owner.status(deadline=time.monotonic() + 1).active_connections == 0
