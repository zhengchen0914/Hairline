"""engine.py — Hairline 自主文件索引引擎（独立项目，不依赖任何外部搜索软件）。

原理路线（Everything 的核心思想，自主实现）：
- 阶段 1（本文件当前）：无管理员回退路径 —— os.scandir 遍历建内存索引，
  父引用存储省内存，路径按需重建；支持关键词/后缀/盘符/结果内/正则/全词/排序/分页。
- 阶段 2（路线）：NTFS MFT 直读（FSCTL_GET_NTFS_VOLUME_DATA + $MFT 数据 runs）
  秒级建索引；USN 日志（FSCTL_READ_USN_JOURNAL）增量更新；需管理员。
- 阶段 3（路线）：ReadDirectoryChangesW 变更监控（无管理员路径的实时性）、
  索引持久化（ warm start ）。

索引存储（父引用方案）：
  names / names_lower / parents / is_dir / sizes / mtimes / drive_of
  根条目 name 形如 "E:\\" 或 fixture 根路径，parent = -1。
"""
from __future__ import annotations

import ctypes
import os
import re
import string
import threading
import time
from array import array
from dataclasses import dataclass
from datetime import datetime

import mft

__all__ = ["SearchSpec", "Result", "QueryResult", "NativeIndex", "ready_drives"]


@dataclass
class SearchSpec:
    text: str = ""                    # 主关键词，空格分词 = AND
    refine: str = ""                  # 结果内二次关键词
    drives: list[str] | None = None   # None = 不限
    exts: list[str] | None = None     # 小写无点后缀集合
    files_only: bool = False
    match_case: bool = False
    match_path: bool = False
    whole_word: bool = False
    regex: bool = False
    sort: str = "name-asc"            # name|path|size|date-modified + -asc/-desc
    offset: int = 0
    limit: int = 1000


@dataclass
class Result:
    name: str
    path: str
    full_path: str
    is_folder: bool
    extension: str | None = None
    size: int | None = None
    date_modified: datetime | None = None


@dataclass
class QueryResult:
    total_results: int
    results: list[Result]
    elapsed_ms: float = 0.0


_KERNEL32 = ctypes.windll.kernel32


def ready_drives() -> list[str]:
    """固定盘 + 可移动盘（排除网络映射与光驱）。"""
    out = []
    for letter in string.ascii_uppercase:
        root = f"{letter}:\\"
        if _KERNEL32.GetDriveTypeW(root) in (2, 3) and os.path.exists(root):
            out.append(letter)
    return out


# ---------------------------------------------------------------------------
# 多进程 worker（模块级，Windows spawn 可 pickle）
# ---------------------------------------------------------------------------

def _scan_subtree(path: str):
    """子树遍历（不含子树根），父下标 -1 表示挂到调用方指定的父条目。"""
    names = []
    parents = array("i")
    is_dir = bytearray()
    sizes = array("q")
    mtimes = array("q")
    stack = [(path, -1)]
    while stack:
        dirpath, parent_idx = stack.pop()
        try:
            it = os.scandir(dirpath)
        except OSError:
            continue
        with it:
            for entry in it:
                try:
                    symlink = entry.is_symlink()
                    d = entry.is_dir(follow_symlinks=False)
                    if d and (symlink or entry.is_junction()):
                        continue
                    st = entry.stat(follow_symlinks=False)
                    size = 0 if d else st.st_size
                    mtime = int(st.st_mtime)
                except OSError:
                    continue
                idx = len(names)
                names.append(entry.name)
                parents.append(parent_idx)
                is_dir.append(1 if d else 0)
                sizes.append(size)
                mtimes.append(mtime)
                if d:
                    stack.append((entry.path, idx))
    return names, parents, is_dir, sizes, mtimes


