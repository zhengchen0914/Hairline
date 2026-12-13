"""test_daemon_idle.py — 空闲退出验证：客户端全断开后，服务应在超时后自行退出。"""

from __future__ import annotations

import os
import subprocess
import time

os.environ["HAIRLINE_IDLE_EXIT"] = "4"      # 空闲 4 秒即退出
os.environ["HAIRLINE_PIPE"] = "hairline-idle-test"

from hairline_client import DaemonBackend, default_pipe, is_available  # noqa: E402

PIPE = os.environ["HAIRLINE_PIPE"]


def daemon_pids() -> list[int]:
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "(Get-CimInstance Win32_Process -Filter \"Name='hairline-daemon.exe'\" | "
         "Where-Object { $_.CommandLine -like '*hairline-idle-test*' }).ProcessId"],
        capture_output=True, text=True, timeout=30,
    ).stdout
    return [int(x) for x in out.split() if x.strip().isdigit()]


def main() -> int:
    fails = 0
    print("== 启动服务（idle-exit=4s）==")
    be = DaemonBackend(drives=["E"], mode="traversal", pipe=PIPE)
    info = be.ping()
    print(f"   pid={info.get('pid')} idle_exit={info.get('idle_exit_secs')}s 条目 {be.entry_count:,}")
    ok = info.get("idle_exit_secs") == 4
    fails += 0 if ok else 1
    print(f"{'PASS' if ok else 'FAIL'} 服务端确认 idle-exit 配置")

    print("== 保持连接时不应退出（等 6 秒 > 超时）==")
    for _ in range(6):
        time.sleep(1)
        be.ping()
    ok = is_available()
    fails += 0 if ok else 1
    print(f"{'PASS' if ok else 'FAIL'} 有客户端连接时服务存活（已超过 4 秒）")

    print("== 断开客户端，等待空闲退出 ==")
    pid = info.get("pid")
    be.close()
    # 注意：不能用 is_available() 轮询——它每次都会新建连接，会不断刷新空闲计时
    t0 = time.time()
    exited = False
    while time.time() - t0 < 25:
        time.sleep(0.5)
        if not daemon_pids():
            exited = True
            break
    took = time.time() - t0
    fails += 0 if exited else 1
    print(f"{'PASS' if exited else 'FAIL'} 服务已自动退出（断开后 {took:.1f}s，pid {pid}）")

    ok = not is_available()
    fails += 0 if ok else 1
    print(f"{'PASS' if ok else 'FAIL'} 管道已不可连接")

    print("ALL IDLE-EXIT TESTS PASSED" if fails == 0 else f"{fails} FAILURES")
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
