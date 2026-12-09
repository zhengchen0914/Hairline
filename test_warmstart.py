"""test_warmstart.py — 暖启动端到端：首启建索引→关闭保存→二启秒级加载。"""
from __future__ import annotations

import os
import time

os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["SIFT_SCAN_DRIVES"] = "E"
os.environ["SIFT_NO_WATCH"] = "1"

from PySide6.QtCore import QEventLoop, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import app as appmod  # noqa: E402
import persist  # noqa: E402


def wait(cond, timeout=120):
    loop = QEventLoop()
    t = QTimer()
    t.setInterval(100)
    t.timeout.connect(lambda: loop.quit() if cond() else None)
    t.start()
    QTimer.singleShot(timeout * 1000, loop.quit)
    loop.exec()
    t.stop()
    return cond()


def main() -> int:
    persist.default_path().unlink(missing_ok=True)
    a = QApplication([])
    w = appmod.MainWindow()
    w.show()
    ok = wait(lambda: w.worker.index.entry_count > 0
              and not w.worker._scan_thread.is_alive())
    assert ok, "首启索引失败"
    n1 = w.worker.index.entry_count
    s1 = w.worker.index.scan_seconds
    w.close()  # 触发保存
    assert persist.default_path().exists(), "退出未保存"

    t0 = time.perf_counter()
    w2 = appmod.MainWindow()
    w2.show()
    ok = wait(lambda: w2.worker.index.entry_count > 0
              and not w2.worker._scan_thread.is_alive(), timeout=30)
    load_s = time.perf_counter() - t0
    assert ok, "二启加载失败"
    n2 = w2.worker.index.entry_count
    s2 = w2.worker.index.scan_seconds
    w2.close()
    ok = n1 == n2 and s2 == 0.0 and load_s < 15
    print(f"{'PASS' if ok else 'FAIL'} 暖启动: 首启 {n1:,} 条目/{s1:.1f}s → "
          f"二启 {n2:,} 条目/加载 {load_s:.1f}s (scan_seconds={s2})")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
