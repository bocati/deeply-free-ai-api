"""Crash-safe file writes for the JSON side stores.

`write_text` + `os.replace` swaps the directory entry but guarantees nothing about
the *data*: a power loss can leave a zero-length `key_profiles.json`, and losing
that file loses every key's device identity. Writing through a unique temporary,
flushing it to disk and only then renaming makes the swap a real commit.

The unique temporary name matters for a second reason: the awakening pool boots
keys on two worker threads, so two saves can run at once, and a shared
`<name>.tmp-<pid>` would let both truncate and rename the same file.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path


def atomic_write_text(path: Path, text: str) -> None:
    """Replace `path` with `text` so a reader sees either the old or the new file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    _fsync_directory(path.parent)


def _fsync_directory(directory: Path) -> None:
    """Commit the rename itself. Not supported on Windows, where it is a no-op."""
    try:
        fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)
