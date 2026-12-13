"""bench_scan.py — 全盘扫描耗时基准（Rust 内核）。

用法：
    python bench_scan.py            # 遍历模式（无需管理员）
    python bench_scan.py --mft      # MFT 模式（需管理员）
结果写 .scan_bench.json
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import hairline_core as hc

OUT = Path(__file__).with_name(".scan_bench.json")


def main() -> None:
    res: dict = {"drives": hc.ready_drives(), "admin": hc.is_admin()}
    import sys

    if "--mft" in sys.argv:
        if not hc.is_admin():
            res["error"] = "需要管理员"
            OUT.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
            return
        idx = hc.Index()
        t = time.perf_counter()
        idx.scan_mft(hc.ready_drives())
        res["mft_seconds"] = round(time.perf_counter() - t, 2)
        res["mft_entries"] = len(idx)
        res["mft_stats_mb"] = round(json.loads(idx.stats_json())["total_bytes"] / 1048576)
    else:
        idx = hc.Index()
        t = time.perf_counter()
        idx.scan_traversal([f"{d}:\\" for d in hc.ready_drives()])
        res["traversal_seconds"] = round(time.perf_counter() - t, 2)
        res["traversal_entries"] = len(idx)
        res["traversal_stats_mb"] = round(json.loads(idx.stats_json())["total_bytes"] / 1048576)

    OUT.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(res, ensure_ascii=False))


if __name__ == "__main__":
    main()
