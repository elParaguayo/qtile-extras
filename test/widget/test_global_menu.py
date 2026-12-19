# Copyright (c) 2021 elParaguayo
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
import json
import os
import pickle
import stat
import sys
from types import SimpleNamespace

import libqtile.bar
import libqtile.config
import libqtile.confreader
import libqtile.layout
import pytest

import qtile_extras.resources.dbusmenu
import qtile_extras.resources.global_menu.registrar  # noqa: F401
import qtile_extras.widget
from test.helpers import DBusConfig, Retry  # noqa: I001

registrar_mod = sys.modules["qtile_extras.resources.global_menu.registrar"]


@Retry(ignore_exceptions=(AssertionError,))
def wait_for_text(manager, hidden=True):
    width = manager.c.widget["globalmenu"].info()["width"]
    if hidden:
        assert width == 0
    else:
        assert width > 0


@Retry(ignore_exceptions=(AssertionError,))
def wait_for_internal(manager, count=0):
    windows = len(manager.c.internal_windows())
    assert windows == count


class GlobalMenuConfig(DBusConfig):
    screens = [
        libqtile.config.Screen(
            top=libqtile.bar.Bar(
                [qtile_extras.widget.GlobalMenu()],
                50,
            ),
        )
    ]

    enable_global_menu = True


gmconfig = pytest.mark.parametrize("manager", [GlobalMenuConfig], indirect=True)


@gmconfig
@pytest.mark.usefixtures("dbus")
def test_global_menu(manager, backend_name):
    """Check widget displays text, opens menu and triggers events."""
    # Widget has 0 width when no window open
    assert manager.c.widget["globalmenu"].info()["width"] == 0
    assert len(manager.c.windows()) == 0

    # Open a window which export menu so we should see some text
    manager.c.simulate_keypress(["mod4"], "m")
    wait_for_internal(manager, 2)
    window = [x for x in manager.c.internal_windows() if x.get("name", "") == "dbuspopup"][0]
    assert window
    manager.c.widget["globalmenu"].eval(f"create_task(self.get_window_menu({window['id']}))")
    wait_for_text(manager, hidden=False)

    # Open another window with no menu so widget should hide text
    manager.test_window("No Menu")
    wait_for_text(manager, hidden=True)

    # Focus back on window with menu and check text appears
    manager.c.widget["globalmenu"].eval(f"create_task(self.get_window_menu({window['id']}))")
    wait_for_text(manager, hidden=False)

    # Left-click on top menu to open menu window
    manager.c.bar["top"].fake_button_press(10, 0, 1)
    wait_for_internal(manager, count=3)

    menu = [x for x in manager.c.internal_windows() if x.get("name", "") == "popupmenu"][0]
    assert menu
    assert menu["controls"]

    # Hacky way to press menu item. Last item is "Quit"
    manager.c.widget["globalmenu"].eval("self.menu.controls[-1].button_press(0, 0, 1)")
    killed = manager.c.eval("self.popup.killed")
    assert killed == "True"


def _make_registrar(tmp_path, monkeypatch, windows=None):
    cache_path = tmp_path / "global-menu-cache.json"
    monkeypatch.setattr(registrar_mod, "REGISTRAR_CACHE", cache_path)

    reg = registrar_mod.GlobalMenuRegistrar.__new__(registrar_mod.GlobalMenuRegistrar)
    reg.windows = dict(windows) if windows is not None else {}
    return reg, cache_path


def test_cache_not_in_shared_tmp(monkeypatch, tmp_path):
    """Ensure cache path honours XDG_RUNTIME_DIR and avoids /tmp by default."""
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_dir))

    cache_path = registrar_mod._cache_path()
    assert cache_path == runtime_dir / "qtile-extras" / "global-menu-cache.json"
    assert cache_path.is_relative_to(runtime_dir)

    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    default_path = registrar_mod._cache_path()
    assert not str(default_path).startswith("/tmp")


def test_load_state_ignores_foreign_owner(monkeypatch, tmp_path, caplog):
    """Reject cache files not owned by the current UID and leave windows unchanged."""
    reg, cache_path = _make_registrar(
        tmp_path,
        monkeypatch,
        windows={99: ("existing", "/existing")},
    )
    cache_path.write_text(json.dumps({"1": ["svc", "/menu"]}), encoding="utf-8")

    real_fstat = os.fstat
    real_close = os.close
    closed_fds = []
    foreign_uid = os.getuid() + 1000

    def fake_fstat(fd):
        st = real_fstat(fd)
        return SimpleNamespace(st_uid=foreign_uid, st_mode=st.st_mode)

    def tracking_close(fd):
        closed_fds.append(fd)
        return real_close(fd)

    monkeypatch.setattr(os, "fstat", fake_fstat)
    monkeypatch.setattr(os, "close", tracking_close)

    with caplog.at_level("WARNING"):
        reg.load_state()

    assert reg.windows == {99: ("existing", "/existing")}
    assert len(closed_fds) == 1
    assert any("global menu cache" in rec.message.lower() for rec in caplog.records)


def test_load_state_does_not_unpickle(monkeypatch, tmp_path):
    """Pickle payloads calling os.system must not execute or create marker files."""
    reg, cache_path = _make_registrar(tmp_path, monkeypatch)
    marker = tmp_path / "pwned_marker"

    class Exploit:
        def __reduce__(self):
            return (os.system, (f"touch {marker}",))

    cache_path.write_bytes(pickle.dumps(Exploit()))

    reg.load_state()

    assert not marker.exists()
    assert reg.windows == {}


def test_dump_load_roundtrip_json(monkeypatch, tmp_path):
    """Round-trip window state as JSON with 0600 permissions."""
    expected = {1: ("svc", "/menu")}
    writer, cache_path = _make_registrar(tmp_path, monkeypatch, windows=expected)

    writer.dump_state()

    assert cache_path.exists()
    assert stat.S_IMODE(cache_path.stat().st_mode) == 0o600

    reader, _ = _make_registrar(tmp_path, monkeypatch, windows={})
    reader.load_state()

    assert reader.windows == expected
