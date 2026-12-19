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
from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path
from typing import TYPE_CHECKING

from dbus_fast import Message
from dbus_fast.aio import MessageBus
from dbus_fast.constants import MessageType, PropertyAccess
from dbus_fast.service import ServiceInterface, dbus_property, method, signal
from libqtile.core.lifecycle import lifecycle
from libqtile.log_utils import logger
from libqtile.utils import create_task

if TYPE_CHECKING:
    from collections.abc import Callable

GLOBAL_MENU_INTERFACE = "com.canonical.AppMenu.Registrar"
GLOBAL_MENU_PATH = "/com/canonical/AppMenu/Registrar"
MENU_INTERFACE = "com.canonical.dbusmenu"
NO_MENU = "/NO_DBUSMENU"


lock = asyncio.Lock()


def _cache_path() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR") or Path("~/.cache").expanduser()
    return Path(base) / "qtile-extras" / "global-menu-cache.json"


REGISTRAR_CACHE = _cache_path()


class GlobalMenuRegistrar(ServiceInterface):  # noqa: E303
    """
    DBus service that creates a Global Menu service interface
    on the bus and listens for applications wanting to register.
    """

    def __init__(self):
        super().__init__(GLOBAL_MENU_INTERFACE)
        self.windows = {}
        self.pids = {}
        self.started = False
        self.callbacks = []
        self.previously_registered = set()
        self._finalized = False

    async def start(self):
        # We take a lock here as, otherwise, there's a potential race
        # condition and we only want to start the registrar once.
        async with lock:
            if not self.started:
                self.bus = await MessageBus().connect()
                self.bus.export(GLOBAL_MENU_PATH, self)
                await self.bus.request_name(GLOBAL_MENU_INTERFACE)

                # We're going to use a message handler to register windows
                self.bus.add_message_handler(self._message_handler)

                # Load previously saved state
                self.load_state()

                self.started = True

    async def get_service_pid(self, wid, sender, path):
        msg = await self.bus.call(
            Message(
                message_type=MessageType.METHOD_CALL,
                destination="org.freedesktop.DBus",
                interface="org.freedesktop.DBus",
                path="/org/freedesktop/DBus",
                member="GetConnectionUnixProcessID",
                signature="s",
                body=[sender],
            )
        )

        if msg.message_type == MessageType.METHOD_RETURN:
            pid = msg.body[0]
            self.pids[pid] = (sender, path)

    def _message_handler(self, message):
        """Low-level message handler to retrieve sender and body of messages."""
        # Filter out messages that aren't calls to RegisterWindow
        if not (message.member == "RegisterWindow"):
            return False

        # Extract the key bits of info
        sender = message.sender
        wid = message.body[0]
        path = message.body[1]

        # If we've already registered this window but with a different interface
        # then we need to let attached clients know so they can re-request menus
        # as necessary
        for callback in self.callbacks:
            callback(wid)

        self.windows[wid] = [sender, path]

        # Wayland windows don't really have an ID so we can try to match service to the PID
        create_task(self.get_service_pid(wid, sender, path))

        self.previously_registered.add(wid)
        self.WindowRegistered(wid)

        return False

    @method()
    def RegisterWindow(self, windowId: u, menuObjectPath: o):  # type: ignore  # noqa: F821, N802, N803
        # This is silly, the spec says that apps should only provide
        # windowId and menuObjectPath but we need to be able to return
        # the host service too but this isn't explicityly provided
        # and dbus-fast's high-level service doesn't expose this part of
        # the message. So... we expose the method here but don't do anything
        # with it. We actually deal with the call in a low-level message
        # handler, self._message_handler.
        pass

    @method()
    def UnregisterWindow(self, windowId: u):  # type: ignore  # noqa: F821, N802, N803
        if windowId in self.windows:
            del self.windows[windowId]
            self.WindowUnregistered(windowId)

    @method()
    def GetMenuForWindow(self, windowId: u) -> so:  # type: ignore  # noqa: F821, N802, N803
        return self.get_menu(windowId)

    @dbus_property(access=PropertyAccess.READ)
    def RegisteredWindows(self) -> au:  # type: ignore  # noqa: F821, N802
        return list(self.windows.keys())

    @signal()
    def WindowRegistered(self, windowId: int) -> uso:  # type: ignore  # noqa: F821, N802, N803
        return [windowId, *self.get_menu(windowId)]

    @signal()
    def WindowUnregistered(self, windowId: int) -> u:  # type: ignore  # noqa: F821, N802, N803
        return windowId

    def get_menu(self, window_id):
        if window_id in self.windows:
            return self.windows[window_id]

    def get_menu_by_pid(self, pid):
        if pid in self.pids:
            return self.pids[pid]

    def add_callback(self, callback: Callable):
        self.callbacks.append(callback)

        # Let subscribed clients know about any windows that may already be registered
        for wid in self.windows:
            callback(wid)

    def remove_callback(self, callback: Callable):
        try:
            self.callbacks.remove(callback)
        except ValueError:
            pass

    def window_closed(self, wid):
        if wid in self.windows:
            del self.windows[wid]
        if wid in self.previously_registered:
            self.previously_registered.remove(wid)

    def load_state(self):
        # Open without following symlinks so a symlinked cache path cannot redirect the read.
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(REGISTRAR_CACHE, flags)
        except FileNotFoundError:
            return
        except OSError as exc:
            logger.warning("Unable to open global menu cache %s: %s", REGISTRAR_CACHE, exc)
            return

        # Validate the already-opened descriptor (fstat) to avoid a TOCTOU race between
        # checking ownership/type and reading the file contents.
        try:
            st = os.fstat(fd)
            if (
                st.st_uid != os.getuid()  # Check file owned by user
                or st.st_mode
                & (stat.S_IWGRP | stat.S_IWOTH)  # Check if file writable by group or others
                or not stat.S_ISREG(st.st_mode)  # Check if file is regular file
            ):
                logger.warning("Ignoring untrusted global menu cache %s", REGISTRAR_CACHE)
                os.close(fd)
                return

            with os.fdopen(fd, encoding="utf-8") as f:
                payload = json.load(f)
        except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
            logger.warning("Failed to load global menu cache %s: %s", REGISTRAR_CACHE, exc)
            return

        # Validate the deserialized shape before mutating self.windows so malformed or
        # hand-edited JSON cannot crash registrar startup.
        if not isinstance(payload, dict):
            logger.warning(
                "Ignoring malformed global menu cache %s: expected object", REGISTRAR_CACHE
            )
            return

        restored = {}
        for key, value in payload.items():
            if not isinstance(value, list | tuple):
                logger.warning("Skipping malformed entry %r in global menu cache", key)
                continue
            try:
                restored[int(key)] = tuple(value)
            except (ValueError, TypeError):
                logger.warning("Skipping invalid window id %r in global menu cache", key)

        self.windows.update(restored)

        # Remove the cache after consumption so stale registrations are not reused later.
        try:
            REGISTRAR_CACHE.unlink()
        except OSError as exc:
            logger.warning("Failed to remove global menu cache %s: %s", REGISTRAR_CACHE, exc)

    def dump_state(self):
        # Create the parent directory with owner-only permissions if it does not exist yet.
        try:
            REGISTRAR_CACHE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as exc:
            logger.warning(
                "Failed to create global menu cache directory %s: %s", REGISTRAR_CACHE.parent, exc
            )
            return

        # Create/truncate with O_NOFOLLOW and 0600 mode so only this user can read/write
        # and symlinks cannot be overwritten.
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(REGISTRAR_CACHE, flags, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({str(k): list(v) for k, v in self.windows.items()}, f)
        except (OSError, TypeError, ValueError) as exc:
            logger.warning("Failed to save global menu cache %s: %s", REGISTRAR_CACHE, exc)

    def finalize(self):
        # Don't finalize if it's already finalized or there are still subscribed callbacks
        if self._finalized or self.callbacks:
            return
        self._finalized = True

        # If we're not terminating then we want to preserve details of registered windows
        if lifecycle.behavior != lifecycle.behavior.TERMINATE:
            if self.windows:
                self.dump_state()

        # If not, let's shut things down and unregister windows
        else:
            for wid in self.windows.copy():
                del self.windows[wid]
                self.WindowUnregistered(wid)

            if REGISTRAR_CACHE.is_file():
                REGISTRAR_CACHE.unlink()


registrar = GlobalMenuRegistrar()
