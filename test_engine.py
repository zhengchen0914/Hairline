"""test_engine.py — Hairline 引擎 fixture 自测（完全独立，不借助任何外部搜索软件）。

运行：python test_engine.py
"""
from __future__ import annotations

import os
import shutil
import tempfile
import time

from engine import NativeIndex, SearchSpec


def build_fixture() -> str:
    root = tempfile.mkdtemp(prefix="sift_fixture_")
    os.mkdir(os.path.join(root, "sub"))
    os.mkdir(os.path.join(root, "sub", "deep"))
    os.mkdir(os.path.join(root, "alpha_dir"))
    files = {
        "alpha.txt": b"a" * 100,
        "beta.log": b"b" * 300,
        "gamma.txt": b"c" * 200,
        os.path.join("sub", "alpha_notes.txt"): b"d" * 50,
        os.path.join("sub", "deep", "beta.log"): b"e" * 400,
    }
    for rel, data in files.items():
        with open(os.path.join(root, rel), "wb") as f:
            f.write(data)
    return root


def paths(qr):
    return sorted(r.full_path for r in qr.results)


def main() -> int:
    root = build_fixture()
    failures = 0
    try:
        idx = NativeIndex()
        t0 = time.perf_counter()
        idx.scan(roots=[root])
        print(f"fixture 索引: {idx.entry_count} 条目, {(time.perf_counter()-t0)*1000:.0f}ms")
        assert idx.entry_count == 9, idx.entry_count  # root+3文件+sub+2文件+deep+alpha_dir

        letter = root[0].upper()
        cases = [
            ("关键词", SearchSpec(text="alpha"), 3),
            ("后缀", SearchSpec(exts=["txt"]), 3),
            ("关键词+后缀", SearchSpec(text="alpha", exts=["txt"]), 2),
            ("结果内搜索", SearchSpec(refine="notes"), 1),
            ("正则", SearchSpec(text=r"^beta\.(log|txt)$", regex=True), 2),
            ("全词", SearchSpec(text="sub", whole_word=True), 1),
            ("匹配路径", SearchSpec(text="deep", match_path=True), 2),  # deep 目录自身 + 其下文件
            ("目录名命中", SearchSpec(text="deep"), 1),  # deep 目录自身按名字命中
            ("盘符过滤", SearchSpec(drives=[letter]), 9),
            ("盘符排除", SearchSpec(drives=["Z" if letter != "Z" else "Y"]), 0),
            (" files_only", SearchSpec(files_only=True), 5),
        ]
        for name, spec, want in cases:
            qr = idx.search(spec)
            ok = qr.total_results == want
            failures += 0 if ok else 1
            print(f"{'PASS' if ok else 'FAIL'} {name}: {qr.total_results} (期望 {want})")

        # 排序：size-desc 应为 deep/beta.log(400) > beta.log(300) > gamma.txt(200) ...
        qr = idx.search(SearchSpec(exts=["txt", "log"], sort="size-desc"))
        sizes = [r.size for r in qr.results]
        ok = sizes == sorted(sizes, reverse=True) and sizes[0] == 400
        failures += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'} 大小降序: {sizes}")

        # 分页
        qr = idx.search(SearchSpec(sort="name-asc", limit=3))
        qr2 = idx.search(SearchSpec(sort="name-asc", limit=3, offset=3))
        ok = qr.total_results == 9 and len(qr.results) == 3 and len(qr2.results) == 3
        ok = ok and not (set(paths(qr)) & set(paths(qr2)))
        failures += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'} 分页: total={qr.total_results} page1={len(qr.results)} page2={len(qr2.results)}")

        # 路径重建正确性
        qr = idx.search(SearchSpec(text="alpha_notes"))
        ok = qr.results and qr.results[0].full_path == os.path.join(root, "sub", "alpha_notes.txt")
        ok = ok and qr.results[0].path == os.path.join(root, "sub")
        failures += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'} 路径重建: {qr.results[0].full_path if qr.results else None}")

        # 性能：重复搜索耗时
        t0 = time.perf_counter()
        for _ in range(20):
            idx.search(SearchSpec(text="alpha"))
        print(f"20 次搜索合计 {(time.perf_counter()-t0)*1000:.0f}ms")
    finally:
        shutil.rmtree(root, ignore_errors=True)

    print("ALL ENGINE TESTS PASSED" if failures == 0 else f"{failures} FAILURES")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
