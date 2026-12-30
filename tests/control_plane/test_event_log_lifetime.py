"""The collaboration writer owns its append descriptor for exactly its lifetime."""
import gc
import os

import pytest

from herdr_engineering.control_plane import logfile_lock
from herdr_engineering.control_plane.collab import FileEventLog


def test_abandoned_writer_releases_descriptor_and_repair_lock(tmp_path):
    path = str(tmp_path / "log")
    writer = FileEventLog(path)
    writer.record_required({"id": 1})
    fd = writer._fd
    cycle = [writer]
    cycle.append(cycle)
    del writer, cycle
    gc.collect()
    with pytest.raises(OSError):
        os.fstat(fd)
    lock = logfile_lock.acquire(path, exclusive=True)
    lock.release()


def test_explicit_close_cannot_write_through_recycled_descriptor(tmp_path):
    writer = FileEventLog(str(tmp_path / "log"))
    writer.close()
    with (tmp_path / "other").open("wb") as other:
        writer.close()
        with pytest.raises(OSError):
            writer.record_required({"id": 1})
        del writer
        gc.collect()
        assert os.fstat(other.fileno()).st_size == 0