def _mft_job(args):
    """解析指定 MFT extents 分块，返回已展开的局部数组块（父为记录号）。"""
    import mft
    letter, extents, max_rec, frs, bpc, sector = args
    mft.enable_volume_privileges()
    h = mft.open_volume(letter)
    names = []
    parents = array("i")
    is_dir = bytearray()
    sizes = array("q")
    mtimes = array("q")
    ris = array("i")
    try:
        chunk = max(1, (16 * 1024 * 1024) // frs)
        for start_rec, lcn, clusters in extents:
            n = clusters * bpc // frs
            done = 0
            while done < n:
                take = min(chunk, n - done)
                data = mft._read_at(h, lcn * bpc + done * frs, take * frs)
                for k in range(take):
                    ri = start_rec + done + k
                    if ri >= max_rec:
                        break
                    rec = mft.parse_record(data[k * frs:(k + 1) * frs], sector, bpc)
                    if rec is None or ri < 16 or ri == 5:
                        continue
                    mtime = (rec["mtime"] - mft.EPOCH_DIFF_100NS) // 10_000_000 if rec["mtime"] else 0
                    for _ns, parent_rec, name in rec["names"]:
                        if name.startswith("$"):
                            continue
                        names.append(name)
                        parents.append(parent_rec)
                        is_dir.append(1 if rec["is_dir"] else 0)
                        sizes.append(rec["size"])
                        mtimes.append(mtime)
                        ris.append(ri)
                done += take
    finally:
        mft.KERNEL32.CloseHandle(h)
    return names, parents, is_dir, sizes, mtimes, ris


class NativeIndex:
    def __init__(self):
        self.names: list[str] = []
        self.names_lower: list[str] = []
        self.parents = array("i")
        self.is_dir = bytearray()
        self.sizes = array("q")
        self.mtimes = array("q")
        self.drive_of: list[str] = []
        self._path_cache: dict[int, tuple[str, str]] = {}
        self.entry_count = 0
        self.scan_seconds = 0.0
        self.roots: list[str] = []
        self.tomb = bytearray()          # USN 删除墓碑（保持数组下标稳定）
        self.rec_map: dict[int, int] = {}   # MFT 记录号 → 条目下标
        self.mode = "traversal"
        self._monitor = None
        self.path_map: dict[str, int] = {}
        self._path_lock = threading.Lock()

    # -- 建索引 -----------------------------------------------------------

    def _reset(self):
        self.names.clear()
        self.names_lower.clear()
        self.parents = array("i")
        self.is_dir = bytearray()
        self.sizes = array("q")
        self.mtimes = array("q")
        self.drive_of = []
        self._path_cache.clear()
        self.tomb = bytearray()
        self.rec_map = {}
        self.path_map = {}
        self._name_low = None
        self._path_low = None
        self._ext_post = None

    def scan(self, roots: list[str] | None = None,
             drives: list[str] | None = None, progress=None) -> None:
        t0 = time.perf_counter()
        self._reset()
        self.mode = "traversal"
        if roots:
            self.roots = [os.path.abspath(r) for r in roots]
        else:
            self.roots = [f"{l}:\\" for l in (drives or ready_drives())]
        jobs = []
        for root in self.roots:
            letter = root[0].upper() if len(root) > 1 and root[1] == ":" else ""
            root_idx = self._add(root if root.endswith("\\") else root + "\\",
                                 -1, True, 0, 0, letter)
            try:
                it = os.scandir(root)
            except OSError:
                continue
            with it:
                for entry in it:
                    try:
                        symlink = entry.is_symlink()
                        d = entry.is_dir(follow_symlinks=False)
                        if d and (symlink or entry.is_junction()):
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if d:
                        g = self._add(entry.name, root_idx, True, 0, int(st.st_mtime), letter)
                        jobs.append((entry.path, g, letter))
                    else:
                        self._add(entry.name, root_idx, False, st.st_size,
                                  int(st.st_mtime), letter)
        results = []
        parallel = len(jobs) > 1 and not os.environ.get("SIFT_NO_PARALLEL")
        if parallel:
            from concurrent.futures import ProcessPoolExecutor
            with ProcessPoolExecutor(max_workers=min(8, len(jobs))) as ex:
                futs = [ex.submit(_scan_subtree, p) for p, _g, _l in jobs]
                for i, fut in enumerate(futs):
                    results.append(fut.result())
                    if progress and (i + 1) % 8 == 0:
                        progress(f"索引中… {i + 1}/{len(jobs)} 子树")
        else:
            for p, _g, _l in jobs:
                results.append(_scan_subtree(p))
        for (path, attach, letter), (names, parents, is_dir, sizes, mtimes) in zip(jobs, results):
            off = len(self.names)
            self.names.extend(names)
            self.names_lower.extend(n.lower() for n in names)
            self.parents.extend(attach if p == -1 else p + off for p in parents)
            self.is_dir.extend(is_dir)
            self.sizes.extend(sizes)
            self.mtimes.extend(mtimes)
            self.drive_of.extend([letter] * len(names))
            self.tomb.extend(bytes(len(names)))
        self.entry_count = len(self.names)
        self.scan_seconds = time.perf_counter() - t0

    def _add(self, name, parent, is_dir, size, mtime, letter) -> int:
        idx = len(self.names)
        self.names.append(name)
        self.names_lower.append(name.lower())
        self.parents.append(parent)
        self.is_dir.append(1 if is_dir else 0)
        self.sizes.append(size)
        self.mtimes.append(mtime)
        self.drive_of.append(letter)
        self.tomb.append(0)
        return idx

    # -- 路径重建 -----------------------------------------------------------

    def paths_of(self, idx: int) -> tuple[str, str]:
        hit = self._path_cache.get(idx)
        if hit:
            return hit
        chain = []
        cur = idx
        while cur >= 0:
            chain.append(self.names[cur])
            cur = self.parents[cur]
        chain.reverse()
        full = chain[0] + "\\".join(chain[1:])
        path = full.rsplit("\\", 1)[0] if len(chain) > 1 else chain[0]
        if len(self._path_cache) > 300_000:
            self._path_cache.clear()
        self._path_cache[idx] = (full, path)
        return full, path

    def info(self) -> str:
        mode = "MFT+USN" if self.mode == "mft" else "遍历"
        return f"Hairline 自主索引（{mode}） · {self.entry_count:,} 条目 · 建索引 {self.scan_seconds:.1f}s"

    # -- MFT 直读（需管理员） -------------------------------------------------

    def scan_mft(self, drives: list[str] | None = None, progress=None) -> None:
        t0 = time.perf_counter()
        mft.enable_volume_privileges()
        self._reset()
        self.mode = "mft"
        self.roots = []
        letters = drives or ready_drives()
        root_by_letter = {}
        jobs = []
        for letter in letters:
            h = mft.open_volume(letter)
            vd = mft.volume_data(h)
            runs = mft.mft_runs(h, vd)
            mft.KERNEL32.CloseHandle(h)
            root_idx = self._add(f"{letter}:\\", -1, True, 0, 0, letter)
            self.rec_map[5] = root_idx
            root_by_letter[letter] = root_idx
            self.roots.append(f"{letter}:\\")
            frs = vd.BytesPerFileRecordSegment
            bpc = vd.BytesPerCluster
            sector = vd.BytesPerSector
            max_rec = vd.MftValidDataLength // frs
            extents = []
            acc = 0
            for lcn, clusters in runs:
                extents.append((acc, lcn, clusters))
                acc += clusters * bpc // frs
            nj = min(4, os.cpu_count() or 4)
            per = max(1, acc // nj)
            cur, cur_n, chunks = [], 0, []
            for e in extents:
                cur.append(e)
                cur_n += e[2] * bpc // frs
                if cur_n >= per:
                    chunks.append(cur)
                    cur, cur_n = [], 0
            if cur:
                chunks.append(cur)
            for ch in chunks:
                jobs.append((letter, ch, max_rec, frs, bpc, sector))
        parallel = len(jobs) > 1 and not os.environ.get("SIFT_NO_PARALLEL")
        results = []
        if parallel:
            from concurrent.futures import ProcessPoolExecutor
            with ProcessPoolExecutor(max_workers=min(4, len(jobs))) as ex:
                futs = [ex.submit(_mft_job, j) for j in jobs]
                for i, fut in enumerate(futs):
                    results.append(fut.result())
                    if progress:
                        progress(f"MFT 解析… {i + 1}/{len(futs)} 块")
        else:
            for j in jobs:
                results.append(_mft_job(j))
        for (letter, _ch, _mr, _f, _b, _s), block in zip(jobs, results):
            names, parents, is_dir, sizes, mtimes, ris = block
            off = len(self.names)
            self.names.extend(names)
            self.names_lower.extend(n.lower() for n in names)
            self.parents.extend(parents)
            self.is_dir.extend(is_dir)
            self.sizes.extend(sizes)
            self.mtimes.extend(mtimes)
            self.drive_of.extend([letter] * len(names))
            self.tomb.extend(bytes(len(names)))
            rm = self.rec_map
            for i, ri in enumerate(ris):
                if ri not in rm:
                    rm[ri] = off + i
        for i in range(len(self.parents)):
            pr = self.parents[i]
            if pr >= 0:
                self.parents[i] = self.rec_map.get(pr, root_by_letter.get(self.drive_of[i], 0))
        self._mft_handles = {}
        self.entry_count = len(self.names)
        self.scan_seconds = time.perf_counter() - t0

    def start_monitor(self):
        """MFT 模式下启动 USN 增量监控线程（daemon）。"""
        if self.mode != "mft" or self._monitor is not None:
            return self._monitor
        self._monitor = UsnMonitor(self)
        self._monitor.start()
        return self._monitor

    # -- 变更监控应用（ReadDirectoryChangesW） --------------------------------

    def build_path_map(self) -> None:
        """全路径 → 条目下标（监控用 O(1) 定位）。"""
        self.path_map = {}
        for i in range(len(self.names)):
            if not self.tomb[i]:
                self.path_map[self.paths_of(i)[0]] = i

    def _parent_idx_of(self, full: str) -> int:
        parent = full.rsplit("\\", 1)[0]
        if len(parent) == 2 and parent[1] == ":":
            parent += "\\"
        idx = self.path_map.get(parent)
        if idx is None:
            # 父目录不在索引（新建目录链）：逐层补建
            parts = parent.split("\\")
            cur = self.path_map.get(parts[0] + "\\" if parts[0].endswith(":") else parts[0], 0)
            acc = parts[0]
            for p in parts[1:]:
                acc = acc + "\\" + p
                nxt = self.path_map.get(acc)
                if nxt is None:
                    nxt = self._add(p, cur, True, 0, int(time.time()), acc[0].upper())
                    self.path_map[acc] = nxt
                    self.entry_count = len(self.names)
                cur = nxt
            idx = cur
        return idx

    def apply_change(self, action: int, full: str) -> None:
        import watcher as _w
        if action in (_w.ACTION_ADDED, _w.ACTION_RENAME_NEW):
            if full in self.path_map:
                return
            try:
                st = os.stat(full)
            except OSError:
                return
            is_dir = os.path.isdir(full)
            pidx = self._parent_idx_of(full)
            letter = full[0].upper() if len(full) > 1 and full[1] == ":" else ""
            idx = self._add(os.path.basename(full), pidx, is_dir,
                            0 if is_dir else st.st_size, int(st.st_mtime), letter)
            self.path_map[full] = idx
            self.entry_count = len(self.names)
        elif action in (_w.ACTION_REMOVED, _w.ACTION_RENAME_OLD):
            idx = self.path_map.pop(full, None)
            if idx is None:
                return
            self.tomb[idx] = 1
            if self.is_dir[idx]:
                dead = {idx}
                changed = True
                while changed:
                    changed = False
                    for i in range(len(self.parents)):
                        if not self.tomb[i] and self.parents[i] in dead:
                            self.tomb[i] = 1
                            dead.add(i)
                            changed = True
                for p, i in list(self.path_map.items()):
                    if i in dead:
                        del self.path_map[p]
        elif action == _w.ACTION_MODIFIED:
            idx = self.path_map.get(full)
            if idx is None or self.tomb[idx] or self.is_dir[idx]:
                return
            try:
                st = os.stat(full)
                self.sizes[idx] = st.st_size
                self.mtimes[idx] = int(st.st_mtime)
            except OSError:
                pass

    def apply_usn(self, letter: str, ev: dict) -> None:
        reason = ev["reason"]
        ref = ev["ref"]
        if reason & (mft.USN_REASON_FILE_CREATE | mft.USN_REASON_RENAME_NEW_NAME):
            if ref in self.rec_map:
                return
            parent_idx = self.rec_map.get(ev["parent"], 0)
            is_dir = bool(ev["attrs"] & 0x10)
            idx = self._add(ev["name"], parent_idx, is_dir, 0, int(time.time()), letter)
            self.rec_map[ref] = idx
            self.entry_count = len(self.names)
        elif reason & (mft.USN_REASON_FILE_DELETE | mft.USN_REASON_RENAME_OLD_NAME):
            idx = self.rec_map.pop(ref, None)
            if idx is not None:
                self.tomb[idx] = 1
        elif reason & mft.USN_REASON_CLOSE:
            idx = self.rec_map.get(ref)
            if idx is not None and not self.tomb[idx] and not self.is_dir[idx]:
                full, _ = self.paths_of(idx)
                try:
                    st = os.stat(full)
                    self.sizes[idx] = st.st_size
                    self.mtimes[idx] = int(st.st_mtime)
                except OSError:
                    pass

    # -- 搜索 ---------------------------------------------------------------

    # -- 加速搜索：全盘 blob + C 级 find/regex + 偏移反查 ----------------------

    def _build_name_blobs(self):
        if getattr(self, "_name_low", None) is not None:
            return
        off = array("q")
        off_s = array("q")
        low = bytearray()
        orig = bytearray()
        acc = 0
        for n, nl in zip(self.names, self.names_lower):
            off.append(len(low))
            off_s.append(acc)
            acc += len(nl) + 1
            low += nl.encode("utf-8", "surrogatepass") + b"\n"
            orig += n.encode("utf-8", "surrogatepass") + b"\n"
        self._off = off
        self._off_s = off_s
        self._name_low = bytes(low)
        self._name_orig = bytes(orig)
        self._name_low_s = None
        self._name_orig_s = None

    def _build_path_blobs(self):
        with self._path_lock:
            if getattr(self, "_path_low", None) is not None:
                return
            off = array("q")
            off_s = array("q")
            low = bytearray()
            orig = bytearray()
            acc = 0
            for i in range(len(self.names)):
                full = self.paths_of(i)[0]
                off.append(len(low))
                off_s.append(acc)
                acc += len(full) + 1
                low += full.lower().encode("utf-8", "surrogatepass") + b"\n"
                orig += full.encode("utf-8", "surrogatepass") + b"\n"
            self._poff = off
            self._poff_s = off_s
            self._path_low = bytes(low)
            self._path_orig = bytes(orig)
            self._path_low_s = None
            self._path_orig_s = None

    def _postings(self):
        if getattr(self, "_ext_post", None) is not None:
            return
        ext_post = {}
        drv_post = {}
        for i in range(len(self.names)):
            if self.tomb[i]:
                continue
            drv_post.setdefault(self.drive_of[i], []).append(i)
            if not self.is_dir[i]:
                n = self.names_lower[i]
                if "." in n:
                    ext_post.setdefault(n.rsplit(".", 1)[1], []).append(i)
        self._ext_post = ext_post
        self._drv_post = drv_post

    def prebuild(self):
        """启动时预建名字 blob 与倒排表；路径 blob 后台预建（不阻塞首搜）。"""
        self._build_name_blobs()
        self._postings()
        threading.Thread(target=self._build_path_blobs, daemon=True,
                         name="hairline-pathblob").start()

    @staticmethod
    def _longest_literal(pat: str) -> str:
        """提取正则中最长字面串（用于预过滤候选）。"""
        best = cur = ""
        i = 0
        meta = set("^$.*+?[](){}|")
        while i < len(pat):
            c = pat[i]
            if c == "\\" and i + 1 < len(pat):
                nxt = pat[i + 1]
                cur = "" if nxt in "dDsSwWbBAnZ" else cur + nxt
                i += 2
                continue
            cur = "" if c in meta else cur + c
            if len(cur) > len(best):
                best = cur
            i += 1
        return best

    def _candidates(self, word: str, spec: SearchSpec) -> set:
        from bisect import bisect_right
        if spec.match_path:
            self._build_path_blobs()
            off = self._poff
            blob = self._path_orig if spec.match_case else self._path_low
            sattr = "_path_orig_s" if spec.match_case else "_path_low_s"
        else:
            self._build_name_blobs()
            off = self._off
            blob = self._name_orig if spec.match_case else self._name_low
            sattr = "_name_orig_s" if spec.match_case else "_name_low_s"
        out = set()
        if spec.whole_word:
            # 先子串定位候选，再逐候选验证词边界（避免全 blob 正则扫描）
            wb = word.encode("utf-8", "surrogatepass")
            pos = blob.find(wb)
            cands = set()
            while pos != -1:
                cands.add(bisect_right(off, pos) - 1)
                pos = blob.find(wb, pos + 1)
            flags = 0 if spec.match_case else re.IGNORECASE
            rx = re.compile(r"\b" + re.escape(word) + r"\b", flags)
            for i in cands:
                target = self.paths_of(i)[0] if spec.match_path else self.names[i]
                if not spec.match_case:
                    target = target.lower()
                if rx.search(target):
                    out.add(i)
            return out
        if spec.regex:
            flags = (0 if spec.match_case else re.IGNORECASE) | re.MULTILINE
            try:
                rx = re.compile(word, flags)
            except re.error:
                return out
            lit = self._longest_literal(word)
            if len(lit) >= 3:
                # 字面量预过滤：子串定位候选后逐候选验证正则（毫秒级）
                lb = lit if spec.match_case else lit.lower()
                wb = lb.encode("utf-8", "surrogatepass")
                pos = blob.find(wb)
                while pos != -1:
                    i = bisect_right(off, pos) - 1
                    target = self.paths_of(i)[0] if spec.match_path else self.names[i]
                    if rx.search(target):
                        out.add(i)
                    pos = blob.find(wb, pos + 1)
                return out
            s = getattr(self, sattr)
            if s is None:
                s = blob.decode("utf-8", "surrogatepass")
                setattr(self, sattr, s)
            off_s = self._poff_s if spec.match_path else self._off_s
            for m in rx.finditer(s):
                out.add(bisect_right(off_s, m.start()) - 1)
        else:
            wb = word.encode("utf-8", "surrogatepass")
            pos = blob.find(wb)
            while pos != -1:
                out.add(bisect_right(off, pos) - 1)
                pos = blob.find(wb, pos + 1)
        return out

    def search(self, spec: SearchSpec) -> QueryResult:
        t0 = time.perf_counter()
        raw_words = spec.text.split() + spec.refine.split()
        words = raw_words if spec.match_case else [w.lower() for w in raw_words]
        exts = set(spec.exts) if spec.exts else None
        drives = set(spec.drives) if spec.drives else None

        if words:
            cands = None
            for w in words:
                c = self._candidates(w, spec)
                cands = c if cands is None else (cands & c)
                if not cands:
                    break
            # 排序保证确定性：set 的迭代顺序随 hash 变化，会让同名并列项的
            # 排序结果不可复现（Rust 内核按条目下标序，结果确定）
            matched = sorted(cands) if cands else []
        else:
            self._postings()
            if exts is not None and len(exts) == 1:
                matched = list(self._ext_post.get(next(iter(exts)), []))
            elif drives is not None and len(drives) == 1:
                matched = list(self._drv_post.get(next(iter(drives)), []))
            else:
                matched = [i for i in range(len(self.names)) if not self.tomb[i]]

        filtered = []
        for i in matched:
            if self.tomb[i]:
                continue
            if drives and self.drive_of[i] not in drives:
                continue
            if spec.files_only and self.is_dir[i]:
                continue
            if exts is not None:
                if self.is_dir[i]:
                    continue
                n = self.names_lower[i]
                if "." not in n or n.rsplit(".", 1)[1] not in exts:
                    continue
            filtered.append(i)
        matched = filtered

        base, _, desc = spec.sort.partition("-")
        if base == "date":
            base = "date-modified"
        keys = {
            "name": lambda i: self.names_lower[i],
            "path": lambda i: self.paths_of(i)[0].lower(),
            "size": lambda i: self.sizes[i],
            "date-modified": lambda i: self.mtimes[i],
        }
        # 注意：desc 是 "asc"/"desc" 字符串，必须显式比较（否则非空即真 → 永远反向）
        matched.sort(key=keys.get(base, keys["name"]), reverse=(desc == "desc"))

        total = len(matched)
        results = []
        for i in matched[spec.offset:spec.offset + spec.limit]:
            full, path = self.paths_of(i)
            is_dir = bool(self.is_dir[i])
            name = self.names[i]
            ext = name.rsplit(".", 1)[1].lower() if (not is_dir and "." in name) else None
            results.append(Result(
                name=name, path=path, full_path=full, is_folder=is_dir,
                extension=ext,
                size=None if is_dir else self.sizes[i],
                date_modified=datetime.fromtimestamp(self.mtimes[i]) if self.mtimes[i] else None,
            ))
        return QueryResult(total, results, (time.perf_counter() - t0) * 1000.0)


class UsnMonitor(threading.Thread):
    """阻塞读 USN 日志，把变更增量应用到索引（daemon，退出随进程）。"""

    def __init__(self, index: NativeIndex):
        super().__init__(daemon=True, name="hairline-usn")
        self.index = index
        self._stop = threading.Event()
        self.applied = 0

    def stop(self):
        self._stop.set()

    def run(self):
        handles = getattr(self.index, "_mft_handles", {})
        journals = {}
        for letter, h in handles.items():
            try:
                jd = mft.query_journal(h)
                journals[letter] = (h, jd.UsnJournalID, jd.NextUsn)
            except OSError:
                continue
        while not self._stop.is_set():
            idle = True
            for letter, (h, jid, next_usn) in list(journals.items()):
                if self._stop.is_set():
                    return
                try:
                    new_usn, events = mft.read_journal(h, jid, next_usn)
                except OSError:
                    journals.pop(letter, None)
                    continue
                journals[letter] = (h, jid, new_usn)
                for ev in events:
                    self.index.apply_usn(letter, ev)
                    self.applied += 1
                if events:
                    idle = False
            if idle:
                self._stop.wait(0.2)
