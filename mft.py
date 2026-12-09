"""mft.py — NTFS MFT 直读 + USN 日志增量（Hairline 阶段 2，需管理员）。

原理（Everything 的核心思想，自主实现）：
- FSCTL_GET_NTFS_VOLUME_DATA 取 MftStartLcn / BytesPerFileRecordSegment 等；
- 读 MFT 第 0 条记录（$MFT 自身），解析其 $DATA 数据 runs 得到 MFT 全部 extents；
- 顺序读 extents，逐条解析 FILE 记录（fixup 校验、$FILE_NAME / $STANDARD_INFORMATION /
  $DATA），得到 名字/父引用/目录标志/大小/修改时间 —— 无需遍历目录、不受 ACL 限制；
- FSCTL_READ_USN_JOURNAL 阻塞读变更日志，增量应用 创建/删除/改名/写入关闭。

参考：
- https://learn.microsoft.com/en-us/windows/win32/api/winioctl/ni-winioctl-fsctl_get_ntfs_volume_data
- https://learn.microsoft.com/en-us/windows/win32/api/winioctl/ni-winioctl-fsctl_read_usn_journal
- https://gist.github.com/UserUnknownFactor/465182a34594090246bda1f2e4a4724f
"""
from __future__ import annotations

import ctypes as C
import struct
import threading
import time
from ctypes import wintypes

KERNEL32 = C.WinDLL("kernel32", use_last_error=True)
KERNEL32.CreateFileW.restype = wintypes.HANDLE
KERNEL32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                 C.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]

FSCTL_GET_NTFS_VOLUME_DATA = 0x00090064
FSCTL_QUERY_USN_JOURNAL = 0x000900B4
FSCTL_READ_USN_JOURNAL = 0x000900B0

GENERIC_READ = 0x80000000
FILE_SHARE_READ_WRITE = 0x3
OPEN_EXISTING = 0x3

USN_REASON_DATA_OVERWRITE = 0x00000001
USN_REASON_DATA_EXTEND = 0x00000002
USN_REASON_DATA_TRUNCATION = 0x00000004
USN_REASON_FILE_CREATE = 0x00000100
USN_REASON_FILE_DELETE = 0x00000200
USN_REASON_RENAME_OLD_NAME = 0x00001000
USN_REASON_RENAME_NEW_NAME = 0x00002000
USN_REASON_CLOSE = 0x80000000

EPOCH_DIFF_100NS = 116444736000000000


class _LUID(C.Structure):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]


class _LUID_AND_ATTRIBUTES(C.Structure):
    _fields_ = [("Luid", _LUID), ("Attributes", wintypes.DWORD)]


class _TOKEN_PRIVILEGES(C.Structure):
    _fields_ = [("PrivilegeCount", wintypes.DWORD), ("Privileges", _LUID_AND_ATTRIBUTES * 2)]


def enable_volume_privileges() -> bool:
    """启用 SeManageVolumePrivilege / SeBackupPrivilege（USN 与卷操作需要）。

    注意 ctypes marshalling：GetCurrentProcess 伪句柄必须声明 restype=HANDLE，
    否则默认 c_int 截断导致 OpenProcessToken 失败。
    """
    adv = C.WinDLL("advapi32", use_last_error=True)
    k = C.WinDLL("kernel32", use_last_error=True)
    k.GetCurrentProcess.restype = wintypes.HANDLE
    adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                     C.POINTER(wintypes.HANDLE)]
    adv.OpenProcessToken.restype = wintypes.BOOL
    adv.LookupPrivilegeValueW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR,
                                          C.POINTER(_LUID)]
    adv.LookupPrivilegeValueW.restype = wintypes.BOOL
    adv.AdjustTokenPrivileges.argtypes = [wintypes.HANDLE, wintypes.BOOL,
                                          C.POINTER(_TOKEN_PRIVILEGES), wintypes.DWORD,
                                          C.c_void_p, C.c_void_p]
    adv.AdjustTokenPrivileges.restype = wintypes.BOOL
    tok = wintypes.HANDLE()
    if not adv.OpenProcessToken(k.GetCurrentProcess(), 0x0020 | 0x0008, C.byref(tok)):
        return False
    tp = _TOKEN_PRIVILEGES()
    tp.PrivilegeCount = 2
    for i, name in enumerate(("SeManageVolumePrivilege", "SeBackupPrivilege")):
        if not adv.LookupPrivilegeValueW(None, name, C.byref(tp.Privileges[i].Luid)):
            return False
        tp.Privileges[i].Attributes = 0x00000002  # SE_PRIVILEGE_ENABLED
    ok = adv.AdjustTokenPrivileges(tok, False, C.byref(tp), 0, None, None)
    k.CloseHandle(tok)
    return bool(ok) and C.get_last_error() == 0


