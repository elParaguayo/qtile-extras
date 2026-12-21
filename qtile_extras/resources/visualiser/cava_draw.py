#!/usr/bin/env python

# Copyright (c) 2022, elParaguayo. All rights reserved.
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
import argparse
import mmap
import os
import stat
from contextlib import contextmanager
from pathlib import Path
from time import sleep

import cairocffi
from libqtile.utils import rgb


def _visualiser_dir() -> Path:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        candidate = Path(runtime_dir) / "qtile-extras" / "visualiser"
        try:
            candidate.mkdir(mode=0o700, parents=True, exist_ok=True)
            st = candidate.stat()
            if st.st_uid == os.getuid() and not (st.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
                return candidate
        except OSError:
            pass

    fallback = Path("~/.cache").expanduser() / "qtile-extras" / "visualiser"
    fallback.mkdir(mode=0o700, parents=True, exist_ok=True)
    return fallback


def _mmap_paths() -> tuple[Path, Path]:
    base_dir = _visualiser_dir()
    return base_dir / "shm.mmap", base_dir / "lock.mmap"


def _pipe_path() -> Path:
    return _visualiser_dir() / "cava.pipe"


def _open_private_mmap(path: Path, *, size: int | None = None):
    shm_path, lock_path = _mmap_paths()
    target = Path(path)
    parent = target.parent
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)

    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(target, flags, 0o600)
    try:
        st = os.fstat(fd)
        if (
            st.st_uid != os.getuid()
            or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
            or not stat.S_ISREG(st.st_mode)
        ):
            raise PermissionError(f"Refusing untrusted mmap file: {target}")
        if size is not None:
            os.ftruncate(fd, size)
        return os.fdopen(fd, "r+b")
    except Exception:
        os.close(fd)
        raise


def draw_cava(width, height, num_bars, pad, bar_width, spacing, pipe, background, invert):
    mem_size = width * height * 4
    init = bytearray(b"\00") * mem_size
    shm_path, lock_path = _mmap_paths()

    with (
        _open_private_mmap(shm_path, size=mem_size) as shm_file,
        _open_private_mmap(lock_path, size=1) as lock_file,
    ):
        shm_file.seek(0)
        shm_file.write(init)
        shm_file.flush()

        lock_file.seek(0)
        lock_file.write(b"\00")
        lock_file.flush()

        with (
            mmap.mmap(shm_file.fileno(), length=mem_size, access=mmap.ACCESS_DEFAULT) as shm,
            mmap.mmap(lock_file.fileno(), length=1) as lock,
        ):
            draw_bars(
                shm,
                lock,
                width,
                height,
                num_bars,
                pad,
                bar_width,
                spacing,
                pipe,
                background,
                mem_size,
                invert,
            )

        # Files and mmaps are closed when draw_bars exits


def draw_bars(
    shm,
    lock,
    width,
    height,
    num_bars,
    pad,
    bar_width,
    spacing,
    pipe,
    background,
    mem_size,
    invert,
):
    # Create a context manager to lock access to shared memory to prevent race conditions
    @contextmanager
    def lock_memory():
        while lock[0]:
            sleep(0.001)
        lock[0] = 1
        yield
        lock[0] = 0

    surface = cairocffi.ImageSurface(cairocffi.FORMAT_ARGB32, width, height)
    ctx = cairocffi.Context(surface)

    with open(pipe, "rb") as reader:
        out = reader.read(num_bars)

        while out:
            ctx.set_operator(cairocffi.OPERATOR_CLEAR)
            ctx.rectangle(0, 0, width, height)
            ctx.fill()
            ctx.set_operator(cairocffi.OPERATOR_SOURCE)
            x = pad
            ctx.set_source_rgba(*background)
            for bar in out:
                h = int(bar * height / 255)
                ctx.rectangle(x, 0 if invert else height - h, bar_width, h)
                x += spacing + bar_width

            ctx.fill()

            with lock_memory():
                shm[:mem_size] = bytearray(surface.get_data())

            out = reader.read(num_bars)


if __name__ == "__main__":
    # Tidy up left over shared memory files
    for shm in ["qte_cava_lock", "qte_cava_visualiser"]:
        p = Path("/dev/shm") / shm
        if p.is_file():
            p.unlink()

    parser = argparse.ArgumentParser(description="Script to offload visualiser image generation.")
    parser.add_argument("--width", dest="width", type=int, help="Image width", required=True)
    parser.add_argument("--height", dest="height", type=int, help="Image height", required=True)
    parser.add_argument("--bars", dest="num_bars", type=int, help="Number of bars", required=True)
    parser.add_argument(
        "--spacing", dest="spacing", type=int, help="Spacing between bars", required=True
    )
    parser.add_argument("--background", dest="background", type=rgb, help="Background colour")
    parser.add_argument(
        "--pipe", dest="pipe", type=str, help="Pipe for cava output", required=True
    )
    parser.add_argument(
        "--invert", dest="invert", action="store_true", help="Draw bars from top down"
    )
    args = parser.parse_args()

    bar_width = args.width // args.num_bars
    pad = (args.width - (bar_width * args.num_bars)) // 2
    bar_width -= args.spacing

    draw_cava(
        args.width,
        args.height,
        args.num_bars,
        pad,
        bar_width,
        args.spacing,
        args.pipe,
        args.background,
        args.invert,
    )
