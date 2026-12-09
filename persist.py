"""persist.py — 索引持久化（warm start）：自定义二进制格式，读写秒级。

格式 SFTX v1：
  magic(4) ver(u8) mode(u8) scan_ts(f64) roots_count(u32)
  roots: [len(u16) utf8]*
  n(u32)
  names: [len(u16) utf8]*
  parents(i32*n) is_dir(u8*n) sizes(i64*n) mtimes(i64*n) drives(u8*n ascii)
names_lower 加载时重算。任何损坏/版本不符 → 返回 None（回退重建）。
"""
from __future__ import annotations

import os
import struct
import time
from array import array
from pathlib import Path

MAGIC = b"SFTX"
VERSION = 1
TTL_SECONDS = 600


def default_path() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    d = base / "Hairline"
    d.mkdir(parents=True, exist_ok=True)
    return d / "index.bin"


def save(index, path: Path | None = None) -> Path:
    path = Path(path) if path else default_path()
    n = len(index.names)
    with open(path, "wb") as f:
        f.write(MAGIC)
        f.write(struct.pack("<BBd", VERSION, 1 if index.mode == "mft" else 0, time.time()))
        f.write(struct.pack("<I", len(index.roots)))
        for r in index.roots:
            b = r.encode("utf-8")
            f.write(struct.pack("<H", len(b)))
            f.write(b)
        f.write(struct.pack("<I", n))
        for name in index.names:
            b = name.encode("utf-8", "surrogatepass")
            f.write(struct.pack("<H", len(b)))
            f.write(b)
        f.write(index.parents.tobytes())
        f.write(bytes(index.is_dir))
        f.write(index.sizes.tobytes())
        f.write(index.mtimes.tobytes())
        f.write(bytes(ord(c) for c in index.drive_of))
    return path


def load(path: Path | None = None, ttl: float = TTL_SECONDS):
    """返回 (index, age_seconds)；不可用返回 (None, None)。"""
    from engine import NativeIndex
    path = Path(path) if path else default_path()
    try:
        with open(path, "rb") as f:
            data = f.read()
        pos = 0
        if data[pos:pos + 4] != MAGIC:
            return None, None
        pos += 4
        ver, mode, ts = struct.unpack_from("<BBd", data, pos)
        pos += 10
        if ver != VERSION:
            return None, None
        age = time.time() - ts
        if ttl is not None and (ttl == 0 or age > ttl):
            return None, None
        (nr,) = struct.unpack_from("<I", data, pos)
        pos += 4
        roots = []
        for _ in range(nr):
            (ln,) = struct.unpack_from("<H", data, pos)
            pos += 2
            roots.append(data[pos:pos + ln].decode("utf-8"))
            pos += ln
        (n,) = struct.unpack_from("<I", data, pos)
        pos += 4
        idx = NativeIndex()
        idx.names = []
        idx.names_lower = []
        for _ in range(n):
            (ln,) = struct.unpack_from("<H", data, pos)
            pos += 2
            name = data[pos:pos + ln].decode("utf-8", "surrogatepass")
            pos += ln
            idx.names.append(name)
            idx.names_lower.append(name.lower())
        idx.parents = array("i")
        idx.parents.frombytes(data[pos:pos + n * 4])
        pos += n * 4
        idx.is_dir = bytearray(data[pos:pos + n])
        pos += n
        idx.sizes = array("q")
        idx.sizes.frombytes(data[pos:pos + n * 8])
        pos += n * 8
        idx.mtimes = array("q")
        idx.mtimes.frombytes(data[pos:pos + n * 8])
        pos += n * 8
        idx.drive_of = [chr(c) for c in data[pos:pos + n]]
        pos += n
        if pos != len(data):
            return None, None
        idx.tomb = bytearray(n)
        idx.roots = roots
        idx.mode = "mft" if mode else "traversal"
        idx.entry_count = n
        idx.scan_seconds = 0.0
        return idx, age
    except Exception:
        return None, None
