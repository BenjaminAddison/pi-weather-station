"""The single choke point for OS commands. Never uses a shell.

Everything in the agent that touches the OS (nmcli, tailscale, chpasswd, systemctl, ...) calls
`runner.run(argv, timeout, input)`. On the Pi that is `RealRunner`; with WEATHERPI_FAKE=1 it is
`weatherpi.agent.fakes.FakeOS`, a stateful in-memory imitation of the same commands.
"""

import logging
import os
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

log = logging.getLogger("weatherpi.agent")


@dataclass
class Result:
    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out

    @property
    def output(self) -> str:
        return (self.stdout + "\n" + self.stderr).strip()

    @property
    def missing(self) -> bool:
        """The command isn't installed."""
        return self.returncode == 127


class Runner(Protocol):
    def run(
        self, argv: Sequence[str], timeout: float = 30, input: str | None = None
    ) -> Result: ...


def _text(value: bytes | str | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value


def _out(value: bytes | str | None) -> str:
    """Command output as text with universal newlines (what text=True used to give)."""
    return _text(value).replace("\r\n", "\n").replace("\r", "\n")


class RealRunner:
    """subprocess.run with a fixed C locale (stable, parseable output).

    ``input`` goes to the command as UTF-8 bytes exactly as given (no newline translation on
    any platform: signed data must arrive byte for byte, D35); output is decoded as UTF-8."""

    def __init__(self) -> None:
        self._env = dict(os.environ, LC_ALL="C.UTF-8", LANG="C.UTF-8")

    def run(self, argv: Sequence[str], timeout: float = 30, input: str | None = None) -> Result:
        args = [str(a) for a in argv]
        try:
            proc = subprocess.run(
                args,
                input=None if input is None else input.encode("utf-8"),
                capture_output=True,
                timeout=timeout,
                env=self._env,
                check=False,
            )
        except FileNotFoundError:
            return Result(127, "", f"{args[0]}: command not found")
        except subprocess.TimeoutExpired as exc:
            return Result(-1, _out(exc.stdout), _out(exc.stderr), timed_out=True)
        except OSError as exc:
            return Result(126, "", f"{args[0]}: {exc}")
        stdout, stderr = _out(proc.stdout), _out(proc.stderr)
        if proc.returncode != 0:
            log.debug("%s -> %s: %s", args[0], proc.returncode, stderr.strip()[:200])
        return Result(proc.returncode, stdout, stderr)


def default_runner() -> Runner:
    from weatherpi import paths

    if paths.FAKE:
        from weatherpi.agent.fakes import FakeOS

        return FakeOS()
    return RealRunner()
