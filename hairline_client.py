"""hairline_client.py — B 阶段客户端：连常驻守护进程（命名管道 IPC）。

设计：
- 协议与进程内内核完全一致（JSON），只是换成走管道。
- 守护进程不存在时自动拉起，等待就绪；失败则抛异常，调用方可回退进程内内核。
- 对外接口与 RustBackend / NativeIndex 一致，GUI 不需要区分。

用法：
    be = DaemonBackend(drives=["C", "E"])
    be.search(SearchSpec(text="kernel32"))
"""
from __future__ import annotations

import ctypes
import json
import os
import subprocess
import threading
import time
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

from engine import QueryResult, Result, SearchSpec

_SPEC_FIELDS = (
    "text", "refine", "drives", "exts", "files_only", "match_case",
    "match_path", "whole_word", "regex", "sort", "offset", "limit",
)

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
CREATE_NO_WINDOW = 0x08000000
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

K = ctypes.WinDLL("kernel32", use_last_error=True)
K.CreateFileW.restype = wintypes.HANDLE
K.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                          ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
K.ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                       ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
K.WriteFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                        ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
K.CloseHandle.argtypes = [wintypes.HANDLE]


def default_pipe(name: str = "hairline-search") -> str:
    return f"\\\\.\\pipe\\{name}"


def find_daemon_exe() -> Path | None:
    """按优先级查找守护进程可执行文件。"""
    env = os.environ.get("HAIRLINE_DAEMON")
    candidates = []
    if env:
        candidates.append(Path(env))
    here = Path(__file__).resolve().parent
    candidates += [
        here / "hairline-daemon.exe",
        here / "rust" / "target" / "release" / "hairline-daemon.exe",
        here / "dist" / "hairline-daemon.exe",
    ]
    # 冻结在 exe 里时，守护进程与主程序同目录
    if getattr(__import__("sys"), "frozen", False):
        candidates.insert(0, Path(__import__("sys").executable).parent / "hairline-daemon.exe")
    for c in candidates:
        if c.is_file():
            return c
    return None


class PipeError(RuntimeError):
    pass


class _Conn:
    def __init__(self, pipe_path: str):
        h = K.CreateFileW(pipe_path, GENERIC_READ | GENERIC_WRITE, 0, None, OPEN_EXISTING, 0, None)
        if not h or h == INVALID_HANDLE_VALUE:
            raise PipeError(f"无法连接命名管道 {pipe_path}（错误 {ctypes.get_last_error()}）")
        self._h = h

    def close(self) -> None:
        if self._h:
            K.CloseHandle(self._h)
            self._h = None

    def _read_exact(self, n: int) -> bytes:
        buf = ctypes.create_string_buffer(n)
        got = 0
        while got < n:
            read = wintypes.DWORD()
            ok = K.ReadFile(self._h, ctypes.byref(buf, got), n - got, ctypes.byref(read), None)
            if not ok or read.value == 0:
                raise PipeError("管道读取失败（守护进程可能已退出）")
            got += read.value
        return buf.raw[:n]

    def _write_all(self, data: bytes) -> None:
        written = 0
        while written < len(data):
            n = wintypes.DWORD()
            chunk = data[written:]
            ok = K.WriteFile(self._h, chunk, len(chunk), ctypes.byref(n), None)
            if not ok or n.value == 0:
                raise PipeError("管道写入失败")
            written += n.value

    def call(self, payload: dict) -> dict:
        body = json.dumps(payload).encode("utf-8")
        self._write_all(len(body).to_bytes(4, "little") + body)
        hdr = self._read_exact(4)
        size = int.from_bytes(hdr, "little")
        resp = json.loads(self._read_exact(size).decode("utf-8"))
        if not resp.get("ok"):
            raise PipeError(resp.get("error") or "守护进程返回错误")
        return resp.get("data")


def pipe_name_for(drives: list[str] | None) -> str:
    """按盘集合生成管道名：不同配置的守护进程互不顶替。

    若固定同一个管道名，先前以 E 盘启动的服务会「冒充」后启动的全盘客户端，
    让它拿到错误的索引范围。
    """
    env = os.environ.get("HAIRLINE_PIPE")
    if env:
        return env
    if not drives:
        return "hairline-search"
    letters = "".join(sorted({d.upper()[:1] for d in drives if d}))
    return f"hairline-search-{letters.lower()}" if letters else "hairline-search"


