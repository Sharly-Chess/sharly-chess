"""Limits the passwords that can be tried from one address for one account."""

from collections import defaultdict, deque
from time import monotonic

MAX_ATTEMPTS = 10
PERIOD_SECONDS = 300.0

# Attempts are counted per address and account, so that nobody can keep the
# holder of an account out from another computer.
type AttemptKey = tuple[str, str, int]


class LoginAttempts:
    """The recent unsuccessful attempts to log in."""

    def __init__(self) -> None:
        self._attempts: defaultdict[AttemptKey, deque[float]] = defaultdict(deque)

    def start(self, key: AttemptKey) -> bool:
        """Count an attempt, and return whether it is allowed. An attempt
        counts before the password is verified, for attempts sent together to
        count as well."""
        now = monotonic()
        self._forget_old_attempts(now)
        if len(self._attempts[key]) >= MAX_ATTEMPTS:
            return False
        self._attempts[key].append(now)
        return True

    def succeed(self, key: AttemptKey) -> None:
        self._attempts.pop(key, None)

    def clear(self) -> None:
        self._attempts.clear()

    def _forget_old_attempts(self, now: float) -> None:
        for key, times in list(self._attempts.items()):
            while times and times[0] <= now - PERIOD_SECONDS:
                times.popleft()
            if not times:
                del self._attempts[key]


login_attempts = LoginAttempts()
