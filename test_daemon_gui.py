"""test_daemon_gui.py — 界面 + 常驻服务（HL_ENGINE=daemon）：两个窗口共享一份索引。

用法：python test_daemon_gui.py [盘符]   默认 E
"""
from __future__ import annotations

import os
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["HL_ENGINE"] = "daemon"
os.environ["HAIRLINE_PIPE"] = "hairline-gui-test"

DRIVE = (sys.argv[1] if len(sys.argv) > 1 else "E").upper()
os.environ["SIFT_SCAN_DRIVES"] = DRIVE
os.environ.pop("SIFT_SCAN_ROOTS", None)
os.environ["SIFT_NO_PERSIST"] = "1"
os.environ["SIFT_NO_WATCH"] = "1"

from PySide6.QtCore import QEventLoop, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import app as appmod  # noqa: E402
from hairline_client import DaemonBackend, is_available  # noqa: E402


def wait(cond, timeout=180.0) -> bool:
    loop = QEventLoop()
    t = QTimer()
    t.setInterval(50)
    t.timeout.connect(lambda: loop.quit() if cond() else None)
    t.start()
    QTimer.singleShot(int(timeout * 1000), loop.quit)
    loop.exec()
    t.stop()
    return cond()


def ready(win) -> bool:
    be = getattr(win.worker, "index", None)
    return be is not None and be.entry_count > 0


def main() -> int:
    fails = 0
    a = QApplication([])
    a.setStyleSheet(appmod.QSS)

    print(f"== 窗口 1（{DRIVE}: 盘，常驻服务）==")
    t0 = time.perf_counter()
    w1 = appmod.MainWindow()
    w1.show()
    ok = wait(lambda: ready(w1))
    t1 = time.perf_counter() - t0
    be1 = w1.worker.index
    print(f"   内核 {type(be1).__name__}  条目 {be1.entry_count:,}  就绪 {t1:.1f}s")
    fails += 0 if ok and type(be1).__name__ == "DaemonBackend" else 1
    print(f"{'PASS' if ok else 'FAIL'} 窗口 1 接入常驻服务")

    w1.search_edit.setText("everything-sdk")
    ok = wait(lambda: w1.model.rowCount() > 0, timeout=20)
    n1 = w1.model.rowCount()
    print(f"{'PASS' if ok else 'FAIL'} 窗口 1 查询: {n1} 行")
    fails += 0 if ok else 1

    print("== 窗口 2：共享同一索引 ==")
    t0 = time.perf_counter()
    w2 = appmod.MainWindow()
    w2.show()
    ok = wait(lambda: ready(w2), timeout=30)
    t2 = time.perf_counter() - t0
    be2 = w2.worker.index
    print(f"   就绪 {t2:.2f}s  条目 {be2.entry_count:,}")
    ok = ok and be2.entry_count == be1.entry_count and t2 < 5
    fails += 0 if ok else 1
    print(f"{'PASS' if ok else 'FAIL'} 窗口 2 秒接同一索引（{be2.entry_count:,}）")

    w2.search_edit.setText("everything-sdk")
    ok = wait(lambda: w2.model.rowCount() > 0, timeout=20)
    same = (w2.model.rowCount() == n1
            and w2.model.result_at(0).full_path == w1.model.result_at(0).full_path)
    fails += 0 if ok and same else 1
    print(f"{'PASS' if ok and same else 'FAIL'} 两个窗口结果一致")

    print("== 关掉窗口 1，服务与窗口 2 不受影响 ==")
    w1.close()
    time.sleep(0.3)
    ok = is_available()
    print(f"{'PASS' if ok else 'FAIL'} 服务仍在运行")
    fails += 0 if ok else 1
    w2.search_edit.setText("everything")
    ok = wait(lambda: w2.model.rowCount() > 0, timeout=20)
    print(f"{'PASS' if ok else 'FAIL'} 窗口 2 仍可查询")
    fails += 0 if ok else 1

    w2.close()
    # 清理：让服务退出
    try:
        DaemonBackend(drives=[DRIVE], pipe=os.environ["HAIRLINE_PIPE"]).shutdown()
    except Exception:
        pass
    time.sleep(0.6)

    print("ALL DAEMON+GUI TESTS PASSED" if fails == 0 else f"{fails} FAILURES")
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
