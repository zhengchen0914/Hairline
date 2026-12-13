"""test_rust_watch.py — Rust 索引的 ReadDirectoryChangesW 监控实测（fixture）。"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time

import hairline_core as hc


def wait(cond, timeout: float = 6.0) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return True
        time.sleep(0.05)
    return False


def total(idx: hc.Index, text: str) -> int:
    r = json.loads(idx.search_json(json.dumps({"text": text, "limit": 50})))
    return r["total"]


def main() -> int:
    root = tempfile.mkdtemp(prefix="hl_watch_")
    fails = 0
    try:
        with open(os.path.join(root, "base.txt"), "w") as f:
            f.write("base")
        idx = hc.Index()
        idx.scan_traversal([root])
        assert len(idx) >= 1

        started = idx.start_watch([])
        print(f"start_watch -> {started}")
        time.sleep(0.5)

        probe = os.path.join(root, "probe.txt")
        with open(probe, "w") as f:
            f.write("hello")
        ok = wait(lambda: total(idx, "probe.txt") == 1)
        fails += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'} 新建索引可见")

        with open(probe, "w") as f:
            f.write("hello world bigger")
        ok = wait(lambda: find_size(idx, probe) == 18)
        fails += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'} 修改后大小更新 (size={find_size(idx, probe)})")

        probe2 = os.path.join(root, "probe2.txt")
        os.replace(probe, probe2)
        ok = wait(lambda: total(idx, "probe2.txt") == 1 and total(idx, "probe.txt") == 0)
        fails += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'} 改名旧去新来")

        os.remove(probe2)
        ok = wait(lambda: total(idx, "probe2.txt") == 0)
        fails += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'} 删除后不可见")

        sub = os.path.join(root, "newdir")
        os.mkdir(sub)
        with open(os.path.join(sub, "inner.txt"), "w") as f:
            f.write("inner")
        ok = wait(lambda: total(idx, "inner.txt") == 1)
        fails += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'} 新目录 + 子文件可见")

        shutil.rmtree(sub)
        ok = wait(lambda: total(idx, "inner.txt") == 0)
        fails += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'} 目录删除后子树墓碑")

        idx.stop_watch()
        ok = not idx.is_watching()
        fails += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'} 停止监控")
    finally:
        shutil.rmtree(root, ignore_errors=True)

    print("ALL WATCH TESTS PASSED" if fails == 0 else f"{fails} FAILURES")
    return 0 if fails == 0 else 1


def find_size(idx: hc.Index, path: str):
    i = idx.find_by_path(path)
    if i is None:
        return None
    r = json.loads(idx.search_json(json.dumps({"text": "probe.txt", "limit": 50})))
    for h in r["hits"]:
        if h["full_path"] == path:
            return h["size"]
    return None


if __name__ == "__main__":
    raise SystemExit(main())
