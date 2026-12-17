import ctypes
import sys
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from app.runtime import _owned_thread_scheduling


@pytest.mark.parametrize("verified,platform,rc", [
    (True, "win32", 0), (False, "win32", 0), (True, "linux", 0), (True, "win32", 97),
])
def test_scheduling_scoped_to_owner_and_restored_on_failure(monkeypatch, verified, platform, rc):
    timers = Mock()
    timers.timeBeginPeriod.return_value = rc
    timers.timeEndPeriod.return_value = 0
    loader = Mock(return_value=timers)
    monkeypatch.setattr(ctypes, "WinDLL", loader, raising=False)
    monkeypatch.setitem(sys.modules, "_omi_owned_release", SimpleNamespace(verified=verified))
    monkeypatch.setattr(sys, "platform", platform)
    previous = sys.getswitchinterval()
    owned = verified and platform == "win32"
    with pytest.raises(RuntimeError, match="startup"):
        with _owned_thread_scheduling():
            assert sys.getswitchinterval() == (min(previous, .001) if owned and not rc else previous)
            raise RuntimeError("startup")
    assert sys.getswitchinterval() == previous
    assert timers.timeBeginPeriod.call_args_list == ([call(1)] if owned else [])
    assert timers.timeEndPeriod.call_args_list == ([call(1)] if owned and not rc else [])
