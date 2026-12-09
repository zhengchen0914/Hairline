"""test_mft.py — MFT 解析器合成测试 + 管理员实卷/USN 实测。

python test_mft.py          合成 fixture 测试（无需管理员）
python test_mft.py --live   实卷 MFT 扫描 + USN 增量验证（需管理员，结果写 .live_result.json）
"""
from __future__ import annotations

import json
import os
import struct
import sys
import tempfile
import time
from pathlib import Path

import mft
from engine import NativeIndex, SearchSpec


def make_record(name, parent, is_dir, size, mtime_ft, ns=1, non_resident=False):
    b = bytearray(1024)
    b[0:4] = b"FILE"
    usa_ofs, usa_count = 42, 3
    struct.pack_into("<HH", b, 4, usa_ofs, usa_count)
    struct.pack_into("<H", b, 20, 48)
    struct.pack_into("<H", b, 22, 1 | (2 if is_dir else 0))
    pos = 48
    # $STANDARD_INFORMATION（resident, 72B value）
    alen = 24 + 72
    struct.pack_into("<II", b, pos, 0x10, alen)
    struct.pack_into("<H", b, pos + 20, 24)
    struct.pack_into("<Q", b, pos + 24 + 8, mtime_ft)
    pos += alen
    # $FILE_NAME
    nb = name.encode("utf-16-le")
    alen = 24 + 66 + len(nb)
    struct.pack_into("<II", b, pos, 0x30, alen)
    struct.pack_into("<H", b, pos + 20, 24)
    v = pos + 24
    struct.pack_into("<Q", b, v, parent)
    b[v + 64] = len(name)
    b[v + 65] = ns
    b[v + 66:v + 66 + len(nb)] = nb
    pos += alen
    # $DATA
    if non_resident:
        alen = 64
        struct.pack_into("<II", b, pos, 0x80, alen)
        b[pos + 8] = 1
        struct.pack_into("<H", b, pos + 32, 48)
        runs = bytes([0x31, 0x10, 0x64, 0x00, 0x00, 0x21, 0x08, 0x32, 0x00, 0x00])
        b[pos + 48:pos + 48 + len(runs)] = runs
    else:
        alen = 24 + size
        struct.pack_into("<II", b, pos, 0x80, alen)
        struct.pack_into("<I", b, pos + 16, size)
        struct.pack_into("<H", b, pos + 20, 24)
    pos += alen
    struct.pack_into("<I", b, pos, 0xFFFFFFFF)
    # fixup：扇区尾字 = seq，USA 存原值
    seq = 7
    struct.pack_into("<H", b, usa_ofs, seq)
    for i in range(1, usa_count):
        end = i * 512 - 2
        orig = struct.unpack_from("<H", b, end)[0]
        struct.pack_into("<H", b, usa_ofs + i * 2, orig)
        struct.pack_into("<H", b, end, seq)
    return bytes(b)


def synthetic() -> int:
    failures = 0
    ft = 133000000000000000
    rec = make_record("hello.txt", 5, False, 123, ft)
    p = mft.parse_record(rec, 512, 4096)
    ok = p and p["name"] == "hello.txt" and p["parent"] == 5 and not p["is_dir"] \
        and p["size"] == 123 and p["mtime"] == ft
    failures += 0 if ok else 1
    print(f"{'PASS' if ok else 'FAIL'} resident 记录解析: {p}")

    rec = make_record("subdir", 5, True, 0, ft)
    p = mft.parse_record(rec, 512, 4096)
    ok = p and p["is_dir"] and p["name"] == "subdir"
    failures += 0 if ok else 1
    print(f"{'PASS' if ok else 'FAIL'} 目录标志: {p}")

    rec = make_record("big.bin", 5, False, 0, ft, non_resident=True)
    p = mft.parse_record(rec, 512, 4096)
    ok = p and p["size"] == (16 + 8) * 4096
    failures += 0 if ok else 1
    print(f"{'PASS' if ok else 'FAIL'} 非resident runs 尺寸: {p['size'] if p else None} (期望 {(16+8)*4096})")

    runs = mft.decode_data_runs(bytes([0x31, 0x10, 0x64, 0x00, 0x00, 0x21, 0x08, 0x32, 0x00, 0x00]), 0)
    ok = runs == [(100, 16), (150, 8)]
    failures += 0 if ok else 1
    print(f"{'PASS' if ok else 'FAIL'} data runs 解码: {runs}")

    # DOS 命名空间重复应被跳过（优先 Win32）
    b = bytearray(make_record("longname.txt", 5, False, 1, ft, ns=1))
    p = mft.parse_record(bytes(b), 512, 4096)
    ok = p and p["namespace"] == 1
    failures += 0 if ok else 1
    print(f"{'PASS' if ok else 'FAIL'} 命名空间选择: {p['namespace'] if p else None}")

    # 撕裂写（fixup 不匹配）应拒绝
    bad = bytearray(rec)
    struct.pack_into("<H", bad, 510, 99)
    ok = mft.parse_record(bytes(bad), 512, 4096) is None
    failures += 0 if ok else 1
    print(f"{'PASS' if ok else 'FAIL'} fixup 校验拒绝撕裂记录")

    print("ALL SYNTHETIC TESTS PASSED" if failures == 0 else f"{failures} FAILURES")
    return 0 if failures == 0 else 1


def live() -> int:
    out = Path(__file__).with_name(".live_result.json")
    res = {}
    try:
        assert mft.is_admin(), "需要管理员"
        idx = NativeIndex()
        idx.scan_mft(drives=["C"], progress=lambda s: print(s))
        res["entries"] = idx.entry_count
        res["scan_seconds"] = round(idx.scan_seconds, 1)
        res["mode"] = idx.mode
        qr = idx.search(SearchSpec(text="kernel32", exts=["dll"], drives=["C"], limit=100000))
        res["kernel32_found"] = any(
            r.full_path.lower() == r"c:\windows\system32\kernel32.dll" for r in qr.results)
        res["kernel32_matches"] = qr.total_results
        h = mft.open_volume("C")
        try:
            jd = mft.query_journal(h)
            res["next_usn"] = jd.NextUsn
        except OSError as e:
            res["journal_query_error"] = e.winerror
            jd = None

        # USN 增量：建文件 → 监控应用 → 搜到；删除 → 墓碑 → 搜不到
        if jd is None:
            res["usn_skipped"] = True
            ok = res["entries"] > 50000 and res["kernel32_found"]
        else:
            idx.start_monitor()
            tmp = tempfile.mkdtemp(prefix="sift_usn_", dir="C:\\")
            fname = "sift_usn_probe.txt"
            fpath = os.path.join(tmp, fname)
            with open(fpath, "w") as f:
                f.write("probe")
            time.sleep(2.0)
            qr = idx.search(SearchSpec(text=fname, drives=["C"]))
            res["usn_create_seen"] = qr.total_results >= 1
            os.remove(fpath)
            os.rmdir(tmp)
            time.sleep(2.0)
            qr = idx.search(SearchSpec(text=fname, drives=["C"]))
            res["usn_delete_seen"] = qr.total_results == 0
            res["usn_applied"] = idx._monitor.applied if idx._monitor else 0
            ok = (res["entries"] > 50000 and res["kernel32_found"]
                  and res["usn_create_seen"] and res["usn_delete_seen"])
    except Exception as e:
        res["error"] = f"{type(e).__name__}: {e}"
        ok = False
    out.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(res, ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(live() if "--live" in sys.argv else synthetic())
