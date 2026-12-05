"""Shared SQLite setup for the hub's stores."""

import sqlite3


def connect(path: str) -> sqlite3.Connection:
    """A thread-shareable connection returning ``sqlite3.Row`` rows.

    File databases use WAL with ``synchronous=NORMAL``: no fsync per commit,
    which suits the many small writes (such as chat progress) the hub makes.
    Callers serialize access with their own lock.
    """
    connection = sqlite3.connect(path, check_same_thread=False)
    connection.row_factory = sqlite3.Row
    if path != ":memory:":
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
    return connection
