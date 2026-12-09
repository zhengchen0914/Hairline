"""test_persist.py — 索引持久化 save/load/损坏回退/TTL 实测。"""
from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

import persist
from engine import NativeIndex, SearchSpec


def main() -> int:
    root = tempfile.mkdtemp(prefix="sift_persist_")
    tmp = Path(tempfile.mkdtemp(prefix="sift_persist_bin_")) / "index.bin"
    failures = 0
    try:
        for name in ("a.txt", "b.log", "c.txt"):
            with open(os.path.join(root, name), "w") as f:
                f.write(name * 10)
        os.mkdir(os.path.join(root, "sub"))
        with open(os.path.join(root, "sub", "d.txt"), "w") as f:
            f.write("dddd")
        idx = NativeIndex()
        idx.scan(roots=[root])
        persist.save(idx, tmp)
        loaded, age = persist.load(tmp, ttl=None)
        ok = loaded is not None and loaded.entry_count == idx.entry_count
        failures += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'} 加载条目数: {loaded.entry_count if loaded else None} vs {idx.entry_count}")

        specs = [SearchSpec(text="a"), SearchSpec(exts=["txt"]), SearchSpec(sort="size-desc"),
               SearchSpec(text="d", match_path=True)]
        for s in specs:
            q1, q2 = idx.search(s), loaded.search(s)
            same = ([r.full_path for r in q1.results] == [r.full_path for r in q2.results]
                    and q1.total_results == q2.total_results)
            failures += 0 if same else 1
            print(f"{'PASS' if same else 'FAIL'} 结果一致: {s}")

        ok = loaded.roots == idx.roots and loaded.mode == idx.mode
        failures += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'} roots/mode 保留")

        _, age0 = persist.load(tmp, ttl=0)
        ok = age0 is None
        failures += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'} TTL 过期回退")

        tmp.write_bytes(b"junk junk junk")
        bad, _ = persist.load(tmp, ttl=None)
        ok = bad is None
        failures += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'} 损坏回退")
    finally:
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(tmp.parent, ignore_errors=True)
    print("ALL PERSIST TESTS PASSED" if failures == 0 else f"{failures} FAILURES")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
