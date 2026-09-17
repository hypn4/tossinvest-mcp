"""Opt-in, local SQLite token sharing. Never fall back to uncoordinated issuance.

A write transaction covers reading, issuing and storing a token across processes.
Lock contention yields to the event loop rather than blocking it. Keep the database
in a trusted local directory, not on a network filesystem or a shared public path.
"""

from __future__ import annotations

import asyncio
import math
import os
import sqlite3
import stat
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path


class TokenLease:
    def __init__(self, connection: sqlite3.Connection, key: str) -> None:
        self._connection = connection
        self._key = key

    def read(self) -> tuple[str, float] | None:
        row = self._connection.execute(
            "SELECT access_token, expires_at FROM oauth_tokens WHERE cache_key = ?",
            (self._key,),
        ).fetchone()
        if row is None:
            return None
        token, expires_at = row
        if (
            not isinstance(token, str)
            or not token.strip()
            or not isinstance(expires_at, (int, float))
            or not math.isfinite(expires_at)
        ):
            raise ValueError("Invalid entry in shared OAuth token cache")
        return token, float(expires_at)

    def store(self, token: str, expires_at: float) -> None:
        self._connection.execute(
            "INSERT INTO oauth_tokens(cache_key, access_token, expires_at) VALUES (?, ?, ?) "
            "ON CONFLICT(cache_key) DO UPDATE SET "
            "access_token = excluded.access_token, expires_at = excluded.expires_at",
            (self._key, token, expires_at),
        )


class SharedTokenCache:
    def __init__(self, path: str, key: str) -> None:
        self._path = Path(path).expanduser()
        self._key = key

    def _connect(self) -> sqlite3.Connection:
        path = self._path
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        if path.is_symlink():
            raise ValueError("OAuth token cache must not be a symlink")
        if os.name == "posix":
            parent = path.parent.stat()
            if parent.st_uid != os.getuid() or parent.st_mode & 0o022:
                raise PermissionError(
                    "OAuth token cache needs an owner-controlled directory"
                )
        descriptor = os.open(
            path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600
        )
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError(
                    "OAuth token cache must be a regular, non-hardlinked file"
                )
            if os.name == "posix" and (
                info.st_uid != os.getuid() or info.st_mode & 0o077
            ):
                raise PermissionError(
                    "OAuth token cache must be owned by you with mode 0600"
                )
        finally:
            os.close(descriptor)
        return sqlite3.connect(path, timeout=0, isolation_level=None)

    @asynccontextmanager
    async def locked(self, *, timeout: float) -> AsyncIterator[TokenLease]:
        connection = self._connect()
        deadline = time.monotonic() + timeout
        try:
            while True:
                try:
                    connection.execute("BEGIN IMMEDIATE")
                    break
                except sqlite3.OperationalError as exc:
                    code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
                    if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                        raise
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(
                            "Timed out waiting for shared OAuth token cache"
                        ) from exc
                    await asyncio.sleep(min(0.05, remaining))
            connection.execute(
                "CREATE TABLE IF NOT EXISTS oauth_tokens ("
                "cache_key TEXT PRIMARY KEY, access_token TEXT NOT NULL, "
                "expires_at REAL NOT NULL)"
            )
            yield TokenLease(connection, self._key)
            connection.commit()
        finally:
            # Closing also rolls back an interrupted/failed issuance and releases its lock.
            connection.close()
