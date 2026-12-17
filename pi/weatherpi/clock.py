"""Is the system clock trustworthy yet? (The Pi Zero has no RTC.)

At boot the clock starts from the image's or timesyncd's last saved time, which can be hours
or months behind, and only jumps to the real time once NTP answers (WiFi may be down for a
long while, e.g. in the storm that knocked the power out). Rows written before that carry
wrong timestamps; the logger corrects them once the clock is synchronized or set (logger.py).

``local_midnight_utc()`` (start of "today") is shared by the dashboard and the agent, so the
two always agree on "rain today".

``synchronized()`` asks the kernel the same way ``timedatectl``'s "System clock
synchronized" does: adjtimex() returns TIME_ERROR while STA_UNSYNC is set. timesyncd clears it
when it syncs, and ``settimeofday`` (``date -s``, the Companion's /system/time) sets it again.
"""

import ctypes
import ctypes.util
import os
import time as _time
from datetime import UTC, datetime, time, tzinfo

from weatherpi import paths

TIME_ERROR = 5
TIMESYNC_FLAG = paths.ROOT / "run/systemd/timesync/synchronized"
_libc = None


def _adjtimex_state() -> int | None:
    global _libc
    try:
        if _libc is None:
            _libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
        # struct timex is < 256 bytes on every ABI (32/64-bit, time64); modes=0 (first field,
        # zeroed) makes this a pure read, allowed for any user.
        buf = ctypes.create_string_buffer(1024)
        state = _libc.adjtimex(buf)
    except (OSError, AttributeError):
        return None
    return None if state < 0 else int(state)


def synchronized() -> bool | None:
    """True once NTP has set the clock, False before, None if it can't be told."""
    if paths.FAKE:
        return True
    state = _adjtimex_state()
    if state is not None and state != TIME_ERROR:
        return True
    if os.path.exists(TIMESYNC_FLAG):
        return True
    return False if state == TIME_ERROR else None


def local_midnight_utc(now: datetime, tz: tzinfo | None = None) -> datetime:
    """Start of "today" in ``tz`` (default: the system's local timezone), as an aware UTC time.

    The midnight offset is resolved for midnight itself, not copied from ``now``, so the
    boundary is right on DST-change days too.
    """
    if tz is None:
        # The claim (and later admin changes) set the timezone while this service runs;
        # tzset() makes the C library re-read /etc/localtime. Not available on Windows.
        if hasattr(_time, "tzset"):
            _time.tzset()
        local_date = now.astimezone().date()
        # A naive datetime's .astimezone() asks the OS what the local offset was at that time.
        midnight = datetime.combine(local_date, time())
        return midnight.astimezone(UTC)
    local_date = now.astimezone(tz).date()
    return datetime.combine(local_date, time(), tzinfo=tz).astimezone(UTC)
