"""bench.py — 搜索延迟基准：全量索引下各类查询的耗时与命中数。"""
from __future__ import annotations

import time

import persist
from engine import NativeIndex, SearchSpec, ready_drives


def main() -> None:
    want = sorted(f"{l}:\\" for l in ready_drives())
    idx, age = persist.load()
    if idx is None or sorted(idx.roots) != want:
        idx = NativeIndex()
        t0 = time.perf_counter()
        idx.scan()
        print(f"scan: {idx.entry_count:,} entries in {time.perf_counter()-t0:.1f}s")
        persist.save(idx)
    else:
        print(f"warm cache: {idx.entry_count:,} entries, age {age:.0f}s")

    t0 = time.perf_counter()
    idx.prebuild()
    print(f"prebuild: {(time.perf_counter()-t0)*1000:.0f} ms (startup one-time)")
    t0 = time.perf_counter()
    while getattr(idx, "_path_low", None) is None and time.perf_counter() - t0 < 60:
        time.sleep(0.2)
    print(f"path blob ready: {(time.perf_counter()-t0)*1000:.0f} ms (background)")

    queries = [
        ("选择性词", SearchSpec(text="kernel32")),
        ("常见后缀", SearchSpec(exts=["dll"])),
        ("中文词", SearchSpec(text="报告")),
        ("正则", SearchSpec(text=r"^Everything(32|64)\.dll$", regex=True)),
        ("全词", SearchSpec(text="sdk", whole_word=True)),
        ("匹配路径", SearchSpec(text="filetool", match_path=True)),
        ("多词AND", SearchSpec(text="microsoft windows")),
        ("极常见词", SearchSpec(text="dll")),
    ]
    for name, s in queries:
        t0 = time.perf_counter()
        qr = idx.search(s)
        ms = (time.perf_counter() - t0) * 1000
        print(f"{name:<8} total={qr.total_results:>8,}  {ms:8.1f} ms")


if __name__ == "__main__":
    main()
