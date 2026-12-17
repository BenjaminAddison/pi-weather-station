"""Rain tips must never be dropped: failed inserts are retried, and rows written before the
clock synced get their real times once it does (bugs found in the Dec 2026 bug hunt)."""

import sqlite3
import threading
from datetime import UTC, datetime, timedelta

import pytest

from tests.test_logger import FakeClock, make_config
from weatherpi import logger as logger_mod
from weatherpi.db import Database
from weatherpi.logger import Logger

T0 = datetime(2026, 12, 17, 6, 0, tzinfo=UTC)
WAY_BACK = datetime(2026, 10, 2, 9, 0, tzinfo=UTC)  # e.g. the image's build date


class FlakyDb(Database):
    """Fails insert_rain the first ``failures`` times (like 'database is locked')."""

    def __init__(self, path, failures=0):
        super().__init__(path)
        self.failures = failures

    def insert_rain(self, timestamp):
        if self.failures > 0:
            self.failures -= 1
            raise sqlite3.OperationalError("database is locked")
        return super().insert_rain(timestamp)


class SteppedClock(FakeClock):
    """A wall clock that starts wrong and jumps to the right time when 'NTP' answers."""

    def __init__(self, start=WAY_BACK):
        super().__init__()
        self.offset = start - T0
        self.synced = False

    def wall(self):
        return T0 + timedelta(seconds=self.mono - 1000.0) + self.offset

    def sync(self):
        self.offset = timedelta(0)
        self.synced = True


def all_rain(db):
    return db.get_rain_range(datetime(1970, 1, 2, tzinfo=UTC), datetime(2100, 1, 1, tzinfo=UTC))


def all_temps(db):
    return db.get_temperature_range(datetime(1970, 1, 2, tzinfo=UTC),
                                    datetime(2100, 1, 1, tzinfo=UTC))


def make(db, clock, readings=(), synced=lambda: True):
    it = iter(readings)
    return Logger(make_config(), db, clock=clock.wall, monotonic=clock.monotonic,
                  sleep=clock.sleep, read_temperature=lambda: next(it, None),
                  clock_synchronized=synced)


def test_failed_rain_insert_is_retried_not_dropped(tmp_path):
    db = FlakyDb(tmp_path / "w.db", failures=3)
    clock = FakeClock()
    lg = make(db, clock)
    lg.start()
    clock.sleep(5)
    lg.rain_sensor.simulate_tip()  # fails
    clock.sleep(1)
    lg.rain_sensor.simulate_tip()  # fails (both still queued)
    assert all_rain(db) == []
    clock.sleep(30)
    lg.step()  # third failure
    lg.step()  # succeeds: both written, with the times they happened
    t = FakeClock()
    assert all_rain(db) == [t.wall() + timedelta(seconds=5), t.wall() + timedelta(seconds=6)]
    lg.stop()


def test_stop_flushes_queued_tips(tmp_path):
    db = FlakyDb(tmp_path / "w.db", failures=1)
    clock = FakeClock()
    lg = make(db, clock)
    lg.start()
    lg.rain_sensor.simulate_tip()
    lg.stop()
    assert len(all_rain(Database(tmp_path / "w.db"))) == 1


def test_backlog_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(logger_mod, "MAX_PENDING_TIPS", 5)
    db = FlakyDb(tmp_path / "w.db", failures=10**6)
    lg = make(db, FakeClock())
    lg.start()
    for _ in range(8):
        lg.rain_sensor.simulate_tip()
    assert len(lg._pending_rain) == 5 and lg._dropped_tips == 3


def test_rows_before_clock_sync_get_their_real_time(tmp_path):
    db = Database(tmp_path / "w.db")
    clock = SteppedClock()
    lg = make(db, clock, readings=[20.0] * 40, synced=lambda: clock.synced)
    lg.start()
    clock.sleep(60)
    lg.rain_sensor.simulate_tip()       # really at T0+60, recorded at WAY_BACK+60
    for _ in range(10):                  # 300 s of polls: one temperature row
        lg.step()
        clock.sleep(30)
    assert all_rain(db) == [WAY_BACK + timedelta(seconds=60)]
    clock.sync()                         # NTP answers at T0+360
    clock.sleep(10)
    lg.rain_sensor.simulate_tip()       # after the sync: right already
    lg.step()
    assert all_rain(db) == [T0 + timedelta(seconds=60), T0 + timedelta(seconds=370)]
    temps = all_temps(db)
    assert [datetime.fromisoformat(t["timestamp"]) for t in temps] == [T0 + timedelta(seconds=300)]
    assert lg.clock_fix.pending == 0


def test_correct_clock_before_sync_is_left_alone(tmp_path):
    db = Database(tmp_path / "w.db")
    clock = SteppedClock(start=T0 + timedelta(seconds=0.5))  # half a second off: fine
    lg = make(db, clock, synced=lambda: clock.synced)
    lg.start()
    lg.rain_sensor.simulate_tip()
    before = all_rain(db)
    clock.sync()
    lg.step()
    assert all_rain(db) == before


