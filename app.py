"""app.py — Hairline：自主索引的桌面文件搜索工具（独立项目，PySide6）。

不依赖任何外部搜索软件：索引由 engine.NativeIndex 自主建立。
运行：python app.py
自检：SIFT_SELFTEST=1 python app.py（fixture 离屏搜索，退出码 0=通过）
环境变量：SIFT_SCAN_DRIVES=E,D 限定扫描盘；SIFT_SCAN_ROOTS=路径;路径 限定扫描根。
"""
from __future__ import annotations

import csv
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from PySide6.QtCore import (
    QMutex, QMutexLocker, Qt, QThread, QTimer, QWaitCondition, Signal,
    QStorageInfo, QAbstractTableModel, QModelIndex,
)
from PySide6.QtGui import QAction, QIcon, QKeySequence
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFileDialog, QFrame, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox,
    QPushButton, QStyle, QStatusBar, QSystemTrayIcon, QTableView, QVBoxLayout, QWidget,
    QAbstractItemView,
)

from engine import NativeIndex, SearchSpec, Result, ready_drives
from rust_backend import make_backend, available as rust_available
from version import __version__
import mft
import persist
import watcher

PAGE_SIZE = 1000
DEBOUNCE_MS = 250

TYPE_CATEGORIES = {
    "图片": "jpg;jpeg;png;gif;bmp;webp;svg;ico;tif;tiff;heic;avif;psd",
    "视频": "mp4;mkv;avi;mov;wmv;flv;webm;m4v;mpg;mpeg;3gp;ts;rmvb;rm;vob",
    "音频": "mp3;flac;wav;aac;m4a;ogg;wma;ape;opus;mid;midi;aiff",
    "文档": "pdf;doc;docx;xls;xlsx;ppt;pptx;wps;et;dps;odt;ods;odp;rtf",
    "文本": "txt;md;log;ini;cfg;conf;json;xml;yaml;yml;csv;html;htm",
    "代码": "py;js;ts;c;cpp;h;hpp;java;go;rs;cs;php;rb;sh;bat;cmd;ps1;sql;vue;jsx;tsx",
    "压缩包": "zip;rar;7z;tar;gz;bz2;xz;iso;cab",
    "程序": "exe;msi;apk;appx;msix",
}

COLUMNS = [("名称", "name"), ("大小", "size"), ("修改时间", "date-modified"), ("所在路径", "path")]

QSS = """
QWidget { font-family: "Microsoft YaHei UI","Segoe UI",sans-serif; font-size: 13px; color: #1B1F27; }
QMainWindow, QWidget#central { background: #F6F7F9; }
QLabel { background: transparent; }
QLabel[role="caption"], QLabel[role="hint"] { color: #5B6472; font-size: 12px; }
QLineEdit { background: #FFF; border: 1px solid #E4E7EC; border-radius: 8px; padding: 0 12px;
    min-height: 32px; selection-background-color: #2F5FE3; selection-color: #FFF; }
QLineEdit:focus { border-color: #2F5FE3; }
QLineEdit#searchEdit { font-size: 14px; min-height: 40px; }
QCheckBox { background: transparent; color: #5B6472; font-size: 12px; spacing: 6px; }
QCheckBox[chip="true"] { background: #F1F3F6; border: 1px solid #E4E7EC; border-radius: 4px; padding: 4px 10px; }
QCheckBox[chip="true"]:checked { background: #EDF2FE; border-color: #B9CBF5; color: #24429E; }
QComboBox { background: #FFF; border: 1px solid #E4E7EC; border-radius: 8px; padding: 0 12px; min-height: 32px; }
QComboBox:disabled { background: #F1F3F6; color: #9AA1AC; }
QComboBox QAbstractItemView { background: #FFF; border: 1px solid #E4E7EC;
    selection-background-color: #EDF2FE; selection-color: #1B1F27; outline: none; }
QPushButton { background: #FFF; border: 1px solid #E4E7EC; border-radius: 8px; padding: 0 16px; min-height: 32px; }
QPushButton:hover { background: #F6F8FB; border-color: #C6CBD4; }
QPushButton:disabled { background: #F6F7F9; color: #9AA1AC; }
QPushButton#btnAllDrives { min-height: 26px; padding: 0 12px; font-size: 12px; border-radius: 4px; }
QFrame#filterPanel { background: #FFF; border: 1px solid #E4E7EC; border-radius: 8px; }
QTableView { background: #FFF; border: 1px solid #E4E7EC; border-radius: 8px;
    gridline-color: transparent; selection-background-color: #EDF2FE; selection-color: #1B1F27; }
QTableView::item { padding: 0 8px; border-bottom: 1px solid #F0F2F5; }
QTableView::item:hover { background: #F8FAFC; }
QHeaderView::section { background: #FFF; color: #5B6472; font-size: 12px; padding: 8px;
    border: none; border-bottom: 1px solid #E4E7EC; }
QStatusBar { background: #F6F7F9; color: #5B6472; font-size: 12px; }
QStatusBar::item { border: none; }
QMenu { background: #FFF; border: 1px solid #E4E7EC; padding: 4px; }
QMenu::item { padding: 6px 24px 6px 12px; border-radius: 4px; }
QMenu::item:selected { background: #EDF2FE; }
QMenu::separator { height: 1px; background: #E4E7EC; margin: 4px 8px; }
QScrollBar:vertical { background: #FFF; width: 10px; }
QScrollBar::handle:vertical { background: #D3D8E0; border-radius: 4px; min-height: 32px; }
QScrollBar::add-line, QScrollBar::sub-line { height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
"""


