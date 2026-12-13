"""test_rust_persist.py — Rust 索引 save/load 往返 + 真实独立内存占用。

流程：阶段1（当前进程）从 Python 扫描灌入 → save 落盘；
      阶段2 起一个全新子进程，只 load + 查询，测「只有 Rust 索引」时的内存。
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
INDEX_FILE = HERE / "rust_index.hlid"

LOAD_SCRIPT = r"""
import ctypes, ctypes.wintypes as wt, json, time, sys
import hairline_core as hc
class PMC(ctypes.Structure):
    _fields_=[('cb',wt.DWORD),('PageFaultCount',wt.DWORD),('PeakWorkingSetSize',ctypes.c_size_t),('WorkingSetSize',ctypes.c_size_t),('QuotaPeakPagedPoolUsage',ctypes.c_size_t),('QuotaPagedPoolUsage',ctypes.c_size_t),('QuotaPeakNonPagedPoolUsage',ctypes.c_size_t),('QuotaNonPagedPoolUsage',ctypes.c_size_t),('PagefileUsage',ctypes.c_size_t),('PeakPagefileUsage',ctypes.c_size_t)]
_K = ctypes.WinDLL('kernel32', use_last_error=True); _K.GetCurrentProcess.restype = wt.HANDLE
_PS = ctypes.WinDLL('psapi'); _PS.GetProcessMemoryInfo.argtypes=[wt.HANDLE, ctypes.POINTER(PMC), wt.DWORD]; _PS.GetProcessMemoryInfo.restype=wt.BOOL
def rss():
    p=PMC(); p.cb=ctypes.sizeof(PMC); _PS.GetProcessMemoryInfo(_K.GetCurrentProcess(), ctypes.byref(p), p.cb)
    return p.WorkingSetSize/1048576, p.PeakWorkingSetSize/1048576
print(json.dumps({'baseline_rss': round(rss()[0])}))
idx = hc.Index()
t = time.perf_counter()
ok = idx.load(sys.argv[1])
load_s = time.perf_counter() - t
after = rss()
queries = [
    {'text':'kernel32','limit':1000},
    {'exts':['dll'],'limit':1000},
    {'text':'报告','limit':1000},
    {'match_path':True,'text':'filetool','limit':1000},
]
lat = []
for q in queries:
    t = time.perf_counter()
    r = json.loads(idx.search_json(json.dumps(q)))
    lat.append(round((time.perf_counter()-t)*1000, 2))
print(json.dumps({'loaded': ok, 'entries': len(idx), 'load_s': round(load_s, 2),
                  'rss_after_load': round(after[0]), 'peak_rss': round(after[1]),
                  'search_ms': lat, 'stats': json.loads(idx.stats_json())}))
"""


def main() -> int:
    drives = sys.argv[1:] or None
    from engine import NativeIndex, ready_drives

    drives = drives or ready_drives()
    print(f"== 阶段1：Python 扫描 {drives} → 灌入 Rust → 落盘 ==")
    idx = NativeIndex()
    idx.scan(drives=drives)
    keep, skipped = [], 0
    for i, n in enumerate(idx.names):
        try:
            n.encode("utf-8")
            keep.append(i)
        except UnicodeEncodeError:
            skipped += 1
    remap = {old: new for new, old in enumerate(keep)}
    rs = hc_index()
    rs.build_bulk(
        [idx.names[i] for i in keep],
        [remap.get(idx.parents[i], -1) if idx.parents[i] >= 0 else -1 for i in keep],
        [bool(idx.is_dir[i]) for i in keep],
        [idx.sizes[i] for i in keep],
        [idx.mtimes[i] for i in keep],
        [idx.drive_of[i] or "\x00" for i in keep],
    )
    rs.finish([f"{d}:\\" for d in drives], 1 if idx.mode == "mft" else 0)
    t = time.perf_counter()
    size = rs.save(str(INDEX_FILE))
    save_s = time.perf_counter() - t
    print(f"   条目 {len(rs):,}（跳过畸形名 {skipped}）")
    print(f"   落盘 {size / 1048576:.0f} MB, {save_s:.2f}s  →  {INDEX_FILE.name}")

    print("== 阶段2：全新进程只加载 Rust 索引 ==")
    py = sys.executable
    out = subprocess.run([py, "-c", LOAD_SCRIPT, str(INDEX_FILE)], cwd=str(HERE),
                         capture_output=True, text=True, timeout=600)
    lines = [ln for ln in out.stdout.strip().splitlines() if ln.startswith("{")]
    if len(lines) < 2:
        print("子进程输出异常：", out.stdout[-800:], out.stderr[-800:])
        return 1
    base = json.loads(lines[0])
    info = json.loads(lines[1])
    stats = info["stats"]
    print(f"   基线 RSS {base['baseline_rss']} MB（CPython 解释器）")
    print(f"   加载 {info['load_s']}s，条目 {info['entries']:,}，loaded={info['loaded']}")
    print(f"   加载后 RSS {info['rss_after_load']} MB（净增 "
          f"{info['rss_after_load'] - base['baseline_rss']} MB），峰值 {info['peak_rss']} MB")
    print(f"   索引自身 {stats['total_bytes'] / 1048576:.0f} MB")
    print(f"   搜索延迟: {info['search_ms']} ms（kernel32 / dll / 报告 / match_path）")
    ok = (info["loaded"] and info["entries"] > 100_000
          and info["rss_after_load"] < 900 and all(m < 500 for m in info["search_ms"]))
    print("\n结论：" + ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


def hc_index():
    import hairline_core as hc
    return hc.Index()


if __name__ == "__main__":
    raise SystemExit(main())
