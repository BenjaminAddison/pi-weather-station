"""D35: sending an update over the network and following the WeatherPi until it reports.

The monitor runs against the fake agent; the fake accepts the package, stops answering for a
few requests (restarting, installing) and then reports "done" or "failed".
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from weatherpi_companion import station
from weatherpi_companion.agent_client import AgentError, UpdateStatus
from weatherpi_companion.station import UpdateOutcome, update_outcome

from .fakes import FakeAgent
from .test_station import setup_station
from .test_station_update import make_package

ID = "0123456789abcdef"


def updatable(**kw) -> FakeAgent:
    return FakeAgent(agent_version="2.4.0", software_version="2.1.0", has_update=True, **kw)


@pytest.fixture
def pkg(tmp_path):
    return make_package(tmp_path, version="2.2.0", update_id=ID, signed=True)


def test_update_status_and_old_agents(app_data):
    mon, _ = setup_station(app_data, updatable())
    st = mon.update_status()
    assert st is not None and st.wireless and st.software_version == "2.1.0"
    assert st.state is None
    old, _ = setup_station(app_data, FakeAgent(agent_version="2.3.0"))
    assert old.update_status() is None  # 404: no network updates


def test_send_and_follow_until_installed(app_data, pkg):
    agent = updatable()
    mon, _ = setup_station(app_data, agent)
    mon.refresh()
    assert mon.send_update(pkg, "2.2.0")["rebooting"] is True
    assert agent.update_posts == 1
    assert mon.updating()
    phases: list[str] = []
    outcome = mon.wait_for_update(ID, "2.2.0", every=5,
                                  progress=lambda phase, _e: phases.append(phase))
    assert outcome == UpdateOutcome("done", "2.2.0", "OK", agent.update_log)
    assert "installing" in phases
    assert not mon.updating()
    assert mon.refresh().online


def test_failed_install_reports_the_log(app_data, pkg):
    agent = updatable(update_finish="failed")
    mon, _ = setup_station(app_data, agent)
    mon.send_update(pkg, "2.2.0")
    outcome = mon.wait_for_update(ID, "2.2.0", every=5)
    assert outcome.state == "failed" and not outcome.ok
    assert outcome.software_version == "2.1.0"  # back on the old software
    assert outcome.result == "FAILED at install" and "RESULT" in (outcome.log or "")
    assert not mon.updating()


def test_update_stopped_by_its_time_limit_is_reported_at_once(app_data, pkg):
    """The update boot's guard restarts it with STATE still "started": report it as failed
    when the station is back, instead of waiting 40 minutes."""
    agent = updatable(update_finish="stopped")
    mon, _ = setup_station(app_data, agent)
    mon.send_update(pkg, "2.2.0")
    outcome = mon.wait_for_update(ID, "2.2.0", every=5)
    assert outcome.state == "failed"
    assert outcome.result == "FAILED (took longer than 1500s; restarting)"
    assert agent.requests and len(agent.requests) < 20  # not 40 minutes of polling


def test_refused_update_changes_nothing(app_data, pkg):
    agent = updatable(update_refuse=(403, "bad_signature", "not a trusted key"))
    mon, _ = setup_station(app_data, agent)
    with pytest.raises(AgentError) as e:
        mon.send_update(pkg, "2.2.0")
    assert e.value.code == "bad_signature" and e.value.status == 403
    assert not mon.updating()
    assert agent.update_folder is None


def test_lost_answer_but_it_arrived(app_data, pkg):
    agent = updatable(update_cut_off=True, update_cut_off_arrives=True)
    mon, _ = setup_station(app_data, agent)
    with pytest.raises(AgentError) as e:
        mon.send_update(pkg, "2.2.0")
    assert e.value.status == 0
    assert mon.updating()  # it may be installing: don't send the owner to unplug it
    assert mon.wait_for_update(ID, "2.2.0", every=5).state == "done"


def test_no_connection_at_all_is_not_a_lost_answer(app_data, pkg):
    """Nothing could be opened: that's not "it may have arrived" (status 0), which would have
    the app wait 40 minutes for an update that was never sent."""
    agent = updatable()
    mon, _ = setup_station(app_data, agent)
    agent.down = True
    with pytest.raises(AgentError) as e:
        mon.send_update(pkg, "2.2.0")
    assert e.value.code == "not_sent"
    assert not mon.updating()
    assert agent.update_posts == 0


def test_cut_off_upload_is_reported_as_not_received(app_data, pkg):
    agent = updatable(update_cut_off=True)
    mon, _ = setup_station(app_data, agent)
    with pytest.raises(AgentError):
        mon.send_update(pkg, "2.2.0")
    outcome = mon.wait_for_update(ID, "2.2.0", every=5)
    assert outcome.state == "not_received" and outcome.software_version == "2.1.0"
    assert not mon.updating()


def test_same_package_again_cut_off_is_not_the_old_result(app_data, pkg):
    """The identical package (same id) sent again after it failed, and cut off on the way:
    the station's unchanged old "failed" report is not this send's outcome."""
    agent = updatable(update_finish="failed")
    mon, _ = setup_station(app_data, agent)
    mon.send_update(pkg, "2.2.0")
    assert mon.wait_for_update(ID, "2.2.0", every=5).state == "failed"
    agent.update_cut_off = True
    with pytest.raises(AgentError):
        mon.send_update(pkg, "2.2.0")
    outcome = mon.wait_for_update(ID, "2.2.0", every=5)
    assert outcome.state == "not_received"
    assert not mon.updating()


def test_same_package_again_that_fails_again_reports_it(app_data, pkg):
    """Sent again and it arrives: it fails the same way, with the same report as before; that's
    still this send's outcome (the station armed it and restarted in between)."""
    agent = updatable(update_finish="failed")
    mon, _ = setup_station(app_data, agent)
    mon.send_update(pkg, "2.2.0")
    first = mon.wait_for_update(ID, "2.2.0", every=5)
    mon.send_update(pkg, "2.2.0")
    again = mon.wait_for_update(ID, "2.2.0", every=5)
    assert again.state == "failed" and again.log == first.log
    assert agent.update_posts == 2