def is_admin() -> bool:
    try:
        return bool(C.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


class NTFS_VOLUME_DATA_BUFFER(C.Structure):
    _fields_ = [
        ("VolumeSerialNumber", C.c_int64),
        ("NumberSectors", C.c_int64),
        ("TotalClusters", C.c_int64),
        ("FreeClusters", C.c_int64),
        ("TotalReserved", C.c_int64),
        ("BytesPerSector", C.c_uint32),
        ("BytesPerCluster", C.c_uint32),
        ("BytesPerFileRecordSegment", C.c_uint32),
        ("ClustersPerFileRecordSegment", C.c_uint32),
        ("MftValidDataLength", C.c_int64),
        ("MftStartLcn", C.c_int64),
        ("Mft2StartLcn", C.c_int64),
        ("MftZoneStart", C.c_int64),
        ("MftZoneEnd", C.c_int64),
    ]


class USN_JOURNAL_DATA_V0(C.Structure):
    _fields_ = [
        ("UsnJournalID", C.c_uint64),
        ("FirstUsn", C.c_int64),
        ("NextUsn", C.c_int64),
        ("LowestValidUsn", C.c_int64),
        ("MaxUsn", C.c_int64),
        ("MaximumSize", C.c_uint64),
        ("AllocationDelta", C.c_uint64),
    ]


class USN_JOURNAL_DATA_V2(C.Structure):
    """新版 Windows 的 QUERY_USN_JOURNAL 需要 V2 输出（含版本字段）。"""
    _fields_ = USN_JOURNAL_DATA_V0._fields_ + [
        ("MinSupportedMajorVersion", C.c_uint16),
        ("MaxSupportedMajorVersion", C.c_uint16),
    ]


class READ_USN_JOURNAL_DATA_V0(C.Structure):
    _fields_ = [
        ("StartUsn", C.c_int64),
        ("ReasonMask", C.c_uint32),
        ("ReturnOnlyOnClose", C.c_uint32),
        ("Timeout", C.c_uint64),
        ("BytesToWaitFor", C.c_uint64),
        ("UsnJournalID", C.c_uint64),
    ]


def open_volume(letter: str):
    h = KERNEL32.CreateFileW(f"\\\\.\\{letter}:", GENERIC_READ,
                             FILE_SHARE_READ_WRITE, None, OPEN_EXISTING, 0, None)
    if not h or h == C.c_void_p(-1).value:
        raise C.WinError(C.get_last_error(), f"无法打开卷 {letter}:（需要管理员）")
    return h


def _ioctl(h, code, in_buf, out_buf):
    returned = wintypes.DWORD()
    in_ptr = C.byref(in_buf) if in_buf is not None else None
    in_size = C.sizeof(in_buf) if in_buf is not None else 0
    ok = KERNEL32.DeviceIoControl(h, code, in_ptr, in_size,
                                  C.byref(out_buf), C.sizeof(out_buf),
                                  C.byref(returned), None)
    if not ok:
        raise C.WinError(C.get_last_error(), f"DeviceIoControl 0x{code:X} 失败")
    return out_buf


def volume_data(h) -> NTFS_VOLUME_DATA_BUFFER:
    return _ioctl(h, FSCTL_GET_NTFS_VOLUME_DATA, None, NTFS_VOLUME_DATA_BUFFER())


def _read_at(h, offset: int, size: int) -> bytes:
    li = C.c_int64(offset)
    if not KERNEL32.SetFilePointerEx(h, li, None, 0):
        raise C.WinError(C.get_last_error(), "SetFilePointerEx 失败")
    buf = C.create_string_buffer(size)
    got = wintypes.DWORD()
    if not KERNEL32.ReadFile(h, buf, size, C.byref(got), None):
        raise C.WinError(C.get_last_error(), "ReadFile 失败")
    return buf.raw[:got.value]


def decode_data_runs(buf: bytes, off: int) -> list[tuple[int, int]]:
    """解析非resident $DATA 的 data runs → [(lcn, cluster_count)]。"""
    runs = []
    lcn = 0
    pos = off
    while pos < len(buf):
        header = buf[pos]
        pos += 1
        if header == 0:
            break
        len_bytes = header & 0x0F
        off_bytes = header >> 4
        if len_bytes == 0:
            break
        length = int.from_bytes(buf[pos:pos + len_bytes], "little")
        pos += len_bytes
        if off_bytes:
            delta = int.from_bytes(buf[pos:pos + off_bytes], "little", signed=True)
            pos += off_bytes
            lcn += delta
        runs.append((lcn, length))
    return runs


_U16 = struct.Struct("<H")
_U32 = struct.Struct("<I")
_U64 = struct.Struct("<Q")
_ATTR_HDR = struct.Struct("<II")
_MASK48 = 0xFFFFFFFFFFFF


def parse_record(buf: bytes, sector_size: int = 512, bytes_per_cluster: int = 4096) -> dict | None:
    """解析单条 FILE 记录；返回 {name, parent, is_dir, size, mtime, namespace, names}。"""
    if len(buf) < 48 or buf[0:4] != b"FILE":
        return None
    b = bytearray(buf)
    usa_ofs = _U16.unpack_from(b, 4)[0]
    usa_count = _U16.unpack_from(b, 6)[0]
    if usa_ofs == 0 or usa_count == 0 or usa_ofs + usa_count * 2 > len(b):
        return None
    seq = _U16.unpack_from(b, usa_ofs)[0]
    for i in range(1, usa_count):
        end = i * sector_size - 2
        if end + 2 > len(b):
            return None
        if _U16.unpack_from(b, end)[0] != seq:
            return None  # fixup 校验失败（撕裂写）
        _U16.pack_into(b, end, _U16.unpack_from(b, usa_ofs + i * 2)[0])
    flags = _U16.unpack_from(b, 22)[0]
    if not flags & 0x01:
        return None  # 未使用
    is_dir = bool(flags & 0x02)
    pos = _U16.unpack_from(b, 20)[0]
    names = []
    mtime = 0
    size = 0
    have_name = have_size = have_time = False
    while pos + 8 <= len(b):
        a_type, a_len = _ATTR_HDR.unpack_from(b, pos)
        if a_type == 0xFFFFFFFF or a_len == 0 or pos + a_len > len(b):
            break
        non_res = b[pos + 8]
        if a_type == 0x30 and not non_res:  # $FILE_NAME
            v = pos + _U16.unpack_from(b, pos + 20)[0]
            parent = _U64.unpack_from(b, v)[0] & _MASK48
            name_len = b[v + 64]
            ns = b[v + 65]
            name = b[v + 66:v + 66 + name_len * 2].decode("utf-16-le", "replace")
            names.append((ns, parent, name))
            have_name = True
        elif a_type == 0x10 and not non_res:  # $STANDARD_INFORMATION
            v = pos + _U16.unpack_from(b, pos + 20)[0]
            mtime = _U64.unpack_from(b, v + 8)[0]
            have_time = True
        elif a_type == 0x80:  # $DATA
            if non_res:
                run_off = _U16.unpack_from(b, pos + 32)[0]
                size = sum(n for _, n in decode_data_runs(b, pos + run_off)) * bytes_per_cluster
            else:
                size = _U32.unpack_from(b, pos + 16)[0]
            have_size = True
        pos += a_len
        if have_name and have_size and have_time:
            break  # 早退：所需字段齐备即停，跳过其余属性
    if not names:
        return None
    chosen = None
    for ns in (1, 3, 0):
        for item in names:
            if item[0] == ns:
                chosen = item
                break
        if chosen:
            break
    if chosen is None:
        return None
    ns, parent, name = chosen
    # 硬链接展开：Win32(1)/Win32+DOS(3)/POSIX(0) 名字都算独立链接路径
    # （实测 Win11 24H2 的 System32 硬链接名存放在 POSIX 命名空间）；仅排除 DOS 8.3 重复名
    link_names = [it for it in names if it[0] in (0, 1, 3)]
    if not link_names:
        link_names = names
    dedup = {}
    for it in link_names:
        dedup.setdefault((it[1], it[2]), it)   # 按 (父, 名) 去重
    link_names = list(dedup.values())
    return {
        "name": name, "parent": parent, "is_dir": is_dir,
        "size": size, "mtime": mtime, "namespace": ns,
        "names": link_names,
    }


def mft_runs(h, vd: NTFS_VOLUME_DATA_BUFFER) -> list[tuple[int, int]]:
    """$MFT 首记录 → MFT 全部 extents [(lcn, clusters)]。"""
    frs = vd.BytesPerFileRecordSegment
    first = _read_at(h, vd.MftStartLcn * vd.BytesPerCluster, frs)
    b = bytearray(first)
    usa_ofs, usa_count = struct.unpack_from("<HH", b, 4)
    seq = struct.unpack_from("<H", b, usa_ofs)[0]
    for i in range(1, usa_count):
        end = i * vd.BytesPerSector - 2
        struct.pack_into("<H", b, end, struct.unpack_from("<H", b, usa_ofs + i * 2)[0])
    pos = struct.unpack_from("<H", b, 20)[0]
    while pos + 8 <= len(b):
        a_type, a_len = struct.unpack_from("<II", b, pos)
        if a_type == 0xFFFFFFFF or a_len == 0:
            break
        if a_type == 0x80 and b[pos + 8]:
            run_off = struct.unpack_from("<H", b, pos + 32)[0]
            return decode_data_runs(bytes(b), pos + run_off)
        pos += a_len
    raise OSError(0, "$MFT 数据 runs 解析失败")


def read_record(h, vd: NTFS_VOLUME_DATA_BUFFER, runs, ri: int) -> bytes:
    frs = vd.BytesPerFileRecordSegment
    bpc = vd.BytesPerCluster
    done = 0
    for lcn, clusters in runs:
        n = clusters * bpc // frs
        if done <= ri < done + n:
            return _read_at(h, lcn * bpc + (ri - done) * frs, frs)
        done += n
    raise OSError(0, f"记录 {ri} 超出 MFT extents")


def iter_mft(h, vd: NTFS_VOLUME_DATA_BUFFER, progress=None):
    """顺序产出 (record_index, parsed_record)。"""
    frs = vd.BytesPerFileRecordSegment
    bpc = vd.BytesPerCluster
    runs = mft_runs(h, vd)
    max_rec = vd.MftValidDataLength // frs
    rec_index = 0
    chunk_records = max(1, (16 * 1024 * 1024) // frs)
    for lcn, clusters in runs:
        extent_records = clusters * bpc // frs
        base = lcn * bpc
        done = 0
        while done < extent_records:
            take = min(chunk_records, extent_records - done)
            data = _read_at(h, base + done * frs, take * frs)
            for k in range(take):
                ri = rec_index + k
                if ri >= max_rec:
                    return
                parsed = parse_record(data[k * frs:(k + 1) * frs],
                                      vd.BytesPerSector, bpc)
                if parsed is not None:
                    yield ri, parsed
            done += take
            rec_index += take
            if progress and rec_index % 100000 < take:
                progress(f"MFT 读取… {rec_index:,} / {max_rec:,} 记录")


def query_journal(h) -> USN_JOURNAL_DATA_V2:
    return _ioctl(h, FSCTL_QUERY_USN_JOURNAL, None, USN_JOURNAL_DATA_V2())


def read_journal(h, journal_id: int, start_usn: int, buf_size: int = 65536):
    req = READ_USN_JOURNAL_DATA_V0()
    req.StartUsn = start_usn
    req.ReasonMask = 0xFFFFFFFF
    req.ReturnOnlyOnClose = 0
    req.Timeout = 0
    req.BytesToWaitFor = 1
    req.UsnJournalID = journal_id
    out = C.create_string_buffer(buf_size)
    returned = wintypes.DWORD()
    ok = KERNEL32.DeviceIoControl(h, FSCTL_READ_USN_JOURNAL, C.byref(req), C.sizeof(req),
                                  out, buf_size, C.byref(returned), None)
    if not ok:
        raise C.WinError(C.get_last_error(), "READ_USN_JOURNAL 失败")
    data = out.raw[:returned.value]
    if len(data) < 8:
        return start_usn, []
    next_usn = struct.unpack_from("<q", data, 0)[0]
    records = []
    pos = 8
    while pos + 60 <= len(data):
        rec_len = struct.unpack_from("<I", data, pos)[0]
        if rec_len == 0 or pos + rec_len > len(data):
            break
        major = struct.unpack_from("<H", data, pos + 4)[0]
        if major == 2:
            ref = struct.unpack_from("<Q", data, pos + 8)[0] & 0xFFFFFFFFFFFF
            parent = struct.unpack_from("<Q", data, pos + 16)[0] & 0xFFFFFFFFFFFF
            reason = struct.unpack_from("<I", data, pos + 40)[0]
            attrs = struct.unpack_from("<I", data, pos + 52)[0]
            n_len = struct.unpack_from("<H", data, pos + 56)[0]
            n_off = struct.unpack_from("<H", data, pos + 58)[0]
        elif major in (3, 4):
            ref = struct.unpack_from("<Q", data, pos + 8)[0] & 0xFFFFFFFFFFFF
            parent = struct.unpack_from("<Q", data, pos + 24)[0] & 0xFFFFFFFFFFFF
            reason = struct.unpack_from("<I", data, pos + 56)[0]
            attrs = struct.unpack_from("<I", data, pos + 68)[0]
            n_len = struct.unpack_from("<H", data, pos + 72)[0]
            n_off = struct.unpack_from("<H", data, pos + 74)[0]
        else:
            pos += rec_len
            continue
        name = data[pos + n_off:pos + n_off + n_len].decode("utf-16-le", "replace")
        records.append({"ref": ref, "parent": parent, "reason": reason,
                        "attrs": attrs, "name": name})
        pos += rec_len
    return next_usn, records