def test_unknown_sync_state_changes_nothing(tmp_path):
    db = Database(tmp_path / "w.db")
    clock = SteppedClock()
    lg = make(db, clock, synced=lambda: None)
    lg.start()
    lg.rain_sensor.simulate_tip()
    clock.sync()
    lg.step()
    assert all_rain(db) == [WAY_BACK]
    assert lg.clock_fix.pending == 0


def test_tip_storm_from_callback_threads_while_db_flaps(tmp_path):
    """Edge storm from several threads while inserts fail on and off: every tip is stored."""
    db = FlakyDb(tmp_path / "w.db", failures=0)
    lg = Logger(make_config(), db, read_temperature=lambda: 21.0,
                clock_synchronized=lambda: True)
    lg.start()
    stop = threading.Event()

    def flap():
        while not stop.is_set():
            db.failures = 3
            stop.wait(0.002)

    flapper = threading.Thread(target=flap)
    flapper.start()
    workers = [threading.Thread(target=lambda: [lg.on_rain_tip() for _ in range(200)])
               for _ in range(4)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    stop.set()
    flapper.join()
    db.failures = 0
    lg.step()
    assert len(all_rain(db)) == 800
    lg.stop()


@pytest.mark.parametrize("state, flag, expected", [(5, False, False), (0, False, True),
                                                    (5, True, True), (None, False, None)])
def test_clock_synchronized_reading(monkeypatch, tmp_path, state, flag, expected):
    from weatherpi import clock as sysclock

    monkeypatch.setattr(sysclock.paths, "FAKE", False)
    monkeypatch.setattr(sysclock, "_adjtimex_state", lambda: state)
    flag_file = tmp_path / "synchronized"
    if flag:
        flag_file.touch()
    monkeypatch.setattr(sysclock, "TIMESYNC_FLAG", flag_file)
    assert sysclock.synchronized() is expected


def test_rows_fixed_when_companion_sets_the_clock_offline(tmp_path):
    """No network: after a power cut the clock restarts days behind. When the Companion app
    sets the time (still not NTP-synchronized) the rows logged since boot are corrected, and
    stay tracked so a later NTP sync can still fix them."""
    db = Database(tmp_path / "w.db")
    clock = SteppedClock()                      # three-ish months behind, never "synced"
    lg = make(db, clock, readings=[20.0] * 60, synced=lambda: clock.synced)
    lg.start()
    clock.sleep(60)
    lg.rain_sensor.simulate_tip()               # really at T0+60
    for _ in range(10):
        lg.step()
        clock.sleep(30)
    assert all_rain(db) == [WAY_BACK + timedelta(seconds=60)]
    clock.offset = timedelta(seconds=3)         # Companion sets the phone's time: 3 s fast
    lg.step()
    assert all_rain(db) == [T0 + timedelta(seconds=63)]
    temps = all_temps(db)
    assert [datetime.fromisoformat(t["timestamp"]) for t in temps] == [T0 + timedelta(seconds=303)]
    assert lg.clock_fix.pending == 2            # still tracked: not NTP time yet
    clock.sleep(30)
    lg.step()                                   # no further step: nothing rewritten
    assert all_rain(db) == [T0 + timedelta(seconds=63)]
    clock.sync()                                # NTP later: removes the phone's 3 s
    lg.step()
    assert all_rain(db) == [T0 + timedelta(seconds=60)]
    assert lg.clock_fix.pending == 0


def test_rows_after_a_step_are_not_moved_again(tmp_path):
    db = Database(tmp_path / "w.db")
    clock = SteppedClock()
    lg = make(db, clock, synced=lambda: False)
    lg.start()
    lg.rain_sensor.simulate_tip()               # T0+0 written as WAY_BACK
    clock.offset = timedelta(0)                 # set by the Companion app
    lg.rain_sensor.simulate_tip()               # T0+0 again, already right
    clock.sleep(30)
    lg.step()
    assert all_rain(db) == [T0, T0]
    clock.sleep(30)
    lg.step()
    assert all_rain(db) == [T0, T0]


def test_failed_correction_is_retried_without_another_step(tmp_path):
    class FailOnce(Database):
        fail = 1

        def set_timestamps(self, table, changes):
            if self.fail:
                self.fail -= 1
                raise sqlite3.OperationalError("database is locked")
            return super().set_timestamps(table, changes)

    db = FailOnce(tmp_path / "w.db")
    clock = SteppedClock()
    lg = make(db, clock, synced=lambda: False)
    lg.start()
    lg.rain_sensor.simulate_tip()
    clock.offset = timedelta(0)
    lg.step()
    assert all_rain(db) == [WAY_BACK]
    clock.sleep(30)
    lg.step()
    assert all_rain(db) == [T0]
