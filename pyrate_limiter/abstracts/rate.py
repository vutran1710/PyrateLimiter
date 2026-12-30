"""Unit classes that deals with rate, item & duration"""

from enum import Enum
from typing import Optional, Union


class Duration(Enum):
    """Interval helper class"""

    SECOND = 1000
    MINUTE = 1000 * 60
    HOUR = 1000 * 60 * 60
    DAY = 1000 * 60 * 60 * 24
    WEEK = 1000 * 60 * 60 * 24 * 7

    # `_value_` is the plain attribute behind Enum's `value` property: the
    # same number without the descriptor lookup on every arithmetic call.
    def __mul__(self, mutiplier: float) -> int:
        return int(self._value_ * mutiplier)

    def __rmul__(self, multiplier: float) -> int:
        return self.__mul__(multiplier)

    def __add__(self, another_duration: Union["Duration", int]) -> int:
        return self._value_ + int(another_duration)

    def __radd__(self, another_duration: Union["Duration", int]) -> int:
        return self.__add__(another_duration)

    def __int__(self) -> int:
        return self._value_

    def __eq__(self, duration: object) -> bool:
        if not isinstance(duration, (Duration, int)):
            return NotImplemented

        return self._value_ == int(duration)

    def __hash__(self) -> int:
        # Equal to its value in milliseconds (see __eq__), so it hashes like it
        return hash(self._value_)

    @staticmethod
    def readable(value: int) -> str:
        if value < 1000:
            return f"{value}ms"

        for unit, shorten, ratio in _READABLE_NOTES:
            decimal_value = value / unit

            # Rounded to one decimal, 59,999 ms is 60.0s, a whole minute: it is read in the unit above
            if round(decimal_value, 1) < ratio:
                return f"{decimal_value:0.1f}{shorten}"  # noqa: E231

        return f"{value / Duration.WEEK._value_:0.1f}w"  # noqa: E231


# Each unit in ms, its suffix and how many of it make the unit above
_READABLE_NOTES = tuple(
    (note.value, shorten, larger.value / note.value)
    for note, shorten, larger in (
        (Duration.SECOND, "s", Duration.MINUTE),
        (Duration.MINUTE, "m", Duration.HOUR),
        (Duration.HOUR, "h", Duration.DAY),
        (Duration.DAY, "d", Duration.WEEK),
    )
)


class RateItem:
    """RateItem is a wrapper for bucket to work with"""

    name: str
    weight: int
    timestamp: int

    def __init__(self, name: str, timestamp: int, weight: int = 1):
        self.name = name
        self.timestamp = timestamp
        self.weight = weight

    def __str__(self) -> str:
        return f"RateItem(name={self.name}, weight={self.weight}, timestamp={self.timestamp})"


class Rate:
    """Rate definition.

    Args:
        limit: Number of requests allowed within ``interval``
        interval: Time interval, in miliseconds
        burst: How many units may be spent at once. Only the constant-state
            algorithms (``GCRA``, ``TokenBucket``) read it; the window
            algorithms admit up to ``limit`` per window regardless. Defaults to
            ``limit``, which is classic token-bucket behaviour - a full bucket
            at rest. ``burst=1`` makes the output perfectly smooth.
    """

    limit: int
    interval: int
    burst: int

    def __init__(
        self,
        limit: int,
        interval: Union[int, Duration],
        burst: Optional[int] = None,
    ):
        self.limit = limit
        self.interval = int(interval)
        self.burst = limit if burst is None else burst
        assert self.interval
        assert self.limit
        assert self.burst >= 1, "Rate's burst must be >= 1"

    def __str__(self) -> str:
        suffix = f", burst={self.burst}" if self.burst != self.limit else ""
        return f"limit={self.limit}/{Duration.readable(self.interval)}{suffix}"  # noqa: E231

    def __repr__(self) -> str:
        suffix = f", burst={self.burst}" if self.burst != self.limit else ""
        return f"limit={self.limit}/{self.interval}{suffix}"  # noqa: E231
