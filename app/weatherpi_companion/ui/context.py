"""``AppContext``: what every section shares (docs/companion-app.md, "Section contract")."""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..flows import HostEnv, SetupSession


@dataclass
class AppContext:
    """Shared by all sections.

    ``home`` is the app data folder, ``env`` the host environment (fakes in tests),
    ``session`` the :class:`SetupSession` shared by ``tester`` and ``setup`` (created on
    first use with :meth:`ensure_session`), and :meth:`go` switches the shell to another
    section.
    """

    home: Path
    env: HostEnv
    session: SetupSession | None = None
    #: set by the shell; ``go(section_id)`` calls it
    navigator: Callable[[str], None] | None = None
    #: hints passed between sections, e.g. ``{"setup_start": 5}`` from tester to setup
    hints: dict[str, Any] = field(default_factory=dict)
    #: tests can replace how a session is made
    session_factory: Callable[[HostEnv], SetupSession] = SetupSession
    #: D29: ``updates.check_for_update`` (set by ``run()``); None means the app never asks
    #: GitHub (tests, unless they set a fake)
    update_checker: Callable[[], Any] | None = None
    #: the last successful check (an ``updates.UpdateInfo``), shared by the banner and Settings
    update_info: Any = None
    #: D32/D33: makes a ``host.station_update.StationUpdateService`` (set by ``run()``); None
    #: means no station updates from this copy (tests, unless they set a fake)
    station_update: Callable[[], Any] | None = None
    #: the newest ``pi-v*`` release found (a ``PiRelease``), once Settings has looked
    pi_release: Any = None

    def go(self, section_id: str) -> None:
        if self.navigator is not None:
            self.navigator(section_id)

    def ensure_session(self) -> SetupSession:
        if self.session is None:
            self.session = self.session_factory(self.env)
        return self.session

    def reset_session(self) -> SetupSession:
        """A fresh session (e.g. when re-running the check for another Pi)."""
        if self.session is not None:
            with contextlib.suppress(Exception):
                self.session.close()
        self.session = None
        self.hints.pop("setup_start", None)
        return self.ensure_session()
