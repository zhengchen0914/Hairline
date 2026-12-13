"""test_daemon.py — B 阶段验证：常驻服务、多客户端共享、索引不随客户端消失。

用法：python test_daemon.py [盘符]   默认 E
"""
from __future__ import annotations

import json
import sys
import time

from engine import SearchSpec
from hairline_client import DaemonBackend, find_daemon_exe, is_available

PIPE = "hairline-selftest"
DRIVE = (sys.argv[1] if len(sys.argv) > 1 else "E").upper()


def main() -> int:
    fails = 0
    exe = find_daemon_exe()
    print(f"daemon exe: {exe}")
    if exe is None:
        print("找不到守护进程，跳过")
        return 1

    print(f"== 客户端 1：拉起守护进程（{DRIVE}: 盘）==")
    t0 = time.perf_counter()
    a = DaemonBackend(drives=[DRIVE], pipe=PIPE, mode="traversal")
    cold = time.perf_counter() - t0
    print(f"   {a.info()}")
    print(f"   就绪 {cold:.1f}s，条目 {a.entry_count:,}")
    ok = a.entry_count > 1000
    fails += 0 if ok else 1
    print(f"{'PASS' if ok else 'FAIL'} 客户端 1 建索引")

    t0 = time.perf_counter()
    qa = a.search(SearchSpec(text="everything-sdk", limit=50))
    t_a = (time.perf_counter() - t0) * 1000
    print(f"   查询 everything-sdk: {qa.total_results} 条，往返 {t_a:.1f} ms")

    print("== 客户端 2：第二个连接共享同一索引 ==")
    t0 = time.perf_counter()
    b = DaemonBackend(drives=[DRIVE], pipe=PIPE, autostart=False)
    attach = time.perf_counter() - t0
    print(f"   接入耗时 {attach:.2f}s，条目 {b.entry_count:,}")
    ok = attach < 2.0 and b.entry_count == a.entry_count
    fails += 0 if ok else 1
    print(f"{'PASS' if ok else 'FAIL'} 第二个客户端秒接且条目一致")

    qb = b.search(SearchSpec(text="everything-sdk", limit=50))
    same = [r.full_path for r in qa.results] == [r.full_path for r in qb.results]
    fails += 0 if same else 1
    print(f"{'PASS' if same else 'FAIL'} 两个客户端结果一致（{qb.total_results} 条）")

    print("== 关掉客户端 1，索引仍在 ==")
    a.close()
    time.sleep(0.3)
    qb2 = b.search(SearchSpec(text="everything-sdk", limit=50))
    ok = qb2.total_results == qb.total_results
    fails += 0 if ok else 1
    print(f"{'PASS' if ok else 'FAIL'} 客户端断开后服务不受影响（{qb2.total_results} 条）")

    print("== 变更监控：新建文件对两个客户端可见 ==")
    import os
    import tempfile

    root = tempfile.mkdtemp(dir=f"{DRIVE}:\\", prefix="hl_daemon_")
    try:
        probe = os.path.join(root, "daemon_probe.txt")
        with open(probe, "w") as f:
            f.write("x")
        deadline = time.time() + 8
        seen = 0
        while time.time() < deadline:
            seen = b.search(SearchSpec(text="daemon_probe", limit=10)).total_results
            if seen:
                break
            time.sleep(0.2)
        ok = seen >= 1
        fails += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'} 新文件经守护进程可见（监控在服务端）")
    finally:
        import shutil

        shutil.rmtree(root, ignore_errors=True)

    print("== 关闭服务 ==")
    b.shutdown()
    time.sleep(0.8)
    ok = not is_available()
    fails += 0 if ok else 1
    print(f"{'PASS' if ok else 'FAIL'} shutdown 后服务已退出")

    print("ALL DAEMON TESTS PASSED" if fails == 0 else f"{fails} FAILURES")
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
