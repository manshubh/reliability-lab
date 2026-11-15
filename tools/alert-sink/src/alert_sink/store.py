"""One file of records, as JSON Lines: one JSON object per line."""

import errno
import json
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from alert_sink.records import parse_time


def to_line(record: dict[str, Any]) -> str:
    return json.dumps(record, separators=(",", ":")) + "\n"


class Store:
    """Appends records to a file and reads them back.

    `_end` is where the last stored line ends. It moves only once new lines
    are safely on disk, and nothing past it is ever read.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._end = 0
        with path.open("a+b") as file:
            file.seek(0)
            for line in file:
                if line.endswith(b"\n"):
                    self._end += len(line)
            # A process killed while writing leaves half a line. Its sender
            # never got an answer, so it sends that alert again.
            file.truncate(self._end)

    def append(self, records: list[dict[str, Any]]) -> None:
        """Store records, all or none. Once this returns, they are on disk."""
        data = "".join(to_line(record) for record in records).encode()
        # Unbuffered, because closing a file writes what is left in its
        # buffer: after a failed write, that would undo the truncate.
        with self._lock, self._path.open("r+b", buffering=0) as file:
            try:
                file.seek(self._end)
                rest = data
                while rest:
                    rest = rest[file.write(rest) :]
                os.fsync(file.fileno())
            except OSError:
                file.truncate(self._end)
                raise
            self._end += len(data)

    def read(self, since: datetime | None = None) -> bytes:
        """Return the stored lines, or only those received since a time."""
        end, lines = self._end, []
        with self._path.open("rb") as file:
            while file.tell() < end:
                line = file.readline()
                if since is None or parse_time(json.loads(line)["received_at"]) >= since:
                    lines.append(line)
        return b"".join(lines)

    def check(self) -> None:
        """Raise OSError if a record couldn't be written now."""
        with self._path.open("r+b") as file:
            if os.fstatvfs(file.fileno()).f_bavail == 0:
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
