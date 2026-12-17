"""DS18B20 reads (bug: 85.000 C power-on values and all-zero reads went into the averages)."""

from hypothesis import given
from hypothesis import strategies as st

from weatherpi import hw

GOOD = "72 01 4b 46 7f ff 0e 10 57 : crc=57 YES\n72 01 4b 46 7f ff 0e 10 57 t=23125\n"


def test_good_read():
    assert hw.parse_w1_slave(GOOD) == 23.125


def test_negative_read():
    text = "5e ff 4b 46 7f ff 02 10 b4 : crc=b4 YES\n5e ff 4b 46 7f ff 02 10 b4 t=-10125\n"
    assert hw.parse_w1_slave(text) == -10.125


def test_crc_failure():
    assert hw.parse_w1_slave(GOOD.replace("YES", "NO")) is None


def test_power_on_reset_value_rejected():
    text = "50 05 4b 46 7f ff 0c 10 1c : crc=1c YES\n50 05 4b 46 7f ff 0c 10 1c t=85000\n"
    assert hw.parse_w1_slave(text) is None


def test_all_zero_scratchpad_rejected():
    text = "00 00 00 00 00 00 00 00 00 : crc=00 YES\n00 00 00 00 00 00 00 00 00 t=0\n"
    assert hw.parse_w1_slave(text) is None


def test_out_of_range_rejected():
    assert hw.parse_w1_slave(GOOD.replace("t=23125", "t=-127000")) is None
    assert hw.parse_w1_slave(GOOD.replace("t=23125", "t=126000")) is None


def test_garbage_and_truncated():
    for text in ("", "YES", GOOD.splitlines()[0], GOOD.replace("t=23125", "t=abc"),
                 GOOD.replace("t=23125", "t=")):
        assert hw.parse_w1_slave(text) is None


@given(st.text())
def test_never_raises_and_stays_in_range(text):
    value = hw.parse_w1_slave(text)
    assert value is None or hw.TEMP_MIN_C <= value <= hw.TEMP_MAX_C


@given(st.integers(min_value=-55000, max_value=125000))
def test_every_valid_temperature_parses(milli):
    text = f"aa bb 4b 46 7f ff 0e 10 57 : crc=57 YES\naa bb 4b 46 7f ff 0e 10 57 t={milli}\n"
    expected = None if milli == 85000 else milli / 1000.0
    assert hw.parse_w1_slave(text) == expected


def test_read_temperature_retries_past_a_bad_read(tmp_path, monkeypatch):
    dev = tmp_path / "28-000000000001"
    dev.mkdir()
    slave = dev / "w1_slave"
    reads = iter([GOOD.replace("t=23125", "t=85000").replace("YES", "YES"), GOOD])

    real_open = open

    def fake_open(path, *a, **kw):
        if str(path) == str(slave):
            slave.write_text(next(reads))
        return real_open(path, *a, **kw)

    monkeypatch.setattr(hw.paths, "FAKE", False)
    monkeypatch.setattr(hw, "W1_GLOB", str(tmp_path / "28-*/w1_slave"))
    monkeypatch.setattr(hw.time, "sleep", lambda s: None)
    monkeypatch.setattr("builtins.open", fake_open)
    slave.write_text("")
    assert hw.read_temperature() == 23.125