def human_size(n):
    if n is None or n < 0:
        return "-"
    if n < 1024:
        return f"{n} B"
    for unit in ("KB", "MB", "GB", "TB"):
        n /= 1024
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}"
    return f"{n} B"


class SearchWorker(QThread):
    query_done = Signal(int, object)
    index_progress = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._mutex = QMutex()
        self._wake = QWaitCondition()
        self._pending = None
        self._stop = False
        self.index = None   # _do_scan 里按 HL_ENGINE 选择内核

    def request(self, seq, spec):
        with QMutexLocker(self._mutex):
            self._pending = (seq, spec)
            self._wake.wakeOne()

    def stop(self):
        with QMutexLocker(self._mutex):
            self._stop = True
            self._wake.wakeOne()
        w = getattr(self, "_watcher", None)
        if w:
            w.stop()
        idx = getattr(self, "index", None)
        if idx is not None and hasattr(idx, "stop_watch"):
            try:
                idx.stop_watch()
            except Exception:
                pass
        self.wait(5000)

    def run(self):
        # 渐进索引：扫描在后台线程，查询立即服务（部分索引），扫完自动刷新
        self._last = None
        self._scan_thread = threading.Thread(target=self._do_scan, daemon=True,
                                             name="hairline-scan")
        self._scan_thread.start()
        while True:
            with QMutexLocker(self._mutex):
                while self._pending is None and not self._stop:
                    self._wake.wait(self._mutex)
                if self._stop:
                    return
                seq, spec = self._pending
                self._pending = None
            self._last = (seq, spec)
            # 内核尚未就绪（扫描线程还在建索引）：等它建好再查，
            # 否则会拿到 None 直接报错（早期查询常发生）
            waited = 0.0
            while self.index is None and not self._stop and waited < 60.0:
                time.sleep(0.02)
                waited += 0.02
            if self.index is None:
                self.query_done.emit(seq, {"error": RuntimeError("索引尚未就绪"), "result": None})
                continue
            try:
                qr = self.index.search(spec)
                self.query_done.emit(seq, {"error": None, "result": qr})
            except Exception as e:
                self.query_done.emit(seq, {"error": e, "result": None})

    def _do_scan(self):
        try:
            roots_env = os.environ.get("SIFT_SCAN_ROOTS")
            drives_env = os.environ.get("SIFT_SCAN_DRIVES")
            drives = drives_env.split(",") if drives_env else None
            letters = drives or ready_drives()
            intended = ([os.path.abspath(r) for r in roots_env.split(";")] if roots_env
                        else [f"{l}:\\" for l in letters])
            backend = make_backend(drives=letters)   # HL_ENGINE=rust/daemon/python
            self.index = backend
            kind = getattr(backend, "name", "python")
            is_rust = kind == "rust"
            is_daemon = kind == "daemon"
            self.index_progress.emit(
                f"内核: {'常驻服务' if is_daemon else ('Rust' if is_rust else 'Python')}")

            warm = False
            if is_daemon:
                # 索引由守护进程持有：连接即用，无需本地缓存
                backend.scan(drives=letters, progress=lambda s: self.index_progress.emit(s))
            elif not os.environ.get("SIFT_NO_PERSIST"):
                try:
                    if is_rust:
                        warm = backend.load() and sorted(backend.roots) == sorted(intended)
                        if warm:
                            self.index_progress.emit(
                                f"暖启动 · Rust 缓存 · {backend.entry_count:,} 条目")
                    else:
                        loaded, age = persist.load()
                        if loaded is not None and sorted(loaded.roots) == sorted(intended):
                            self.index = loaded
                            warm = True
                            self.index_progress.emit(
                                f"暖启动 · 缓存 {age:.0f}s 前 · {loaded.info()}")
                except Exception:
                    warm = False

            if not warm and not is_daemon:
                use_mft = (
                    not roots_env
                    and os.environ.get("SIFT_ENGINE") != "traversal"
                    and mft.is_admin()
                )
                if use_mft:
                    try:
                        self.index.scan_mft(drives=letters,
                                            progress=lambda s: self.index_progress.emit(s))
                    except Exception:
                        self.index.scan(roots=None, drives=letters,
                                        progress=lambda s: self.index_progress.emit(s))
                else:
                    self.index.scan(
                        roots=roots_env.split(";") if roots_env else None,
                        drives=letters,
                        progress=lambda s: self.index_progress.emit(s),
                    )

            if not is_rust and not is_daemon:
                # Python 内核的加速结构需要按全量重建
                self.index._name_low = None
                self.index._path_low = None
                self.index._ext_post = None
                self.index_progress.emit("建立搜索加速结构…")
                self.index.prebuild()

            if not os.environ.get("SIFT_NO_WATCH") and not is_daemon:
                if is_rust:
                    if self.index.start_watch(intended):
                        self.index_progress.emit("变更监控已启动（Rust RDW）")
                else:
                    self._watcher = watcher.DirectoryWatcher(self.index)
                    self._watcher.start()
            elif is_daemon:
                self.index_progress.emit("变更监控由常驻服务负责")

            self.index_progress.emit(self.index.info())
            if self._last:
                seq, spec = self._last
                try:
                    qr = self.index.search(spec)
                    self.query_done.emit(seq, {"error": None, "result": qr})
                except Exception as e:
                    self.query_done.emit(seq, {"error": e, "result": None})
        except Exception as e:
            import traceback
            traceback.print_exc()
            self.query_done.emit(-1, {"error": e, "result": None})


