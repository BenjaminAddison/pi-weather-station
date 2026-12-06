"""D29: the update bar on every page and the check on Home > Settings."""

from __future__ import annotations

import pytest

from weatherpi_companion import __version__
from weatherpi_companion.ui.app import MainWindow
from weatherpi_companion.ui.widgets.updatebar import UpdateBar
from weatherpi_companion.updates import UpdateCheckError, UpdateInfo

from .fakes import FakeAgent
from .test_ui_fakes import make_ctx, record_opened, wait_idle
from .test_ui_home import make_home

PAGE = "https://github.com/example/pi-weather-station/releases/tag/v9.9.9"
NEWER = UpdateInfo(__version__, "9.9.9", PAGE)
SAME = UpdateInfo(__version__, __version__, PAGE)


@pytest.fixture(autouse=True)
def opened(monkeypatch):
    return record_opened(monkeypatch)


def counting(result):
    calls = []

    def checker():
        calls.append(1)
        if isinstance(result, BaseException):
            raise result
        return result

    return checker, calls


# --------------------------------------------------------------------------- bar


def test_bar_hidden_until_an_update(qtbot):
    bar = UpdateBar()
    qtbot.addWidget(bar)
    bar.show_update(SAME)
    assert bar.isHidden()
    bar.show_update(NEWER)
    assert not bar.isHidden() and "9.9.9" in bar.text.text() and __version__ in bar.text.text()


def test_bar_download_opens_release_page_and_explains(qtbot, opened):
    bar = UpdateBar()
    qtbot.addWidget(bar)
    bar.show_update(NEWER)
    bar.download_button.click()
    assert opened == [PAGE]
    assert "run it" in bar.text.text() and bar.download_button.isHidden()
    assert bar.later_button.text() == "Close"


def test_bar_not_now_stays_hidden(qtbot):
    bar = UpdateBar()
    qtbot.addWidget(bar)
    bar.show_update(NEWER)
    bar.later_button.click()
    bar.show_update(NEWER)
    assert bar.isHidden()


# --------------------------------------------------------------------------- shell


def test_window_checks_once_at_start_and_shows_bar(qtbot, app_data):
    ctx, _, _ = make_ctx(app_data)
    ctx.update_checker, calls = counting(NEWER)
    w = MainWindow(ctx)
    qtbot.addWidget(w)
    w.show()
    wait_idle()
    assert calls == [1] and ctx.update_info is NEWER and not w.update_bar.isHidden()


def test_window_offline_check_is_quiet(qtbot, app_data):
    ctx, _, _ = make_ctx(app_data)
    ctx.update_checker, calls = counting(UpdateCheckError("offline"))
    w = MainWindow(ctx)
    qtbot.addWidget(w)
    w.show()
    wait_idle()
    assert calls == [1] and ctx.update_info is None and w.update_bar.isHidden()


def test_window_without_checker_never_checks(qtbot, app_data):
    ctx, _, _ = make_ctx(app_data)
    w = MainWindow(ctx)
    qtbot.addWidget(w)
    wait_idle()
    assert ctx.update_info is None and w.update_bar.isHidden()


def test_only_mode_skips_the_check(qtbot, app_data):
    ctx, _, _ = make_ctx(app_data)
    ctx.update_checker, calls = counting(NEWER)
    w = MainWindow(ctx, only="tester")
    qtbot.addWidget(w)
    wait_idle()
    assert calls == []


# --------------------------------------------------------------------------- home settings


def test_settings_check_finds_update_and_downloads(qtbot, app_data, opened):
    sec = make_home(qtbot, app_data, FakeAgent())
    sec.ctx.update_checker, calls = counting(NEWER)
    sec.show_page("settings")
    assert sec.update_download_button.isHidden()
    sec.update_check_button.click()
    wait_idle()
    assert calls == [1] and "9.9.9 is available" in sec.update_state.text()
    assert not sec.update_download_button.isHidden() and sec.update_check_button.isEnabled()
    sec.update_download_button.click()
    assert opened[-1] == PAGE and "run it" in sec.update_state.text()


def test_settings_check_up_to_date(qtbot, app_data):
    sec = make_home(qtbot, app_data, FakeAgent())
    sec.ctx.update_checker, _ = counting(SAME)
    sec.update_check_button.click()
    wait_idle()
    assert "latest version" in sec.update_state.text() and sec.update_download_button.isHidden()


def test_settings_check_offline(qtbot, app_data):
    sec = make_home(qtbot, app_data, FakeAgent())
    sec.ctx.update_checker, _ = counting(UpdateCheckError("offline"))
    sec.update_check_button.click()
    wait_idle()
    assert "Couldn't check" in sec.update_state.text() and sec.update_check_button.isEnabled()


def test_settings_shows_the_start_up_result(qtbot, app_data):
    sec = make_home(qtbot, app_data, FakeAgent())
    sec.ctx.update_info = NEWER
    sec.show_page("settings")
    assert "9.9.9 is available" in sec.update_state.text()
    assert not sec.update_download_button.isHidden()