class DaemonBackend:
    name = "daemon"

    def __init__(self, drives: list[str] | None = None, pipe: str | None = None,
                 mode: str | None = None, autostart: bool = True):
        self.drives = [d.upper() for d in (drives or [])]
        self.pipe_name = pipe or pipe_name_for(self.drives)
        self.pipe_path = default_pipe(self.pipe_name)
        self.mode = mode
        # 托盘操作（重启/退出服务）与工作线程查询会并发，连接读写加锁
        self._lock = threading.RLock()
        self.roots: list[str] = []
        self.scan_seconds = 0.0
        self._proc: subprocess.Popen | None = None
        self._conn: _Conn | None = None
        self._stats: dict = {}
        self._connect(autostart)

    # -- 连接 / 拉起 -------------------------------------------------------

    def _try_connect(self) -> bool:
        with self._lock:
            return self._try_connect_locked()

    def _try_connect_locked(self) -> bool:
        try:
            self._conn = _Conn(self.pipe_path)
            return True
        except PipeError:
            self._conn = None
            return False

    def _connect(self, autostart: bool) -> None:
        if self._try_connect():
            self._refresh_stats()
            if not self.roots:
                self._refresh_stats()
            return
        if not autostart:
            raise PipeError("守护进程未运行，且未允许自动启动")
        exe = find_daemon_exe()
        if exe is None:
            raise PipeError("找不到 hairline-daemon.exe")
        args = [str(exe), "--pipe", self.pipe_name]
        if self.drives:
            args += ["--drives", ",".join(self.drives)]
        if self.mode:
            args += ["--mode", self.mode]
        idle = os.environ.get("HAIRLINE_IDLE_EXIT", "1800")
        args += ["--idle-exit", idle]
        self._proc = subprocess.Popen(
            args, creationflags=CREATE_NO_WINDOW,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 180.0   # 首次建索引可能较久
        while time.monotonic() < deadline:
            if self._try_connect():
                self._refresh_stats()
                return
            if self._proc.poll() is not None:
                raise PipeError(f"守护进程启动失败（退出码 {self._proc.returncode}）")
            time.sleep(0.2)
        raise PipeError("等待守护进程就绪超时")

    def _refresh_stats(self) -> None:
        with self._lock:
            self._refresh_stats_locked()

    def _refresh_stats_locked(self) -> None:
        try:
            self._stats = self._conn.call({"op": "stats"}) or {}
            self.roots = list(self._stats.get("roots") or [])
            self.mode = "mft" if self._stats.get("mode") == 1 else "traversal"
        except Exception:
            self._stats = {}

    def ping(self) -> dict:
        """服务端状态：pid / active 连接数 / 空闲秒数 / 已服务请求数。"""
        with self._lock:
            try:
                return self._conn.call({"op": "ping"}) or {}
            except PipeError:
                if self._try_connect_locked():
                    return self._conn.call({"op": "ping"}) or {}
                raise

    def status(self) -> dict:
        """供托盘/状态栏显示的合并信息。"""
        st = dict(self._stats)
        try:
            st.update(self.ping())
        except PipeError:
            st["alive"] = False
        st.setdefault("alive", True)
        return st

    # -- 与 NativeIndex/RustBackend 对齐的接口 -----------------------------

    def scan(self, roots=None, drives=None, progress=None):
        """守护进程已在启动时建好索引；这里只刷新统计。"""
        if progress:
            progress("已连接常驻服务（索引由守护进程维护）")
        self._refresh_stats()

    def scan_mft(self, drives=None, progress=None):
        self.scan(drives=drives, progress=progress)

    def prebuild(self) -> None:
        return

    def start_monitor(self):
        return self

    def start_watch(self, roots=None) -> bool:
        # 监控由守护进程负责，客户端无需额外动作
        return True

    def stop_watch(self) -> None:
        return

    def is_watching(self) -> bool:
        return True

    def save(self, path=None) -> int:
        return 0

    def load(self, path=None) -> bool:
        return bool(self._stats)

    @property
    def entry_count(self) -> int:
        return int(self._stats.get("entries") or 0)

    def info(self) -> str:
        mode = "MFT" if self.mode == "mft" else "遍历"
        mb = int(self._stats.get("total_bytes") or 0) // 1048576
        return f"Hairline 常驻服务（{mode}） · {self.entry_count:,} 条目 · 索引 {mb} MB"

    def search(self, spec: SearchSpec) -> QueryResult:
        with self._lock:
            return self._search_locked(spec)

    def _search_locked(self, spec: SearchSpec) -> QueryResult:
        q = {f: getattr(spec, f) for f in _SPEC_FIELDS}
        for key in ("exts", "drives"):
            if isinstance(q.get(key), (list, tuple)) and not q[key]:
                q[key] = None
        try:
            data = self._conn.call({"op": "search", "query": q})
        except PipeError:
            # 连接断开：重连一次（守护进程可能重启）
            if not self._try_connect():
                raise
            data = self._conn.call({"op": "search", "query": q})
        results = []
        for h in data["hits"]:
            mt = h.get("date_modified")
            results.append(Result(
                name=h["name"], path=h["path"], full_path=h["full_path"],
                is_folder=h["is_folder"], extension=h.get("extension"),
                size=h.get("size"),
                date_modified=datetime.fromtimestamp(mt) if mt else None,
            ))
        return QueryResult(total_results=data["total"], results=results,
                           elapsed_ms=data["elapsed_ms"])

    # -- 生命周期 ---------------------------------------------------------

    def shutdown(self) -> None:
        """请求守护进程退出（默认不调用：多客户端共享，退出应由用户决定）。"""
        try:
            if self._conn:
                self._conn.call({"op": "shutdown"})
        except PipeError:
            pass
        finally:
            self.close()

    def close(self) -> None:
        with self._lock:
            if self._conn:
                self._conn.close()
                self._conn = None

    def restart(self, timeout: float = 180.0) -> bool:
        """重启常驻服务：断开 → 请求旧服务退出 → 重新拉起 → 重连。"""
        with self._lock:
            try:
                if self._conn:
                    self._conn.call({"op": "shutdown"})
            except PipeError:
                pass
            self.close()
            if self._proc is not None:
                try:
                    self._proc.wait(timeout=3)
                except Exception:
                    pass
                self._proc = None
            self._stats = {}
        try:
            self._connect(autostart=True)
        except Exception:
            return False
        return True

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


def is_available() -> bool:
    """守护进程可用性探测（不拉起、不建索引）。"""
    try:
        c = _Conn(default_pipe(os.environ.get("HAIRLINE_PIPE", "hairline-search")))
    except Exception:
        return False
    try:
        c.call({"op": "ping"})
        return True
    except Exception:
        return False
    finally:
        c.close()
