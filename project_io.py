"""Native project I/O shared by the editor and scripting API."""

import json
import os
from pathlib import Path
import tempfile


class ProjectChangedError(OSError):
    """The target changed while it was being read or prepared for saving."""


def file_signature(path):
    stat = os.stat(path)
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def read_project(path):
    before = file_signature(path)
    with open(path, encoding="utf-8-sig") as stream:
        data = json.load(stream)
    if file_signature(path) != before:
        raise ProjectChangedError("The project changed while it was being read.")
    return data, before


def atomic_save(path, data, *, expected=None):
    """Write beside the destination and replace it only after a complete flush."""
    path = Path(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.name}.", suffix=".tmp", delete=False) as stream:
            temporary = stream.name
            json.dump(data, stream, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        if expected is not None:
            try:
                current = file_signature(path)
            except FileNotFoundError:
                current = None
            if current != expected:
                raise ProjectChangedError("The project on disk changed. Save to a different file.")
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
    return file_signature(path)
