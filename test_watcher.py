"""test_watcher.py — ReadDirectoryChangesW 监控实测（fixture，无需管理员）。"""
from __future__ import annotations

import os
import shutil
import tempfile
import time

from engine import NativeIndex, SearchSpec
from watcher import DirectoryWatcher


def wait(cond, timeout=6.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return True
        time.sleep(0.1)
    return False


def main() -> int:
    root = tempfile.mkdtemp(prefix="sift_watch_")
    failures = 0
    try:
        with open(os.path.join(root, "base.txt"), "w") as f:
            f.write("base")
        idx = NativeIndex()
        idx.scan(roots=[root])
        w = DirectoryWatcher(idx)
        w.start()
        time.sleep(0.6)

        probe = os.path.join(root, "probe.txt")
        with open(probe, "w") as f:
            f.write("hello")
        ok = wait(lambda: idx.search(SearchSpec(text="probe")).total_results >= 1)
        failures += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'} 新建可见")

        with open(probe, "w") as f:
            f.write("hello world bigger")
        ok = wait(lambda: any(r.size == 18 for r in idx.search(SearchSpec(text="probe")).results))
        failures += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'} 修改尺寸更新")

        probe2 = os.path.join(root, "probe2.txt")
        os.replace(probe, probe2)
        ok = wait(lambda: idx.search(SearchSpec(text="probe2")).total_results >= 1
                  and idx.search(SearchSpec(text="probe.txt")).total_results == 0)
        failures += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'} 改名旧去新来")

        os.remove(probe2)
        ok = wait(lambda: idx.search(SearchSpec(text="probe2")).total_results == 0)
        failures += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'} 删除墓碑")

        sub = os.path.join(root, "newdir")
        os.mkdir(sub)
        with open(os.path.join(sub, "inner.txt"), "w") as f:
            f.write("inner")
        ok = wait(lambda: idx.search(SearchSpec(text="inner")).total_results >= 1)
        failures += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'} 新目录+子文件可见")

        shutil.rmtree(sub)
        ok = wait(lambda: idx.search(SearchSpec(text="inner")).total_results == 0)
        failures += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'} 目录删除子树墓碑")

        w.stop()
        w.join(3)
        print(f"监控应用事件 {w.applied} 个, 错误 {w.errors}")
        failures += 0 if w.errors == 0 else 1
    finally:
        shutil.rmtree(root, ignore_errors=True)
    print("ALL WATCHER TESTS PASSED" if failures == 0 else f"{failures} FAILURES")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
