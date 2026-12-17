"""Rain gauge edge handling (bug: lgpio's debounce dropped every tip shorter than bounce_time).

The lgpio model below is a line-for-line port of ``xDebWatEvt`` from lgpio 0.2.2's
``src/lgPthAlerts.c`` (the code behind gpiozero's ``bounce_time`` with the lgpio pin factory).
The same waveforms were also run through the real C function (report.md, "lgpio harness").
"""

import time

import pytest

from weatherpi import hw

gpiozero = pytest.importorskip("gpiozero")
from gpiozero.pins.mock import MockFactory

MS = 1_000_000  # ns


def lgpio_reported_falling_edges(debounce_s, closure_ms, period_ms, tips, chatter=0):
    """Falling edges lgpio would report for a reed switch (both edges watched, as gpiozero does).

    Port of lgpio's xDebWatEvt: an edge is reported only once the level has not changed for
    ``debounce`` ns, and (both edges) only if it differs from the last reported level.
    """
    deb = int(debounce_s * 1e9)
    st = {"last_evt_ts": 0, "last_evt_lv": 1, "last_rpt_lv": 1, "debounced": True}
    reported = []

    def tick(ts, level=None):
        stable = deb and not st["debounced"] and ts - st["last_evt_ts"] > deb
        if stable and st["last_rpt_lv"] != st["last_evt_lv"]:
            reported.append(st["last_evt_lv"])
            st["last_rpt_lv"] = st["last_evt_lv"]
            st["debounced"] = True
        if level is not None:
            st.update(last_evt_ts=ts, last_evt_lv=level, debounced=False)
            if not deb:
                reported.append(level)
                st["last_rpt_lv"] = level

    t0 = 10**9
    for i in range(tips):
        tf = t0 + int(i * period_ms * MS)
        tr = tf + int(closure_ms * MS)
        for t in range(tf - int(period_ms * MS) + MS if i else t0, tf, MS):
            tick(t)
        tick(tf, 0)
        for c in range(chatter):
            tick(tf + (2 * c + 1) * 100_000, 1)
            tick(tf + (2 * c + 2) * 100_000, 0)
        for t in range(tf, tr, MS):
            tick(t)
        tick(tr, 1)
        for c in range(chatter):
            tick(tr + (2 * c + 1) * 100_000, 0)
            tick(tr + (2 * c + 2) * 100_000, 1)
    end = t0 + int(tips * period_ms * MS)
    for t in range(end, end + 6000 * MS, MS):
        tick(t)
    return reported.count(0)


def test_old_lgpio_debounce_drops_normal_tips():
    # A tipping-bucket reed switch closes for ~135 ms (Campbell TE525 data); 500 ms lost them all.
    assert lgpio_reported_falling_edges(0.5, 135, 4000, 20) == 0
    assert lgpio_reported_falling_edges(0.5, 600, 4000, 20) == 20  # only very slow sweeps count


@pytest.mark.parametrize("closure_ms", [20, 60, 135, 300])
def test_default_glitch_filter_keeps_every_tip(closure_ms):
    glitch = hw.RainSensor.__init__.__defaults__[1]
    assert glitch <= hw.MAX_GLITCH_FILTER
    assert lgpio_reported_falling_edges(glitch, closure_ms, 1000, 30, chatter=3) == 30


def test_tip_filter_ignores_chatter_but_keeps_close_tips():
    f = hw.TipFilter(0.5)
    edges = [0.0, 0.0001, 0.0003, 0.135, 0.1352, 1.0, 1.0002, 1.45, 1.6]
    assert [t for t in edges if f.accept(t)] == [0.0, 1.0, 1.6]


def test_tip_filter_uses_edge_time_not_delivery_time():
    # Two real tips 2 s apart, delivered back to back after a 5 s database stall: both count.
    f = hw.TipFilter(0.5)
    assert f.accept(100.0) and f.accept(102.0)


@pytest.fixture
def factory():
    f = MockFactory()
    yield f
    f.close()


def test_rain_sensor_sets_short_lgpio_filter_not_tip_gap(factory):
    tips = []
    sensor = hw.RainSensor(17, lambda: tips.append(1), bounce_time=0.5, pin_factory=factory)
    try:
        assert sensor._button.pin.bounce == pytest.approx(0.005)
        sensor2 = None
        sensor.close()
        sensor2 = hw.RainSensor(17, lambda: None, bounce_time=0.5, glitch_filter=0.5,
                                pin_factory=factory)
        assert sensor2._button.pin.bounce == pytest.approx(hw.MAX_GLITCH_FILTER)  # clamped
    finally:
        sensor.close()
        if sensor2:
            sensor2.close()


def test_rain_sensor_counts_pulses_and_suppresses_chatter(factory):
    tips = []
    sensor = hw.RainSensor(17, lambda: tips.append(1), bounce_time=0.05, pin_factory=factory)
    pin = factory.pin(17)
    try:
        for _ in range(3):
            for _ in range(4):  # closing chatter
                pin.drive_low()
                pin.drive_high()
            pin.drive_low()
            time.sleep(0.01)
            pin.drive_high()
            pin.drive_low()  # release chatter
            pin.drive_high()
            time.sleep(0.08)
        assert len(tips) == 3
        assert sensor.level() == 1
    finally:
        sensor.close()
