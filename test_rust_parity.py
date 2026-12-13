"""test_rust_parity.py — A 阶段验收：Rust 内核与 Python 内核结果逐条对齐 + 性能/内存对比。

用法：
    python test_rust_parity.py           # E 盘（快，约 60 万条目）
    python test_rust_parity.py --all     # 全盘（约 330 万条目，内存对比用）
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import sys
import time

import hairline_core as hc
from engine import NativeIndex, SearchSpec, ready_drives

# --- 内存测量（ctypes 伪句柄必须声明 restype，否则被截断） -----------------


class PMC(ctypes.Structure):
    _fields_ = [
        ("cb", wt.DWORD), ("PageFaultCount", wt.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
    ]


_K = ctypes.WinDLL("kernel32", use_last_error=True)
_K.GetCurrentProcess.restype = wt.HANDLE
_PS = ctypes.WinDLL("psapi")
_PS.GetProcessMemoryInfo.argtypes = [wt.HANDLE, ctypes.POINTER(PMC), wt.DWORD]
_PS.GetProcessMemoryInfo.restype = wt.BOOL


def rss_mb() -> float:
    p = PMC()
    p.cb = ctypes.sizeof(PMC)
    _PS.GetProcessMemoryInfo(_K.GetCurrentProcess(), ctypes.byref(p), p.cb)
    return p.WorkingSetSize / 1048576


CASES = [
    ("选择性词", SearchSpec(text="kernel32", limit=100000)),
    ("中文词", SearchSpec(text="报告", limit=100000)),
    ("常见后缀", SearchSpec(exts=["dll"], limit=100000)),
    ("多后缀", SearchSpec(exts=["pdf", "docx"], limit=100000)),
    ("两词 AND", SearchSpec(text="microsoft windows", limit=100000)),
    ("全词", SearchSpec(text="sdk", whole_word=True, limit=100000)),
    ("正则", SearchSpec(text=r"^kernel32\.dll$", regex=True, limit=100000)),
    ("正则带量词", SearchSpec(text=r"^api-ms-win-core-.*\.dll$", regex=True, limit=100000)),
    ("匹配路径", SearchSpec(text="filetool", match_path=True, limit=100000)),
    ("盘符过滤", SearchSpec(exts=["txt"], limit=100000)),
    ("大小降序", SearchSpec(exts=["exe"], sort="size-desc", limit=100)),
    ("路径升序", SearchSpec(exts=["log"], sort="path-asc", limit=100)),
    ("分页 offset", SearchSpec(exts=["dll"], sort="name-asc", offset=100, limit=100)),
    ("空条件全量", SearchSpec(sort="name-asc", limit=100)),
]


def spec_to_query(s: SearchSpec) -> str:
    return json.dumps({
        "text": s.text, "refine": s.refine, "drives": s.drives, "exts": s.exts,
        "files_only": s.files_only, "match_case": s.match_case,
        "match_path": s.match_path, "whole_word": s.whole_word, "regex": s.regex,
        "sort": s.sort, "offset": s.offset, "limit": s.limit,
    })


def main() -> int:
    all_drives = "--all" in sys.argv
    drives = ready_drives() if all_drives else ["E"]

    print(f"== 构建 Python 内核（{drives}）==")
    t0 = time.perf_counter()
    py_idx = NativeIndex()
    py_idx.scan(drives=drives)
    t_py_scan = time.perf_counter() - t0
    n = py_idx.entry_count
    print(f"Python: {n:,} 条目, 扫描 {t_py_scan:.1f}s, RSS {rss_mb():.0f} MB")

    # 预建 Python 加速结构（公平对比：两边都是"就绪"状态）
    py_idx.prebuild()
    t0 = time.perf_counter()
    while getattr(py_idx, "_path_low", None) is None and time.perf_counter() - t0 < 120:
        time.sleep(0.2)
    print(f"Python 预建完成, RSS {rss_mb():.0f} MB")

    print("== 灌入 Rust 内核 ==")
    t0 = time.perf_counter()
    rs_idx = hc.Index()
    # 少数畸形文件名（孤立代理字符，无法用 UTF-8 表示）在灌入时跳过并计数
    keep = []
    skipped = []
    for i, n in enumerate(py_idx.names):
        try:
            n.encode("utf-8")
            keep.append(i)
        except UnicodeEncodeError:
            skipped.append(i)
    skipped_paths = {py_idx.paths_of(i)[0] for i in skipped}
    # 过滤后必须重映射父下标，否则父链会指向错位的条目（曾导致成环/崩溃）
    remap = {old: new for new, old in enumerate(keep)}

    def map_parent(p: int) -> int:
        return remap.get(p, -1) if p >= 0 else -1

    rs_idx.build_bulk(
        [py_idx.names[i] for i in keep],
        [map_parent(py_idx.parents[i]) for i in keep],
        [bool(py_idx.is_dir[i]) for i in keep],
        [py_idx.sizes[i] for i in keep],
        [py_idx.mtimes[i] for i in keep],
        [py_idx.drive_of[i] or "\x00" for i in keep],
    )
    rs_idx.finish([f"{d}:\\" for d in drives], 1 if py_idx.mode == "mft" else 0)
    t_feed = time.perf_counter() - t0
    stats = json.loads(rs_idx.stats_json())
    print(f"Rust: {len(rs_idx):,} 条目, 灌入 {t_feed:.1f}s, RSS {rss_mb():.0f} MB")
    if skipped:
        print(f"     跳过畸形文件名 {len(skipped)} 条（无法 UTF-8 编码）")
    print(f"     Rust 索引自身占用: {stats['total_bytes'] / 1048576:.0f} MB "
          f"(name {stats['name_blob_bytes'] / 1048576:.0f} + lower "
          f"{stats['lower_blob_bytes'] / 1048576:.0f} + arrays {stats['arrays_bytes'] / 1048576:.0f})")

    print("\n== 结果对齐 ==")
    failures = 0
    for name, spec in CASES:
        t0 = time.perf_counter()
        py_res = py_idx.search(spec)
        py_ms = (time.perf_counter() - t0) * 1000
        t0 = time.perf_counter()
        rs_res = json.loads(rs_idx.search_json(spec_to_query(spec)))
        rs_ms = (time.perf_counter() - t0) * 1000

        py_paths = [r.full_path for r in py_res.results if r.full_path not in skipped_paths]
        rs_paths = [h["full_path"] for h in rs_res["hits"]]
        totals_ok = abs(py_res.total_results - rs_res["total"]) <= len(skipped)
        same = totals_ok and py_paths == rs_paths
        if not same:
            failures += 1
            print(f"FAIL {name}: total py={py_res.total_results} rs={rs_res['total']}")
            only_py = [p for p in py_paths if p not in set(rs_paths)][:3]
            only_rs = [p for p in rs_paths if p not in set(py_paths)][:3]
            if only_py:
                print(f"     仅 Python: {only_py}")
            if only_rs:
                print(f"     仅 Rust  : {only_rs}")
        else:
            speed = f"{py_ms / rs_ms:.0f}x" if rs_ms > 0.01 else ">100x"
            print(f"PASS {name:<14} total={rs_res['total']:>7,}  "
                  f"python {py_ms:8.1f}ms  rust {rs_ms:7.2f}ms  ({speed})")

    if "--rust-only" in sys.argv:
        import gc
        del py_idx
        gc.collect()
        time.sleep(0.5)
        print(f"\n== 仅 Rust 索引的进程内存 ==")
        print(f"RSS {rss_mb():.0f} MB （含 CPython 解释器 ~20 MB + 扩展）")
        print(f"索引自身 {stats['total_bytes'] / 1048576:.0f} MB")

    print(f"\n结论: {'全部一致' if failures == 0 else f'{failures} 项不一致'}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
