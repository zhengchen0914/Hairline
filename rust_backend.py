"""rust_backend.py — 把 Rust 内核包装成与 Python NativeIndex 相同的接口。

用途：GUI 通过环境变量 `HL_ENGINE=rust`（默认）使用 Rust 内核；
任何环节不可用时自动回退 Python 内核（`HL_ENGINE=python` 强制旧实现）。

接口对齐 NativeIndex：scan / scan_mft / search / info / prebuild / start_monitor /
entry_count / roots / mode；另加 save / load / start_watch / stop_watch。
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path

from engine import QueryResult, Result, SearchSpec

_SPEC_FIELDS = (
    "text", "refine", "drives", "exts", "files_only", "match_case",
    "match_path", "whole_word", "regex", "sort", "offset", "limit",
)


def available() -> bool:
    """Rust 扩展是否可用（导入成功即可）。"""
    try:
        import hairline_core  # noqa: F401
    except Exception:
        return False
    return True


def persist_path() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    d = base / "Hairline"
    d.mkdir(parents=True, exist_ok=True)
    return d / "index_rust.hlid"


class RustBackend:
    name = "rust"

    def __init__(self) -> None:
        import hairline_core as hc

        self._hc = hc
        self._idx = hc.Index()
        self.mode = "traversal"
        self.roots: list[str] = []
        self.scan_seconds = 0.0
        self._watching = False

    # -- 扫描 -------------------------------------------------------------

    def scan(self, roots=None, drives=None, progress=None):
        t0 = time.perf_counter()
        if roots:
            root_list = [os.path.abspath(r) for r in roots]
            self._idx.scan_traversal(root_list, progress)
            self.mode = "traversal"
        else:
            letters = drives or [d for d in self._hc.ready_drives()]
            try:
                self._idx.scan_mft(list(letters), progress)
                self.mode = "mft"
            except Exception:
                # 无管理员等：回退遍历
                root_list = [f"{d}:\\" for d in letters]
                self._idx.scan_traversal(root_list, progress)
                self.mode = "traversal"
        self.roots = list(self._idx.roots) if hasattr(self._idx, "roots") else []
        self.scan_seconds = time.perf_counter() - t0

    def scan_mft(self, drives=None, progress=None):
        t0 = time.perf_counter()
        letters = drives or list(self._hc.ready_drives())
        self._idx.scan_mft(list(letters), progress)
        self.mode = "mft"
        self.scan_seconds = time.perf_counter() - t0

    def prebuild(self) -> None:
        """Rust 侧无需预建（惰性倒排 + 名字 blob 在灌入时已建好）。"""

    # -- 查询 -------------------------------------------------------------

    def search(self, spec: SearchSpec) -> QueryResult:
        q = {f: getattr(spec, f) for f in _SPEC_FIELDS}
        # 空列表统一成 None：Python 侧（旧内核）把 [] 当"不限制"，Rust 侧语义要一致
        for key in ("exts", "drives"):
            if isinstance(q.get(key), (list, tuple)) and not q[key]:
                q[key] = None
        raw = self._idx.search_json(json.dumps(q))
        data = json.loads(raw)
        results = []
        for h in data["hits"]:
            mt = h.get("date_modified")
            results.append(Result(
                name=h["name"],
                path=h["path"],
                full_path=h["full_path"],
                is_folder=h["is_folder"],
                extension=h.get("extension"),
                size=h.get("size"),
                date_modified=datetime.fromtimestamp(mt) if mt else None,
            ))
        return QueryResult(
            total_results=data["total"],
            results=results,
            elapsed_ms=data["elapsed_ms"],
        )

    def info(self) -> str:
        mode = "MFT" if self.mode == "mft" else "遍历"
        return (f"Hairline Rust 内核（{mode}） · {len(self._idx):,} 条目 · "
                f"建索引 {self.scan_seconds:.1f}s")

    # -- 监控 -------------------------------------------------------------

    def start_monitor(self):
        self.start_watch()
        return self

    def start_watch(self, roots=None) -> bool:
        ok = self._idx.start_watch(list(roots) if roots else [])
        self._watching = bool(ok)
        return self._watching

    def stop_watch(self) -> None:
        if self._watching:
            self._idx.stop_watch()
            self._watching = False

    def is_watching(self) -> bool:
        return self._watching

    # -- 持久化 -----------------------------------------------------------

    def save(self, path=None) -> int:
        return self._idx.save(str(path or persist_path()))

    def load(self, path=None) -> bool:
        ok = bool(self._idx.load(str(path or persist_path())))
        if ok:
            self._sync_meta()
        return ok

    def _sync_meta(self) -> None:
        """从 stats 里取回 roots/mode（load 后本地属性是空的）。"""
        try:
            st = json.loads(self._idx.stats_json())
            self.roots = list(st.get("roots") or [])
            self.mode = "mft" if st.get("mode") == 1 else "traversal"
        except Exception:
            self.roots = []
            self.mode = "traversal"

    @property
    def entry_count(self) -> int:
        return len(self._idx)


def make_backend(kind: str | None = None, drives: list[str] | None = None):
    """按 HL_ENGINE 选择后端；不可用时逐级回退。

    rust   —— 进程内 Rust 内核（默认，单窗口最快）
    daemon —— 常驻服务（多窗口共享一份索引；需 hairline-daemon.exe）
    python —— 旧内核（回退用）
    """
    from engine import NativeIndex

    kind = (kind or os.environ.get("HL_ENGINE", "rust")).lower()
    if kind == "daemon":
        try:
            from hairline_client import DaemonBackend

            return DaemonBackend(drives=drives)
        except Exception:
            kind = "rust"
    if kind == "rust" and available():
        try:
            return RustBackend()
        except Exception:
            pass
    return NativeIndex()
