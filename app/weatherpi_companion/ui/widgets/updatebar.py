"""The "a newer WeatherPi Companion is available" bar above every page (D29)."""

from __future__ import annotations

from typing import Any

from PySide6.QtWidgets import QFrame, QHBoxLayout, QPushButton, QWidget

from .. import desktop
from ..style import label, set_role

UPDATE_STEPS = ("The download page is open in your browser. Download WeatherPi-Companion-Setup "
                "(the .exe) and run it: it updates the app in place and keeps your WeatherPi's keys and "
                "backups. Then open the app again.")


class UpdateBar(QFrame):
    """Hidden until :meth:`show_update` gets an available update. "Not now" hides it for
    this run of the app."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("UpdateBar")
        self.info: Any = None
        self.dismissed = False
        row = QHBoxLayout(self)
        row.setContentsMargins(16, 8, 12, 8)
        row.setSpacing(10)
        self.text = label("", wrap=True)
        row.addWidget(self.text, 1)
        self.download_button = QPushButton("Download update", self)
        set_role(self.download_button, "primary")
        self.download_button.clicked.connect(self.download)
        row.addWidget(self.download_button)
        self.later_button = QPushButton("Not now", self)
        self.later_button.clicked.connect(self.dismiss)
        row.addWidget(self.later_button)
        self.hide()

    def show_update(self, info: Any) -> None:
        self.info = info
        if info is None or not info.available or self.dismissed:
            self.hide()
            return
        self.text.setText(f"A newer WeatherPi Companion is available: version {info.latest} "
                          f"(you have {info.current}).")
        self.show()

    def download(self) -> None:
        if self.info is not None:
            desktop.open_url(self.info.url)
        self.text.setText(UPDATE_STEPS)
        self.download_button.hide()
        self.later_button.setText("Close")

    def dismiss(self) -> None:
        self.dismissed = True
        self.hide()
