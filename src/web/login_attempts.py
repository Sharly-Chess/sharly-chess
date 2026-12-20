"""Limits the passwords that can be tried from one address."""

from time import monotonic

MAX_ATTEMPTS = 3
WAIT_SECONDS = 60.0

# The event and the account in this event.
type AccountKey = tuple[str, int]


class LoginAttempts:
    """The recent unsuccessful attempts to log in, by address and whatever the
    account: after three of them, the address has to wait a minute."""

    def __init__(self) -> None:
        self._attempts: dict[str, list[tuple[float, AccountKey]]] = {}

    def start(self, host: str, account: AccountKey) -> bool:
        """Count an attempt, and return whether it is allowed. An attempt
        counts before the password is verified, for attempts sent together to
        count as well. The attempts of an address are forgotten a minute after
        the last one."""
        now = monotonic()
        self._forget_old_attempts(now)
        attempts = self._attempts.setdefault(host, [])
        if len(attempts) >= MAX_ATTEMPTS:
            return False
        attempts.append((now, account))
        return True

    def succeed(self, host: str, account: AccountKey) -> None:
        """Forget the attempts of an address for an account. Those for the
        other accounts still count, so that logging in to one's own account
        gives no more attempts to guess the password of another."""
        self._attempts[host] = [
            attempt for attempt in self._attempts.get(host, []) if attempt[1] != account
        ]

    def clear(self) -> None:
        self._attempts.clear()

    def _forget_old_attempts(self, now: float) -> None:
        for host, attempts in list(self._attempts.items()):
            if not attempts or attempts[-1][0] <= now - WAIT_SECONDS:
                del self._attempts[host]


login_attempts = LoginAttempts()
