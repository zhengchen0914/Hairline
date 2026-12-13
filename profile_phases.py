"""profile_phases.py — 分阶段耗时与内存剖析：Rust 重构决策依据。"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import time
from concurrent.futures import ProcessPoolExecutor

import engine
from engine import NativeIndex, SearchSpec


class PMC(ctypes.Structure):
    _fields_ = [("cb", wt.DWORD), ("PageFaultCount", wt.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]


_K = ctypes.WinDLL("kernel32", use_last_error=True)
_K.GetCurrentProcess.restype = wt.HANDLE
_PS = ctypes.WinDLL("psapi")
_PS.GetProcessMemoryInfo.argtypes = [wt.HANDLE, ctypes.POINTER(PMC), wt.DWORD]
_PS.GetProcessMemoryInfo.restype = wt.BOOL


def mem():
    p = PMC(); p.cb = ctypes.sizeof(PMC)
    _PS.GetProcessMemoryInfo(_K.GetCurrentProcess(), ctypes.byref(p), p.cb)
    return p.WorkingSetSize / 1048576, p.PeakWorkingSetSize / 1048576


def main() -> None:
    print(f"start RSS: {mem()[0]:.0f} MB")
    idx = NativeIndex()
    drives = engine.ready_drives()

    # 阶段 1：worker 遍历（并行，纯 scandir+stat）
    t0 = time.perf_counter()
    jobs = []
    for root in [f"{l}:\\" for l in drives]:
        letter = root[0]
        ridx = idx._add(root, -1, True, 0, 0, letter)
        with os.scandir(root) as it:
            for e in it:
                try:
                    if e.is_dir(follow_symlinks=False) and not e.is_junction() and not e.is_symlink():
                        g = idx._add(e.name, ridx, True, 0, 0, letter)
                        jobs.append((e.path, g, letter))
                except OSError:
                    pass
    t_roots = time.perf_counter() - t0
    print(f"[阶段1a] 一级目录枚举: {t_roots*1000:.0f} ms, {len(jobs)} 个子树任务")

    t0 = time.perf_counter()
    with ProcessPoolExecutor(max_workers=min(8, len(jobs))) as ex:
        futs = [ex.submit(engine._scan_subtree, p) for p, _g, _l in jobs]
        results = [f.result() for f in futs]
    t_scan = time.perf_counter() - t0
    print(f"[阶段1b] worker 遍历(scandir+stat): {t_scan:.1f} s")

    # 阶段 2：小写化 + 合并
    t0 = time.perf_counter()
    for (path, attach, letter), (names, parents, is_dir, sizes, mtimes) in zip(jobs, results):
        off = len(idx.names)
        idx.names.extend(names)
        idx.names_lower.extend(n.lower() for n in names)
        idx.parents.extend(attach if p == -1 else p + off for p in parents)
        idx.is_dir.extend(is_dir); idx.sizes.extend(sizes); idx.mtimes.extend(mtimes)
        idx.drive_of.extend([letter] * len(names)); idx.tomb.extend(bytes(len(names)))
    t_merge = time.perf_counter() - t0
    print(f"[阶段2] 主进程合并+小写化: {t_merge:.1f} s  (条目 {len(idx.names):,})")
    print(f"        RSS now: {mem()[0]:.0f} MB")

    # 阶段 3：名字 blob + 倒排
    t0 = time.perf_counter()
    idx._build_name_blobs()
    t_blob = time.perf_counter() - t0
    t0 = time.perf_counter()
    idx._postings()
    t_post = time.perf_counter() - t0
    print(f"[阶段3] 名字blob: {t_blob:.1f} s   倒排: {t_post:.1f} s")
    print(f"        RSS now: {mem()[0]:.0f} MB")

    # 阶段 4：路径 blob（后台预建，含 paths_of 全量重建）
    t0 = time.perf_counter()
    idx._build_path_blobs()
    t_path = time.perf_counter() - t0
    print(f"[阶段4] 路径blob(3.3M次路径重建): {t_path:.1f} s")
    print(f"        RSS after blob: {mem()[0]:.0f} MB  peak: {mem()[1]:.0f} MB")

    # 阶段 5：搜索延迟分解
    cases = [("选择性词", SearchSpec(text="kernel32")),
             ("极常见词(.dll命中11万)", SearchSpec(text="dll")),
             ("后缀倒排", SearchSpec(exts=["pdf"])),
             ("正则+字面预过滤", SearchSpec(text=r"^kernel32\.dll$", regex=True))]
    for name, spec in cases:
        t0 = time.perf_counter(); qr = idx.search(spec); ms = (time.perf_counter() - t0) * 1000
        print(f"[搜索] {name:<22} {qr.total_results:>8,} 命中  {ms:7.1f} ms")


if __name__ == "__main__":
    main()