class ResultModel(QAbstractTableModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._rows: list[Result] = []
        self._sort_col, self._sort_desc = 0, False
        style = QApplication.style()
        self._dir_icon = style.standardIcon(QStyle.SP_DirIcon)
        self._file_icon = style.standardIcon(QStyle.SP_FileIcon)

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent=QModelIndex()):
        return len(COLUMNS)

    def set_results(self, rows):
        self.beginResetModel()
        self._rows = rows
        self.endResetModel()

    def append_results(self, rows):
        if not rows:
            return
        first = len(self._rows)
        self.beginInsertRows(QModelIndex(), first, first + len(rows) - 1)
        self._rows.extend(rows)
        self.endInsertRows()

    def result_at(self, row):
        return self._rows[row] if 0 <= row < len(self._rows) else None

    def set_sort(self, col, desc):
        old = self._sort_col
        self._sort_col, self._sort_desc = col, desc
        for s in {old, col}:
            self.headerDataChanged.emit(Qt.Horizontal, s, s)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal:
            if role == Qt.DisplayRole:
                text = COLUMNS[section][0]
                if section == self._sort_col:
                    text += " ▼" if self._sort_desc else " ▲"
                return text
            if role == Qt.TextAlignmentRole:
                return int(Qt.AlignRight | Qt.AlignVCenter) if section == 1 else int(Qt.AlignLeft | Qt.AlignVCenter)
        return None

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        r = self._rows[index.row()]
        col = index.column()
        if role == Qt.DisplayRole:
            if col == 0:
                return r.name
            if col == 1:
                return "-" if r.is_folder else human_size(r.size)
            if col == 2:
                return r.date_modified.strftime("%Y-%m-%d %H:%M") if r.date_modified else "-"
            return r.path
        if role == Qt.DecorationRole and col == 0:
            return self._dir_icon if r.is_folder else self._file_icon
        if role == Qt.TextAlignmentRole and col == 1:
            return int(Qt.AlignRight | Qt.AlignVCenter)
        if role == Qt.ToolTipRole and col in (0, 3):
            return r.full_path
        return None

    def flags(self, index):
        return Qt.ItemIsSelectable | Qt.ItemIsEnabled


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Hairline · 文件搜索")
        self.resize(1080, 680)
        self.setMinimumSize(860, 520)
        self._seq = 0
        self._pending_append = False
        self._sort_col, self._sort_desc = 0, False
        self._total = 0
        self._build_ui()
        self.worker = SearchWorker(self)
        self.worker.query_done.connect(self._on_query_done)
        self.worker.index_progress.connect(lambda s: self.statusBar().showMessage(s))
        self.worker.start()
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(DEBOUNCE_MS)
        self._debounce.timeout.connect(lambda: self.do_search())
        self.search_edit.setFocus()
        self.statusBar().showMessage("正在建立索引…")
        self._really_quit = False
        self.tray: QSystemTrayIcon | None = None
        self._init_tray()

    def _build_ui(self):
        central = QWidget(self)
        central.setObjectName("central")
        root = QVBoxLayout(central)
        root.setContentsMargins(16, 16, 16, 8)
        root.setSpacing(12)

        self.search_edit = QLineEdit()
        self.search_edit.setObjectName("searchEdit")
        self.search_edit.setPlaceholderText("搜索文件名…  多个词用空格分隔＝同时包含")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(lambda _=None: self._debounce.start())
        self.search_edit.returnPressed.connect(lambda: self.do_search())
        root.addWidget(self.search_edit)

        panel = QFrame()
        panel.setObjectName("filterPanel")
        panel.setAttribute(Qt.WA_StyledBackground, True)
        pv = QVBoxLayout(panel)
        pv.setContentsMargins(12, 12, 12, 12)
        pv.setSpacing(8)
        root.addWidget(panel)

        def caption(text):
            lb = QLabel(text)
            lb.setProperty("role", "caption")
            lb.setFixedWidth(84)
            lb.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            return lb

        row = QHBoxLayout(); row.setSpacing(8)
        row.addWidget(caption("在结果中搜索"))
        self.refine_edit = QLineEdit()
        self.refine_edit.setPlaceholderText("可选：在结果范围内再过滤，对全部命中生效")
        self.refine_edit.setClearButtonEnabled(True)
        self.refine_edit.textChanged.connect(lambda _=None: self._debounce.start())
        self.refine_edit.returnPressed.connect(lambda: self.do_search())
        row.addWidget(self.refine_edit, 1)
        pv.addLayout(row)

        row = QHBoxLayout(); row.setSpacing(8)
        row.addWidget(caption("盘符"))
        self.drive_checks = {}
        letters = sorted({
            v.rootPath()[0].upper()
            for v in QStorageInfo.mountedVolumes()
            if v.isReady() and len(v.rootPath()) >= 2 and v.rootPath()[1] == ":"
        })
        for letter in letters:
            cb = QCheckBox(f"{letter}:")
            cb.setProperty("chip", True)
            cb.setChecked(True)
            cb.toggled.connect(lambda _=False: self.do_search())
            self.drive_checks[letter] = cb
            row.addWidget(cb)
        self.btn_all_drives = QPushButton("全选")
        self.btn_all_drives.setObjectName("btnAllDrives")
        self.btn_all_drives.setFixedWidth(56)
        self.btn_all_drives.clicked.connect(self._select_all_drives)
        row.addWidget(self.btn_all_drives)
        row.addStretch(1)
        pv.addLayout(row)

        row = QHBoxLayout(); row.setSpacing(8)
        row.addWidget(caption("类型"))
        self.type_combo = QComboBox()
        self.type_combo.addItem("全部类型")
        self.type_combo.addItems(TYPE_CATEGORIES.keys())
        self.type_combo.setFixedWidth(110)
        self.type_combo.currentIndexChanged.connect(lambda _=0: self.do_search())
        row.addWidget(self.type_combo)
        self.ext_edit = QLineEdit()
        self.ext_edit.setPlaceholderText("精确后缀（可选，优先于大类）：如 pdf,docx 或 .mp4;.mkv")
        self.ext_edit.setClearButtonEnabled(True)
        self.ext_edit.textChanged.connect(self._on_ext_changed)
        row.addWidget(self.ext_edit, 1)
        pv.addLayout(row)

        row = QHBoxLayout(); row.setSpacing(8)
        row.addWidget(caption(""))
        self.cb_case = QCheckBox("区分大小写")
        self.cb_path = QCheckBox("匹配路径")
        self.cb_word = QCheckBox("全词匹配")
        self.cb_regex = QCheckBox("正则表达式")
        for cb in (self.cb_case, self.cb_path, self.cb_word, self.cb_regex):
            cb.toggled.connect(lambda _=False: self.do_search())
            row.addWidget(cb)
        row.addStretch(1)
        self.hint_label = QLabel("")
        self.hint_label.setProperty("role", "hint")
        row.addWidget(self.hint_label)
        pv.addLayout(row)

        self.model = ResultModel(self)
        self.table = QTableView()
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setWordWrap(False)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(32)
        self.table.viewport().setMouseTracking(True)
        self.table.doubleClicked.connect(self._open_index)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._context_menu)
        header = self.table.horizontalHeader()
        header.setSectionsClickable(True)
        header.setSortIndicatorShown(False)
        header.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        header.sectionClicked.connect(self._header_clicked)
        header.setSectionResizeMode(3, QHeaderView.Stretch)
        self.table.setColumnWidth(0, 340)
        self.table.setColumnWidth(1, 90)
        self.table.setColumnWidth(2, 140)
        root.addWidget(self.table, 1)

        bottom = QHBoxLayout(); bottom.setSpacing(8)
        self.stats_label = QLabel("就绪")
        self.stats_label.setProperty("role", "hint")
        bottom.addWidget(self.stats_label, 1)
        self.btn_more = QPushButton("加载更多")
        self.btn_more.setEnabled(False)
        self.btn_more.clicked.connect(lambda: self.do_search(append=True))
        bottom.addWidget(self.btn_more)
        self.btn_export = QPushButton("导出 CSV")
        self.btn_export.setEnabled(False)
        self.btn_export.clicked.connect(self._export_csv)
        bottom.addWidget(self.btn_export)
        root.addLayout(bottom)

        self.setCentralWidget(central)
        self.setStatusBar(QStatusBar())
        self.version_label = QLabel(f"v{__version__}")
        self.version_label.setProperty("role", "caption")
        self.statusBar().addPermanentWidget(self.version_label)
        sc = QAction(self); sc.setShortcut(QKeySequence("Ctrl+F"))
        sc.triggered.connect(lambda: (self.search_edit.setFocus(), self.search_edit.selectAll()))
        self.addAction(sc)
        sc = QAction(self); sc.setShortcut(QKeySequence("F5"))
        sc.triggered.connect(lambda: self.do_search())
        self.addAction(sc)

    # -- 搜索调度 ----------------------------------------------------------

    def _select_all_drives(self):
        for cb in self.drive_checks.values():
            cb.blockSignals(True); cb.setChecked(True); cb.blockSignals(False)
        self.do_search()

    def _on_ext_changed(self, _=None):
        exts = self._parse_exts(self.ext_edit.text())
        self.type_combo.setEnabled(not exts and not self.cb_regex.isChecked())
        self._debounce.start()

    @staticmethod
    def _parse_exts(text):
        import re
        out = []
        for tok in re.split(r"[,;，；\s]+", text.strip()):
            tok = tok.lstrip(".").lower()
            if tok and re.fullmatch(r"[a-z0-9]+", tok) and tok not in out:
                out.append(tok)
        return out

    def _sort_key(self):
        base = COLUMNS[self._sort_col][1]
        return f"{base}-desc" if self._sort_desc else f"{base}-asc"

    def do_search(self, append=False):
        raw = self.search_edit.text().strip()
        refine = self.refine_edit.text().strip()
        regex_on = self.cb_regex.isChecked()
        checked = [l for l, cb in self.drive_checks.items() if cb.isChecked()]
        if self.drive_checks and not checked:
            self._seq += 1
            self.model.set_results([])
            self._total = 0
            self._update_stats()
            self.statusBar().showMessage("请至少勾选一个盘符，或点「全选」")
            return
        drives = checked if checked and len(checked) < len(self.drive_checks) else None
        exts = self._parse_exts(self.ext_edit.text())
        if not exts and not regex_on:
            cat = self.type_combo.currentText()
            if cat in TYPE_CATEGORIES:
                exts = TYPE_CATEGORIES[cat].split(";")
        if not (raw or refine or exts or drives):
            self._seq += 1
            self.model.set_results([])
            self._total = 0
            self._update_stats()
            self.statusBar().showMessage("输入关键词开始搜索")
            return
        self._seq += 1
        self._pending_append = append
        spec = SearchSpec(
            text=raw, refine=refine, drives=drives, exts=exts, files_only=bool(exts),
            match_case=self.cb_case.isChecked(), match_path=self.cb_path.isChecked(),
            whole_word=self.cb_word.isChecked(), regex=regex_on, sort=self._sort_key(),
            offset=len(self.model._rows) if append else 0, limit=PAGE_SIZE,
        )
        self.worker.request(self._seq, spec)
        if not append:
            self.statusBar().showMessage("搜索中…")

    def _on_query_done(self, seq, outcome):
        if seq == -1:
            QMessageBox.warning(self, "索引失败", str(outcome["error"]))
            return
        if seq != self._seq:
            return
        err = outcome["error"]
        if err is not None:
            self.statusBar().showMessage(f"搜索失败：{err}")
            return
        qr = outcome["result"]
        self._total = qr.total_results
        if self._pending_append:
            self.model.append_results(qr.results)
        else:
            self.model.set_results(qr.results)
        self._pending_append = False
        self._update_stats(qr.elapsed_ms)
        if self.tray is not None:
            self._refresh_tray()
        self.statusBar().showMessage("搜索完成" if qr.results else "无结果")

    def _update_stats(self, ms=None):
        loaded = self.model.rowCount()
        text = f"命中 {self._total:,} 条 · 已加载 {loaded:,} 条"
        if ms is not None:
            text += f" · 耗时 {ms:.0f} ms"
        self.stats_label.setText(text)
        self.btn_more.setEnabled(loaded < self._total)
        self.btn_export.setEnabled(loaded > 0)
        self.hint_label.setText(f"还有 {self._total - loaded:,} 条未加载" if loaded < self._total else "")

    def _header_clicked(self, col):
        if col == self._sort_col:
            self._sort_desc = not self._sort_desc
        else:
            self._sort_col, self._sort_desc = col, False
        self.model.set_sort(col, self._sort_desc)
        self.do_search()

    # -- 文件操作 ----------------------------------------------------------

    def _open_index(self, index):
        r = self.model.result_at(index.row())
        if r:
            self._open(r)

    def _open(self, r):
        try:
            os.startfile(r.full_path)
        except OSError as e:
            self.statusBar().showMessage(f"打开失败：{e}")

    def _selected(self):
        rows = sorted({i.row() for i in self.table.selectionModel().selectedRows()})
        return [r for row in rows if (r := self.model.result_at(row))]

    def _context_menu(self, pos):
        index = self.table.indexAt(pos)
        if not index.isValid():
            return
        r = self.model.result_at(index.row())
        selected = self._selected() or [r]
        menu = QMenu(self)
        a = QAction("打开", self); a.triggered.connect(lambda: [self._open(x) for x in selected[:10]])
        menu.addAction(a)
        a = QAction("打开所在文件夹并选中", self)
        a.triggered.connect(lambda: subprocess.Popen(["explorer.exe", "/select,", r.full_path]))
        menu.addAction(a)
        menu.addSeparator()
        a = QAction("复制完整路径", self)
        a.triggered.connect(lambda: QApplication.clipboard().setText("\n".join(x.full_path for x in selected)))
        menu.addAction(a)
        a = QAction("复制文件名", self)
        a.triggered.connect(lambda: QApplication.clipboard().setText("\n".join(x.name for x in selected)))
        menu.addAction(a)
        menu.addSeparator()
        a = QAction("导出已加载结果为 CSV", self); a.triggered.connect(self._export_csv)
        menu.addAction(a)
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _export_csv(self):
        rows = self.model._rows
        if not rows:
            return
        path, _ = QFileDialog.getSaveFileName(self, "导出 CSV", "hairline_results.csv", "CSV 文件 (*.csv)")
        if not path:
            return
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f)
                w.writerow(["名称", "完整路径", "所在路径", "类型", "大小(字节)", "修改时间"])
                for r in rows:
                    w.writerow([r.name, r.full_path, r.path, "文件夹" if r.is_folder else "文件",
                                r.size if r.size is not None else "",
                                r.date_modified.strftime("%Y-%m-%d %H:%M:%S") if r.date_modified else ""])
            self.statusBar().showMessage(f"已导出 {len(rows):,} 条 → {path}", 5000)
        except OSError as e:
            QMessageBox.warning(self, "导出失败", str(e))

    # -- 托盘 ---------------------------------------------------------------

    def _init_tray(self) -> None:
        """系统托盘：显示内核/索引状态，并提供常驻服务的控制入口。"""
        if os.environ.get("SIFT_NO_TRAY") or not QSystemTrayIcon.isSystemTrayAvailable():
            return
        icon_path = Path(__file__).resolve().parent / "design" / "hairline_icon.png"
        icon = QIcon(str(icon_path)) if icon_path.is_file() else self.style().standardIcon(
            QStyle.SP_FileDialogContentsView)
        tray = QSystemTrayIcon(icon, self)
        tray.setToolTip("Hairline")

        menu = QMenu(self)
        self.tray_show = QAction("显示窗口", self)
        self.tray_show.triggered.connect(self._show_from_tray)
        menu.addAction(self.tray_show)

        self.tray_status = QAction("正在准备索引…", self)
        self.tray_status.setEnabled(False)
        menu.addAction(self.tray_status)
        menu.addSeparator()

        self.tray_restart = QAction("重启常驻服务", self)
        self.tray_restart.triggered.connect(lambda: self._service_action("restart"))
        menu.addAction(self.tray_restart)

        self.tray_shutdown = QAction("退出常驻服务（释放内存）", self)
        self.tray_shutdown.triggered.connect(lambda: self._service_action("shutdown"))
        menu.addAction(self.tray_shutdown)
        menu.addSeparator()

        act_quit = QAction("退出程序", self)
        act_quit.triggered.connect(self._quit_app)
        menu.addAction(act_quit)

        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        self.tray = tray

        self._tray_timer = QTimer(self)
        self._tray_timer.setInterval(2000)
        self._tray_timer.timeout.connect(self._refresh_tray)
        self._tray_timer.start()
        self._refresh_tray()

    def _tray_text(self) -> str:
        be = getattr(self.worker, "index", None)
        if be is None:
            return "正在准备索引…"
        kind = getattr(be, "name", "python")
        n = getattr(be, "entry_count", 0)
        mode = "MFT" if getattr(be, "mode", "traversal") == "mft" else "遍历"
        if kind == "daemon":
            try:
                st = be.status()
                active = st.get("active", "?")
                idle = st.get("idle_secs", "?")
                return f"常驻服务（{mode}）· {n:,} 条 · 连接 {active} · 空闲 {idle}s"
            except Exception:
                return f"常驻服务（{mode}）· {n:,} 条 · 连接异常"
        label = "Rust 内核" if kind == "rust" else "Python 内核"
        return f"{label}（{mode}）· {n:,} 条"

    def _refresh_tray(self) -> None:
        if self.tray is None:
            return
        text = self._tray_text()
        self.tray.setToolTip(f"Hairline · {text}")
        self.tray_status.setText(text)
        be = getattr(self.worker, "index", None)
        is_daemon = getattr(be, "name", "") == "daemon"
        self.tray_restart.setVisible(is_daemon)
        self.tray_shutdown.setVisible(is_daemon)

    def _on_tray_activated(self, reason) -> None:
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self._show_from_tray()

    def _show_from_tray(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self.search_edit.setFocus()

    def _quit_app(self) -> None:
        self._really_quit = True
        self.close()

    def _service_action(self, kind: str) -> None:
        """在后台线程操作常驻服务，避免卡住界面。"""
        be = getattr(self.worker, "index", None)
        if getattr(be, "name", "") != "daemon":
            return

        def work() -> None:
            try:
                if kind == "restart":
                    ok = be.restart()
                    msg = "常驻服务已重启" if ok else "重启失败（下次搜索会自动再拉起）"
                else:
                    be.shutdown()
                    msg = "常驻服务已退出（下次搜索会自动拉起）"
            except Exception as e:
                msg = f"操作失败：{e}"
            QTimer.singleShot(0, lambda: self.statusBar().showMessage(msg, 6000))

        threading.Thread(target=work, daemon=True, name="hairline-tray-action").start()

    def closeEvent(self, event):
        if (not self._really_quit
                and self.tray is not None
                and os.environ.get("SIFT_TRAY_ON_CLOSE")):
            event.ignore()
            self.hide()
            self.tray.showMessage("Hairline", "已最小化到托盘，双击图标可恢复",
                                  QSystemTrayIcon.Information, 3000)
            return
        if self.tray is not None:
            self.tray.hide()
        scan_t = getattr(self.worker, "_scan_thread", None)
        if not os.environ.get("SIFT_NO_PERSIST") and not (scan_t and scan_t.is_alive()):
            idx = getattr(self.worker, "index", None)
            kind = getattr(idx, "name", "")
            try:
                if kind == "daemon":
                    idx.close()          # 索引在服务端，客户端只断开连接
                elif kind == "rust":
                    idx.stop_watch()
                    idx.save()
                elif idx is not None:
                    persist.save(idx)
            except OSError:
                pass
        self.worker.stop()
        super().closeEvent(event)


def _selftest() -> int:
    import shutil
    import tempfile
    from PySide6.QtCore import QEventLoop

    root = tempfile.mkdtemp(prefix="sift_selftest_")
    try:
        with open(os.path.join(root, "sift_alpha.txt"), "w") as f:
            f.write("x")
        os.environ["SIFT_SCAN_ROOTS"] = root
        os.environ["SIFT_NO_PERSIST"] = "1"
        os.environ["SIFT_NO_WATCH"] = "1"
        app = QApplication([])
        app.setStyleSheet(QSS)
        win = MainWindow()
        win.show()
        win.search_edit.setText("sift_alpha")
        loop = QEventLoop()
        timer = QTimer(); timer.setInterval(50)
        timer.timeout.connect(lambda: loop.quit() if win.model.rowCount() > 0 else None)
        timer.start(); QTimer.singleShot(30000, loop.quit); loop.exec(); timer.stop()
        be = getattr(win.worker, "index", None)
        engine_name = getattr(be, "name", type(be).__name__ if be else "none")
        print(f"selftest: engine={engine_name} rows={win.model.rowCount()}", flush=True)
        if os.environ.get("SIFT_REQUIRE_RUST") and engine_name != "rust":
            win.worker.stop()
            return 2
        ok = win.model.rowCount() == 1
        win.worker.stop()
        return 0 if ok else 1
    finally:
        shutil.rmtree(root, ignore_errors=True)


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("Hairline")
    app.setStyleSheet(QSS)
    icon_path = Path(__file__).resolve().parent / "design" / "hairline_icon.png"
    if icon_path.is_file():
        app.setWindowIcon(QIcon(str(icon_path)))
    win = MainWindow()
    win.show()
    return app.exec()


if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()  # frozen exe 的多进程子进程入口（否则子进程会重跑 GUI）
    if os.environ.get("SIFT_SELFTEST"):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        raise SystemExit(_selftest())
    raise SystemExit(main())
