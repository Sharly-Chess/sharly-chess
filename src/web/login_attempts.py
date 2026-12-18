"""Limits the passwords that can be tried from one address."""

from time import monotonic

MAX_ATTEMPTS = 3
WAIT_SECONDS = 60.0


class LoginAttempts:
    """The recent unsuccessful attempts to log in, by address and whatever the
    account: after three of them, the address has to wait a minute."""

    def __init__(self) -> None:
        self._attempts: dict[str, list[float]] = {}

    def start(self, host: str) -> bool:
        """Count an attempt, and return whether it is allowed. An attempt
        counts before the password is verified, for attempts sent together to
        count as well. The attempts of an address are forgotten a minute after
        the last one."""
        now = monotonic()
        self._forget_old_attempts(now)
        times = self._attempts.setdefault(host, [])
        if len(times) >= MAX_ATTEMPTS:
            return False
        times.append(now)
        return True

    def succeed(self, host: str) -> None:
        self._attempts.pop(host, None)

    def clear(self) -> None:
        self._attempts.clear()

    def _forget_old_attempts(self, now: float) -> None:
        for host, times in list(self._attempts.items()):
            if not times or times[-1] <= now - WAIT_SECONDS:
                del self._attempts[host]


login_attempts = LoginAttempts()