def test_station_that_never_comes_back_times_out(app_data, pkg):
    agent = updatable(update_finish=None)
    mon, _ = setup_station(app_data, agent)
    mon.send_update(pkg, "2.2.0")
    outcome = mon.wait_for_update(ID, "2.2.0", timeout=600, every=15)
    assert outcome.state == "timeout"
    assert mon.updating()  # still within UPDATE_WAIT_S: the home screen says "updating"


def test_closing_the_window_stops_following(app_data, pkg):
    mon, _ = setup_station(app_data, updatable(update_down_requests=50))
    mon.send_update(pkg, "2.2.0")
    calls = iter([False, False, True])
    assert mon.wait_for_update(ID, "2.2.0", every=5,
                               cancelled=lambda: next(calls)).state == "stopped"


def test_home_says_updating_instead_of_offline(app_data, pkg):
    agent = updatable(update_finish=None)
    mon, _ = setup_station(app_data, agent)
    mon.send_update(pkg, "2.2.0")
    agent.down = True
    st = mon.refresh()
    assert not st.online and st.error == "updating"
    assert [c.code for c in st.diagnosis] == ["updating"]
    assert "Leave it plugged in" in st.diagnosis[0].message_for_owner
    # long after: the ordinary offline diagnosis again (with the USB cable suggestion)
    later = datetime.now(UTC) + timedelta(seconds=station.UPDATE_WAIT_S + 60)
    assert not mon.updating(now=later)


def test_back_with_the_new_version_clears_updating(app_data, pkg):
    agent = updatable(update_down_requests=0)
    mon, _ = setup_station(app_data, agent)
    mon.send_update(pkg, "2.2.0")
    assert mon.updating()
    st = mon.refresh()
    assert st.online and st.info.software_version == "2.2.0"
    assert not mon.updating()


def test_update_outcome_matches_only_this_update():
    def status(state, uid=ID, sw="2.2.0"):
        return UpdateStatus("2.2.0" if sw is None else sw, True, False, state, uid, "2.2.0")

    assert update_outcome(status("armed"), ID, "2.2.0") is None
    # answering with "started": back in a normal start, so it stopped part way
    stopped = update_outcome(status("started", sw="2.1.0"), ID, "2.2.0")
    assert stopped.state == "failed" and "part way" in stopped.result
    assert update_outcome(status("done", uid="ffffffffffffffff"), ID, "2.2.0") is None
    assert update_outcome(status("done"), ID, "2.2.0").ok
    # "done" but still on the old version: counted as failed
    assert update_outcome(status("done", sw="2.1.0"), ID, "2.2.0").state == "failed"
    assert update_outcome(status("cancelled"), ID, "2.2.0").state == "cancelled"
