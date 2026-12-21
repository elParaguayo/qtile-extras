# Copyright (c) 2022 elParaguayo
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in
# all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
import os
import stat
from importlib import reload
from pathlib import Path
from types import SimpleNamespace

import pytest
from libqtile.bar import Bar
from libqtile.config import Screen
from libqtile.confreader import Config

import qtile_extras
import qtile_extras.resources.visualiser.cava_draw as cava_draw
from qtile_extras.widget.visualiser import Visualiser, _ensure_private_fifo
from test.helpers import Retry


@pytest.fixture(scope="function")
def visualiser(monkeypatch):
    monkeypatch.setattr("qtile_extras.widget.visualiser.os.kill", lambda *args: True)
    reload(qtile_extras)

    class GlobalMenuConfig(Config):
        screens = [
            Screen(
                top=Bar(
                    [qtile_extras.widget.Visualiser(cava_path="/not/installed")],
                    50,
                ),
            )
        ]

    yield GlobalMenuConfig


@Retry(ignore_exceptions=(AssertionError,))
def assert_length(manager, width):
    assert manager.c.widget["visualiser"].info()["width"] == width

    out = manager.c.widget["visualiser"].eval("self._toggling")
    assert out == "False"


def test_visualiser(manager_nospawn, visualiser):
    manager_nospawn.start(visualiser)
    assert_length(manager_nospawn, 100)

    manager_nospawn.c.widget["visualiser"].stop()
    assert_length(manager_nospawn, 0)

    manager_nospawn.c.widget["visualiser"].start()
    assert_length(manager_nospawn, 100)

    manager_nospawn.c.widget["visualiser"].toggle()
    assert_length(manager_nospawn, 0)

    manager_nospawn.c.widget["visualiser"].toggle()
    assert_length(manager_nospawn, 100)


def test_visualiser_paths_use_runtime_dir_and_fallback(monkeypatch, tmp_path):
    """Ensure mmap and pipe paths honour XDG_RUNTIME_DIR and avoid /tmp by default."""
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_dir))

    shm_path, lock_path = cava_draw._mmap_paths()
    pipe_path = cava_draw._pipe_path()

    assert shm_path == runtime_dir / "qtile-extras" / "visualiser" / "shm.mmap"
    assert lock_path == runtime_dir / "qtile-extras" / "visualiser" / "lock.mmap"
    assert pipe_path == runtime_dir / "qtile-extras" / "visualiser" / "cava.pipe"

    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    assert not str(cava_draw._visualiser_dir()).startswith("/tmp")


@pytest.mark.parametrize("bad_mode", [0o100664, 0o100646])
def test_open_private_mmap_rejects_group_or_world_writable(monkeypatch, tmp_path, bad_mode):
    """Reject mmap files that are group- or world-writable and close the fd."""
    target = tmp_path / "shm.mmap"
    target.write_bytes(b"\x00" * 16)

    real_fstat = os.fstat
    real_close = os.close
    closed = []

    def fake_fstat(fd):
        st = real_fstat(fd)
        return SimpleNamespace(st_uid=st.st_uid, st_mode=bad_mode)

    def tracking_close(fd):
        closed.append(fd)
        return real_close(fd)

    monkeypatch.setattr(os, "fstat", fake_fstat)
    monkeypatch.setattr(os, "close", tracking_close)

    with pytest.raises(PermissionError):
        cava_draw._open_private_mmap(target, size=16)

    assert len(closed) == 1


def test_open_private_mmap_rejects_foreign_owner(monkeypatch, tmp_path):
    """Reject mmap files owned by another UID."""
    target = tmp_path / "lock.mmap"
    target.write_bytes(b"\x00")

    real_fstat = os.fstat
    foreign_uid = os.getuid() + 1000

    def fake_fstat(fd):
        st = real_fstat(fd)
        return SimpleNamespace(st_uid=foreign_uid, st_mode=st.st_mode)

    monkeypatch.setattr(os, "fstat", fake_fstat)

    with pytest.raises(PermissionError):
        cava_draw._open_private_mmap(target, size=1)


def test_ensure_private_fifo_rejects_regular_file(tmp_path):
    """Reject pre-existing non-FIFO entries at the pipe path."""
    regular = tmp_path / "cava.pipe"
    regular.write_text("not a fifo", encoding="utf-8")

    with pytest.raises(PermissionError):
        _ensure_private_fifo(regular)


def test_ensure_private_fifo_creates_private_pipe(tmp_path):
    """Create a 0600 FIFO inside a 0700 parent directory."""
    pipe_path = tmp_path / "sub" / "cava.pipe"

    _ensure_private_fifo(pipe_path)

    st = os.lstat(pipe_path)
    assert stat.S_ISFIFO(st.st_mode)
    assert stat.S_IMODE(st.st_mode) == 0o600
    assert stat.S_IMODE(pipe_path.parent.stat().st_mode) == 0o700


def test_start_aborts_on_untrusted_fifo(tmp_path, caplog):
    """Do not spawn cava or draw_cava if FIFO validation fails."""
    widget = Visualiser.__new__(Visualiser)
    widget.cava_pipe = str(tmp_path / "cava.pipe")
    widget._starting = False
    widget.cava_path = "/usr/bin/cava"
    widget.config_file = SimpleNamespace(name=str(tmp_path / "cava.conf"))
    widget._config_length = 100
    widget.bar_height = 20
    widget.bars = 8
    widget.spacing = 2
    widget.bar_colour = "#ffffff"
    widget.invert = False
    widget.qtile = SimpleNamespace(spawn=pytest.fail)

    (tmp_path / "cava.pipe").write_text("spoof", encoding="utf-8")

    with caplog.at_level("WARNING"):
        widget._start()

    assert widget._starting is False
    assert any("fifo" in rec.message.lower() for rec in caplog.records)


def test_lock_shm_timeout_does_not_clear_foreign_lock():
    """Timing out on a held lock must skip the frame without clearing lock[0]."""
    widget = Visualiser.__new__(Visualiser)
    widget.bar_height = 20
    widget._config_length = 100
    widget._interval = 0.04
    widget._timer = None
    widget.timeout_add = lambda delay, cb: None

    lock_buf = bytearray(b"\x01")
    shm_buf = bytearray(widget.bar_height * widget._config_length * 4)

    class _LockTimeout(Exception):
        pass

    from contextlib import contextmanager

    @contextmanager
    def lock_shm(timeout: float = 0.005):
        if lock_buf[0]:
            raise _LockTimeout()
        lock_buf[0] = 1
        try:
            yield
        finally:
            lock_buf[0] = 0

    widget._take_lock = lock_shm
    widget._lock_timeout_exc = _LockTimeout
    widget._shm = shm_buf
    widget._shm_size = len(shm_buf)
    widget.loop = lambda: None

    widget._draw()

    assert lock_buf[0] == 1
