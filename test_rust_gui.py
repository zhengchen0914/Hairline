"""test_rust_gui.py — 端到端：界面 + Rust 内核（真盘），含暖启动与监控。

用法：python test_rust_gui.py [盘符]   默认 E
"""
from __future__ import annotations

import os
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["HL_ENGINE"] = "rust"

DRIVE = (sys.argv[1] if len(sys.argv) > 1 else "E").upper()
os.environ["SIFT_SCAN_DRIVES"] = DRIVE
os.environ.pop("SIFT_SCAN_ROOTS", None)

from PySide6.QtCore import QEventLoop, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import app as appmod  # noqa: E402
from engine import SearchSpec  # noqa: E402
from rust_backend import persist_path  # noqa: E402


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


def scan_done(win) -> bool:
    be = getattr(win.worker, "index", None)
    if be is None:
        return False
    try:
        return be.entry_count > 0 and bool(getattr(be, "scan_seconds", 0) or True)
    except Exception:
        return False


def main() -> int:
    fails = 0
    persist_path().unlink(missing_ok=True)
    a = QApplication([])
    a.setStyleSheet(appmod.QSS)

    print(f"== 冷启动（{DRIVE}: 盘，Rust 内核）==")
    t0 = time.perf_counter()
    win = appmod.MainWindow()
    win.show()
    ok = wait(lambda: scan_done(win) and win.worker.index.entry_count > 1000)
    cold = time.perf_counter() - t0
    be = win.worker.index
    print(f"   条目 {be.entry_count:,}  就绪 {cold:.1f}s  内核 {type(be).__name__}")
    fails += 0 if ok else 1

    # UI 查询
    win.search_edit.setText("everything-sdk")
    ok = wait(lambda: win.model.rowCount() > 0, timeout=30)
    n = win.model.rowCount()
    row0 = win.model.result_at(0).full_path if n else None
    print(f"{'PASS' if ok else 'FAIL'} UI 查询 everything-sdk: {n} 行，首行 {row0}")
    fails += 0 if ok else 1

    # 与内核直接查询对比（同一 spec）
    qr = be.search(SearchSpec(text="everything-sdk", limit=1000))
    same = qr.total_results == win._total
    print(f"{'PASS' if same else 'FAIL'} UI 与内核计数一致: {win._total} vs {qr.total_results}")
    fails += 0 if same else 1

    # 监控：界面启动时已挂上
    watching = getattr(be, "is_watching", lambda: False)()
    print(f"{'PASS' if watching else 'FAIL'} 变更监控已启动")
    fails += 0 if watching else 1

    win.close()          # 触发保存
    saved = persist_path().exists()
    print(f"{'PASS' if saved else 'FAIL'} 退出后 Rust 索引已落盘: {persist_path().name}")
    fails += 0 if saved else 1

    print("== 暖启动（第二次打开）==")
    t0 = time.perf_counter()
    win2 = appmod.MainWindow()
    win2.show()
    ok = wait(lambda: (getattr(win2.worker, "index", None) is not None
                       and win2.worker.index.entry_count > 1000), timeout=30)
    warm = time.perf_counter() - t0
    be2 = win2.worker.index
    print(f"   条目 {be2.entry_count:,}  就绪 {warm:.1f}s（冷启动 {cold:.1f}s）")
    ok = ok and warm < cold
    print(f"{'PASS' if ok else 'FAIL'} 暖启动快于冷启动")
    fails += 0 if ok else 1

    # 暖启动后查询仍可用
    win2.search_edit.setText("everything-sdk")
    ok = wait(lambda: win2.model.rowCount() > 0, timeout=20)
    print(f"{'PASS' if ok else 'FAIL'} 暖启动后查询可用")
    fails += 0 if ok else 1
    win2.close()

    print("ALL GUI+ENGINE TESTS PASSED" if fails == 0 else f"{fails} FAILURES")
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
