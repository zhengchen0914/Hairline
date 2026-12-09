"""watcher.py — ReadDirectoryChangesW 变更监控（无需管理员，遍历/MFT 模式通用）。

USN 在本机环境受阻（见 README），增量更新由本模块承担：
每个索引根一个 overlapped 目录句柄，单线程 WaitForMultipleObjects 收事件，
解析 FILE_NOTIFY_INFORMATION 后应用到索引（增/删/改/改名）。
"""
from __future__ import annotations

import ctypes as C
import os
import struct
import threading
import time
from ctypes import wintypes

K = C.WinDLL("kernel32", use_last_error=True)
K.CreateFileW.restype = wintypes.HANDLE
K.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                          C.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]

FILE_LIST_DIRECTORY = 0x0001
FILE_SHARE_ALL = 0x7
OPEN_EXISTING = 0x3
FLAG_BACKUP_SEMANTICS = 0x02000000
FLAG_OVERLAPPED = 0x40000000
NOTIFY_FILTER = 0x1 | 0x2 | 0x8 | 0x10 | 0x40   # 名/目录名/大小/写入/创建

ACTION_ADDED = 1
ACTION_REMOVED = 2
ACTION_MODIFIED = 3
ACTION_RENAME_OLD = 4
ACTION_RENAME_NEW = 5

BUF_SIZE = 65536


class OVERLAPPED(C.Structure):
    _fields_ = [("Internal", C.c_void_p), ("InternalHigh", C.c_void_p),
                ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD),
                ("hEvent", wintypes.HANDLE)]


class DirectoryWatcher(threading.Thread):
    def __init__(self, index):
        super().__init__(daemon=True, name="hairline-watch")
        self.index = index
        self._stop = threading.Event()
        self.applied = 0
        self.errors = 0

    def stop(self):
        self._stop.set()

    def run(self):
        self.index.build_path_map()
        handles, events, ovs, bufs = [], [], [], []
        for root in self.index.roots:
            h = K.CreateFileW(root, FILE_LIST_DIRECTORY, FILE_SHARE_ALL, None,
                              OPEN_EXISTING, FLAG_BACKUP_SEMANTICS | FLAG_OVERLAPPED, None)
            if not h:
                self.errors += 1
                continue
            ev = K.CreateEventW(None, True, False, None)
            ov = OVERLAPPED()
            ov.hEvent = ev
            buf = C.create_string_buffer(BUF_SIZE)
            if not K.ReadDirectoryChangesW(h, buf, BUF_SIZE, True, NOTIFY_FILTER,
                                           None, C.byref(ov), None):
                self.errors += 1
                K.CloseHandle(h)
                K.CloseHandle(ev)
                continue
            handles.append(h)
            events.append(ev)
            ovs.append(ov)
            bufs.append(buf)
        if not handles:
            return
        arr = (wintypes.HANDLE * len(events))(*events)
        while not self._stop.is_set():
            wait = K.WaitForMultipleObjects(len(events), arr, False, 500)
            if wait == 0xFFFFFFFF:  # WAIT_FAILED
                break
            if wait == 0x00000102:  # WAIT_TIMEOUT
                continue
            i = wait
            got = wintypes.DWORD()
            if not K.GetOverlappedResult(handles[i], C.byref(ovs[i]), C.byref(got), False):
                self.errors += 1
                break
            self._consume(bufs[i].raw[:got.value], self.index.roots[i])
            K.ResetEvent(events[i])
            ovs[i] = OVERLAPPED()
            ovs[i].hEvent = events[i]
            if not K.ReadDirectoryChangesW(handles[i], bufs[i], BUF_SIZE, True,
                                           NOTIFY_FILTER, None, C.byref(ovs[i]), None):
                self.errors += 1
                break
        for h in handles:
            K.CancelIoEx(h, None)
            K.CloseHandle(h)
        for ev in events:
            K.CloseHandle(ev)

    def _consume(self, data: bytes, root: str):
        pos = 0
        while pos + 12 <= len(data):
            next_off, action, name_len = struct.unpack_from("<III", data, pos)
            if name_len == 0 or pos + 12 + name_len > len(data):
                break
            name = data[pos + 12:pos + 12 + name_len].decode("utf-16-le", "replace")
            full = os.path.join(root, name)
            try:
                self.index.apply_change(action, full)
                self.applied += 1
            except Exception:
                self.errors += 1
            if next_off == 0:
                break
            pos += next_off
