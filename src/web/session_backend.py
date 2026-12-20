"""Custom server-side session backend that skips redundant DB writes.

Litestar's default ServerSideSessionBackend writes session data to the store
on **every** HTTP response, even when the session dict was never modified.
With many concurrent clients polling via HTMX, this creates massive write
contention on the SQLite session database and leads to "database is locked"
errors.

This backend records a hash of the session data when it is loaded and
compares it before writing.  If the data hasn't changed, the write is
skipped entirely, eliminating the vast majority of session-DB writes for
read-only requests (screen polling, 304 responses, etc.).
"""

import secrets
from hashlib import sha256
from time import monotonic
from typing import Any, ClassVar, cast

from litestar.connection import ASGIConnection
from litestar.datastructures import MutableScopeHeaders, Cookie
from litestar.middleware.session.server_side import ServerSideSessionBackend
from litestar.types import Message, ScopeSession
from litestar.utils.dataclass import extract_dataclass_items
from litestar.types.empty import Empty

from common.logger import get_logger


logger = get_logger()
_SESSION_HASH_KEY = '_sharly_session_hash'
_NEW_SESSION_ID_KEY = '_sharly_new_session_id'
_REPLACED_ID_SECONDS = 60.0


def renew_session_id(connection: ASGIConnection) -> None:
    """Continue the session under a new identifier, unknown to anyone who
    knew the one it had so far."""
    cast(dict[str, Any], connection.scope)[_NEW_SESSION_ID_KEY] = secrets.token_hex(32)


class SkipUnchangedSessionBackend(ServerSideSessionBackend):
    """A session backend that avoids writing to the store when the session
    data did not change during the request lifecycle."""

    # When each identifier was replaced by another. The requests under way at
    # that time still carry the old one, and their answers must neither bring
    # it back to the browser nor store anything under it.
    _replaced_ids: ClassVar[dict[str, float]] = {}

    @classmethod
    def _replace_id(cls, session_id: str) -> None:
        now = monotonic()
        for old_id, replaced_at in list(cls._replaced_ids.items()):
            if replaced_at <= now - _REPLACED_ID_SECONDS:
                del cls._replaced_ids[old_id]
        cls._replaced_ids[session_id] = now

    @classmethod
    def _is_replaced_id(cls, session_id: str) -> bool:
        replaced_at = cls._replaced_ids.get(session_id)
        return (
            replaced_at is not None and monotonic() - replaced_at < _REPLACED_ID_SECONDS
        )

    def get_session_id(self, connection: ASGIConnection) -> str:
        session_id = connection.cookies.get(self.config.key)
        if not session_id or session_id == 'null':
            session_id = connection.get_session_id()
            if not session_id:
                session_id = self.generate_session_id()
                src: str = (
                    f'{connection.client.host}:{connection.client.port}'
                    if connection.client
                    else 'unknown'
                )
                dst: str = f'{connection.headers.get("host")}{connection.url.path}'
                logger.debug(
                    'New session for %s to %s (agent: %s)',
                    src,
                    dst,
                    connection.headers.get('user-agent'),
                )
        return session_id

    async def load_from_connection(self, connection: ASGIConnection) -> dict[str, Any]:
        """Load session data and store a hash of the original state in the connection scope."""
        data = await super().load_from_connection(connection)
        # Store a fingerprint of the loaded data so we can detect changes later.
        # Cast to dict because at runtime ASGI scopes are plain dicts, but
        # Litestar types them as TypedDict which forbids dynamic keys.
        cast(dict[str, Any], connection.scope)[_SESSION_HASH_KEY] = _hash_session(data)
        return data

    async def store_in_message(
        self,
        scope_session: ScopeSession,
        message: Message,
        connection: ASGIConnection,
    ) -> None:
        """Only persist to the store when session data actually changed."""
        if message['type'] != 'http.response.start':
            # Not the right ASGI message; nothing to do.
            return

        scope = connection.scope
        store = self.config.get_store_from_app(scope['app'])
        headers = MutableScopeHeaders.from_message(message)
        session_id = self.get_session_id(connection)
        new_session_id = cast(dict[str, Any], scope).get(_NEW_SESSION_ID_KEY)
        if new_session_id is None and self._is_replaced_id(session_id):
            return

        cookie_params = dict(
            extract_dataclass_items(
                self.config, exclude_none=True, include=Cookie.__dict__.keys()
            )
        )

        if scope_session is Empty:
            # Session was explicitly cleared — delete from store.
            await self.delete(session_id, store=store)
            headers.add(
                'Set-Cookie',
                Cookie(
                    value='null', key=self.config.key, expires=0, **cookie_params
                ).to_header(header=''),
            )
        else:
            # Check whether the session actually changed.
            original_hash = cast(dict[str, Any], scope).get(_SESSION_HASH_KEY)
            current_hash = _hash_session(scope_session)

            if new_session_id is not None:
                self._replace_id(session_id)
                await self.delete(session_id, store=store)
                session_id = new_session_id

            if original_hash != current_hash or new_session_id is not None:
                # Session was modified — persist to the store.
                serialised_data = self.serialize_data(scope_session, scope)
                await self.set(session_id=session_id, data=serialised_data, store=store)

            # Always refresh the cookie (keeps expiry date updated).
            headers.add(
                'Set-Cookie',
                Cookie(
                    value=session_id, key=self.config.key, **cookie_params
                ).to_header(header=''),
            )


def _hash_session(data: ScopeSession) -> str:
    """Compute a deterministic hash of session data for change detection."""
    if data is Empty or data is None:
        return ''
    if not isinstance(data, dict):
        return sha256(repr(data).encode()).hexdigest()
    # Use repr for a quick deterministic serialisation of a dict.
    # Sorting keys ensures deterministic ordering.
    return sha256(repr(sorted(data.items())).encode()).hexdigest()
