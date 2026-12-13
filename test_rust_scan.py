"""test_rust_scan.py — Rust 扫描器 vs Python 扫描器：数量/内容/耗时对齐。

用法：
    python test_rust_scan.py            # 遍历模式（E 盘，无需管理员）
    python test_rust_scan.py --all      # 遍历模式全盘
    python test_rust_scan.py --mft      # MFT 模式（需管理员，用 RunAs 启动）
"""
from __future__ import annotations

import json
import os
import sys
import time

import hairline_core as hc
from engine import NativeIndex, ready_drives


def traversal(drives: list[str]) -> int:
    print(f"== 遍历模式对比（{drives}）==")
    py = NativeIndex()
    t = time.perf_counter()
    py.scan(drives=drives)
    t_py = time.perf_counter() - t
    print(f"Python: {py.entry_count:>9,} 条目  {t_py:6.2f}s")

    rs = hc.Index()
    roots = [f"{d}:\\" for d in drives]
    t = time.perf_counter()
    rs.scan_traversal(roots)
    t_rs = time.perf_counter() - t
    print(f"Rust  : {len(rs):>9,} 条目  {t_rs:6.2f}s  ({t_py / t_rs:.1f}x)")

    py_paths = {py.paths_of(i)[0] for i in range(py.entry_count)} if py.entry_count < 700_000 else None
    if py_paths is not None:
        rs_paths = {rs.full_path(i) for i in range(len(rs))}
        only_py = py_paths - rs_paths
        only_rs = rs_paths - py_paths
        print(f"   仅 Python: {len(only_py)}  仅 Rust: {len(only_rs)}")
        for p in list(only_py)[:3]:
            print(f"     仅 Python: {p[:110]}")
        for p in list(only_rs)[:3]:
            print(f"     仅 Rust  : {p[:110]}")
        same = not only_py and not only_rs
    else:
        delta = py.entry_count - len(rs)
        print(f"   条目差: {delta:+,}（链接/联结处理差异）")
        same = abs(delta) <= max(100, py.entry_count // 10000)

    print(f"   路径集合一致: {same}")
    return 0 if same else 1


def mft() -> int:
    from pathlib import Path

    result_path = Path(__file__).with_name(".mft_result.json")
    result: dict = {}

    def log(msg: str) -> None:
        print(msg, flush=True)
        result.setdefault("log", []).append(msg)

    if not hc.is_admin():
        result["error"] = "需要管理员权限（请用 RunAs 运行）"
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(result["error"])
        return 2
    drives = ["C"]
    log(f"== MFT 模式对比（{drives}）==")
    py = NativeIndex()
    t = time.perf_counter()
    py.scan_mft(drives=drives)
    t_py = time.perf_counter() - t
    log(f"Python: {py.entry_count:>9,} 条目  {t_py:6.2f}s")

    rs = hc.Index()
    t = time.perf_counter()
    rs.scan_mft(drives)
    t_rs = time.perf_counter() - t
    log(f"Rust  : {len(rs):>9,} 条目  {t_rs:6.2f}s  ({t_py / t_rs:.1f}x)")

    # 全集比对 + 磁盘存在性裁决（抽样比对不可靠：同名文件太多会被 limit 截断）
    rs_paths = {rs.full_path(i) for i in range(len(rs))}
    py_paths = {py.paths_of(i)[0] for i in range(py.entry_count)}
    only_rust = sorted(rs_paths - py_paths)
    only_py = sorted(py_paths - rs_paths)
    log(f"   路径集: rust {len(rs_paths):,} · python {len(py_paths):,}")
    log(f"   仅 Rust {len(only_rust):,} · 仅 Python {len(only_py):,}")

    def exists_ratio(paths: list[str], limit: int = 200) -> tuple[int, int]:
        step = max(1, len(paths) // limit)
        sample = paths[::step][:limit]
        return sum(1 for p in sample if os.path.exists(p)), len(sample)

    or_ok, or_n = exists_ratio(only_rust)
    op_ok, op_n = exists_ratio(only_py)
    log(f"   仅 Rust 抽样真实存在: {or_ok}/{or_n}（C: 为活系统盘，个别为扫描后被删除）")
    log(f"   仅 Python 抽样真实存在: {op_ok}/{op_n}")
    verdict = ("Rust 更完整" if (or_n == 0 or or_ok >= or_n * 0.98) and (op_n == 0 or op_ok <= op_n // 10)
               else "需人工核查")
    log(f"   裁决: {verdict}")

    ok = t_rs < t_py and (or_n == 0 or or_ok >= or_n * 0.98) and (op_n == 0 or op_ok <= op_n // 10)
    log(f"   结论: {'PASS' if ok else 'FAIL'}")
    result.update({
        "python_entries": py.entry_count, "python_seconds": round(t_py, 2),
        "rust_entries": len(rs), "rust_seconds": round(t_rs, 2),
        "speedup": round(t_py / t_rs, 2),
        "rust_unique_paths": len(rs_paths), "python_unique_paths": len(py_paths),
        "only_rust": len(only_rust), "only_python": len(only_py),
        "only_rust_sample_exists": f"{or_ok}/{or_n}",
        "only_python_sample_exists": f"{op_ok}/{op_n}",
        "verdict": verdict, "pass": ok,
    })
    result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if ok else 1


def main() -> int:
    if "--mft" in sys.argv:
        return mft()
    drives = ready_drives() if "--all" in sys.argv else ["E"]
    return traversal(drives)


if __name__ == "__main__":
    raise SystemExit(main())
