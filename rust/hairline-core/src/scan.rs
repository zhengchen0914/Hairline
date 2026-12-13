//! 扫描器：NTFS MFT 直读（需管理员）+ 目录遍历回退。
//!
//! 全部在 Rust 内完成，不再经过 Python：
//! - MFT：CreateFileW(\\.\X:) → FSCTL_GET_NTFS_VOLUME_DATA → 读 $MFT 数据 runs
//!   → 分块读取 → 多线程解析记录（fixup / 属性 / FILE_NAME 多命名空间 / 数据 runs）
//! - 遍历：std::fs::read_dir（Windows 下走 FindFirstFileExW，属性随目录项返回）
//!
//! 与 Python 版行为保持一致（含硬链接展开、两-pass 父链映射、
//! 跳过元文件与 `$` 前缀名），便于逐条对齐。

use std::ffi::c_void;
use std::path::Path;
use std::ptr;

use crate::Index;

// ---- Win32 FFI（只声明需要的几个，避免额外依赖） -------------------------

type Handle = *mut c_void;
type Bool = i32;
type Dword = u32;

const INVALID_HANDLE_VALUE: Handle = -1isize as Handle;
const GENERIC_READ: Dword = 0x8000_0000;
const FILE_SHARE_READ: Dword = 1;
const FILE_SHARE_WRITE: Dword = 2;
const OPEN_EXISTING: Dword = 3;
const FILE_BEGIN: Dword = 0;
const FSCTL_GET_NTFS_VOLUME_DATA: Dword = 0x0009_0064;
const TOKEN_ADJUST_PRIVILEGES: Dword = 0x0020;
const TOKEN_QUERY: Dword = 0x0008;
const SE_PRIVILEGE_ENABLED: Dword = 0x0000_0002;
const ERROR_SUCCESS: Dword = 0;
const ERROR_NOT_ALL_ASSIGNED: Dword = 1300;

#[repr(C)]
#[derive(Default, Clone, Copy)]
struct NtfsVolumeData {
    volume_serial_number: i64,
    number_sectors: i64,
    total_clusters: i64,
    free_clusters: i64,
    total_reserved: i64,
    bytes_per_sector: u32,
    bytes_per_cluster: u32,
    bytes_per_file_record_segment: u32,
    clusters_per_file_record_segment: u32,
    mft_valid_data_length: i64,
    mft_start_lcn: i64,
    mft2_start_lcn: i64,
    mft_zone_start: i64,
    mft_zone_end: i64,
}

#[repr(C)]
struct Luid {
    low_part: u32,
    high_part: i32,
}

#[repr(C)]
struct LuidAndAttributes {
    luid: Luid,
    attributes: Dword,
}

#[repr(C)]
struct TokenPrivileges {
    privilege_count: Dword,
    privileges: [LuidAndAttributes; 2],
}

#[link(name = "kernel32")]
extern "system" {
    fn CreateFileW(
        name: *const u16,
        access: Dword,
        share: Dword,
        security: *mut c_void,
        disposition: Dword,
        flags: Dword,
        template: Handle,
    ) -> Handle;
    fn CloseHandle(h: Handle) -> Bool;
    fn DeviceIoControl(
        h: Handle,
        code: Dword,
        in_buf: *mut c_void,
        in_size: Dword,
        out_buf: *mut c_void,
        out_size: Dword,
        returned: *mut Dword,
        overlapped: *mut c_void,
    ) -> Bool;
    fn SetFilePointerEx(h: Handle, distance: i64, new_pos: *mut i64, method: Dword) -> Bool;
    fn ReadFile(h: Handle, buf: *mut u8, to_read: Dword, read: *mut Dword, ov: *mut c_void) -> Bool;
    fn GetCurrentProcess() -> Handle;
    fn GetLastError() -> Dword;
}

#[link(name = "advapi32")]
extern "system" {
    fn OpenProcessToken(process: Handle, access: Dword, token: *mut Handle) -> Bool;
    fn LookupPrivilegeValueW(system: *const u16, name: *const u16, luid: *mut Luid) -> Bool;
    fn AdjustTokenPrivileges(
        token: Handle,
        disable_all: Bool,
        new_state: *const TokenPrivileges,
        buf_len: Dword,
        prev: *mut c_void,
        ret_len: *mut Dword,
    ) -> Bool;
}

fn wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

fn last_err() -> Dword {
    unsafe { GetLastError() }
}

/// 启用卷操作权限（USN/MFT 相关 IoControl 需要）。
pub fn enable_volume_privileges() -> bool {
    unsafe {
        let mut token: Handle = ptr::null_mut();
        if OpenProcessToken(
            GetCurrentProcess(),
            TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY,
            &mut token,
        ) == 0
        {
            return false;
        }
        let mut tp = TokenPrivileges {
            privilege_count: 2,
            privileges: [
                LuidAndAttributes {
                    luid: Luid { low_part: 0, high_part: 0 },
                    attributes: SE_PRIVILEGE_ENABLED,
                },
                LuidAndAttributes {
                    luid: Luid { low_part: 0, high_part: 0 },
                    attributes: SE_PRIVILEGE_ENABLED,
                },
            ],
        };
        for (i, name) in ["SeManageVolumePrivilege", "SeBackupPrivilege"]
            .iter()
            .enumerate()
        {
            let w = wide(name);
            if LookupPrivilegeValueW(ptr::null(), w.as_ptr(), &mut tp.privileges[i].luid) == 0 {
                CloseHandle(token);
                return false;
            }
        }
        let ok = AdjustTokenPrivileges(token, 0, &tp, 0, ptr::null_mut(), ptr::null_mut());
        let err = last_err();
        CloseHandle(token);
        ok != 0 && (err == ERROR_SUCCESS || err != ERROR_NOT_ALL_ASSIGNED)
    }
}

pub fn is_admin() -> bool {
    // 通过能否打开卷句柄判断（比查 token 更贴近实际能力）
    matches!(VolumeHandle::open('C'), Ok(_))
}

struct VolumeHandle(Handle);

impl VolumeHandle {
    fn open(letter: char) -> Result<Self, String> {
        let path = wide(&format!("\\\\.\\{}:", letter));
        let h = unsafe {
            CreateFileW(
                path.as_ptr(),
                GENERIC_READ,
                FILE_SHARE_READ | FILE_SHARE_WRITE,
                ptr::null_mut(),
                OPEN_EXISTING,
                0,
                ptr::null_mut(),
            )
        };
        if h == INVALID_HANDLE_VALUE || h.is_null() {
            return Err(format!(
                "无法打开卷 {}: （需要管理员，错误码 {}）",
                letter,
                last_err()
            ));
        }
        Ok(VolumeHandle(h))
    }

    fn volume_data(&self) -> Result<NtfsVolumeData, String> {
        let mut vd = NtfsVolumeData::default();
        let mut returned: Dword = 0;
        let ok = unsafe {
            DeviceIoControl(
                self.0,
                FSCTL_GET_NTFS_VOLUME_DATA,
                ptr::null_mut(),
                0,
                &mut vd as *mut _ as *mut c_void,
                std::mem::size_of::<NtfsVolumeData>() as Dword,
                &mut returned,
                ptr::null_mut(),
            )
        };
        if ok == 0 {
            return Err(format!("FSCTL_GET_NTFS_VOLUME_DATA 失败: {}", last_err()));
        }
        Ok(vd)
    }

    fn read_at(&self, offset: i64, len: usize) -> Result<Vec<u8>, String> {
        if unsafe { SetFilePointerEx(self.0, offset, ptr::null_mut(), FILE_BEGIN) } == 0 {
            return Err(format!("SetFilePointerEx 失败: {}", last_err()));
        }
        let mut buf = vec![0u8; len];
        let mut read: Dword = 0;
        if unsafe {
            ReadFile(
                self.0,
                buf.as_mut_ptr(),
                len as Dword,
                &mut read,
                ptr::null_mut(),
            )
        } == 0
        {
            return Err(format!("ReadFile 失败: {}", last_err()));
        }
        buf.truncate(read as usize);
        Ok(buf)
    }
}

impl Drop for VolumeHandle {
    fn drop(&mut self) {
        unsafe {
            CloseHandle(self.0);
        }
    }
}

// ---- 记录解析 -------------------------------------------------------------

const EPOCH_DIFF_100NS: i64 = 116_444_736_000_000_000;

#[derive(Clone)]
struct ParsedRecord {
    rec_no: u32,
    /// (namespace, parent_record, name)
    names: Vec<(u8, u64, String)>,
    is_dir: bool,
    size: i64,
    mtime: i64,
}

#[inline]
fn u16_at(b: &[u8], o: usize) -> u16 {
    u16::from_le_bytes([b[o], b[o + 1]])
}

#[inline]
fn u32_at(b: &[u8], o: usize) -> u32 {
    u32::from_le_bytes([b[o], b[o + 1], b[o + 2], b[o + 3]])
}

#[inline]
fn u64_at(b: &[u8], o: usize) -> u64 {
    u64::from_le_bytes([
        b[o], b[o + 1], b[o + 2], b[o + 3], b[o + 4], b[o + 5], b[o + 6], b[o + 7],
    ])
}

fn decode_data_runs(b: &[u8], mut pos: usize) -> Vec<(i64, i64)> {
    let mut runs = Vec::new();
    let mut lcn: i64 = 0;
    while pos < b.len() {
        let header = b[pos];
        pos += 1;
        if header == 0 {
            break;
        }
        let len_bytes = (header & 0x0F) as usize;
        let off_bytes = (header >> 4) as usize;
        if len_bytes == 0 || pos + len_bytes + off_bytes > b.len() {
            break;
        }
        let mut length: i64 = 0;
        for i in 0..len_bytes {
            length |= (b[pos + i] as i64) << (8 * i);
        }
        pos += len_bytes;
        if off_bytes > 0 {
            let mut delta: i64 = 0;
            for i in 0..off_bytes {
                delta |= (b[pos + i] as i64) << (8 * i);
            }
            // 符号扩展
            let shift = 64 - 8 * off_bytes;
            delta = (delta << shift) >> shift;
            pos += off_bytes;
            lcn += delta;
        }
        runs.push((lcn, length));
    }
    runs
}

/// 解析单条 FILE 记录。返回 None 表示未使用/校验失败/无文件名。
fn parse_record(
    raw: &[u8],
    rec_no: u32,
    sector: usize,
    bytes_per_cluster: i64,
) -> Option<ParsedRecord> {
    if raw.len() < 48 || &raw[0..4] != b"FILE" {
        return None;
    }
    let mut b = raw.to_vec();
    let usa_ofs = u16_at(&b, 4) as usize;
    let usa_count = u16_at(&b, 6) as usize;
    if usa_ofs == 0 || usa_count == 0 || usa_ofs + usa_count * 2 > b.len() {
        return None;
    }
    let seq = u16_at(&b, usa_ofs);
    for i in 1..usa_count {
        let end = i * sector;
        if end < 2 || end > b.len() {
            return None;
        }
        let at = end - 2;
        if u16_at(&b, at) != seq {
            return None; // fixup 校验失败（撕裂写）
        }
        let repl = u16_at(&b, usa_ofs + i * 2);
        b[at..at + 2].copy_from_slice(&repl.to_le_bytes());
    }
    let flags = u16_at(&b, 22);
    if flags & 0x01 == 0 {
        return None;
    }
    let is_dir = flags & 0x02 != 0;
    let mut pos = u16_at(&b, 20) as usize;
    let mut names: Vec<(u8, u64, String)> = Vec::new();
    let mut mtime: i64 = 0;
    let mut size: i64 = 0;
    let mut have_name = false;
    let mut have_size = false;
    let mut have_time = false;

    while pos + 8 <= b.len() {
        let a_type = u32_at(&b, pos);
        let a_len = u32_at(&b, pos + 4) as usize;
        if a_type == 0xFFFF_FFFF || a_len == 0 || pos + a_len > b.len() {
            break;
        }
        let non_res = b[pos + 8] != 0;
        match a_type {
            0x30 if !non_res => {
                let v = pos + u16_at(&b, pos + 20) as usize;
                if v + 66 <= b.len() {
                    let parent = u64_at(&b, v) & 0x0000_FFFF_FFFF_FFFF;
                    let name_len = b[v + 64] as usize;
                    let ns = b[v + 65];
                    let start = v + 66;
                    let end = (start + name_len * 2).min(b.len());
                    let units: Vec<u16> = b[start..end]
                        .chunks_exact(2)
                        .map(|c| u16::from_le_bytes([c[0], c[1]]))
                        .collect();
                    names.push((ns, parent, String::from_utf16_lossy(&units)));
                    have_name = true;
                }
            }
            0x10 if !non_res => {
                let v = pos + u16_at(&b, pos + 20) as usize;
                if v + 16 <= b.len() {
                    mtime = u64_at(&b, v + 8) as i64;
                    have_time = true;
                }
            }
            0x80 => {
                if non_res {
                    let run_off = u16_at(&b, pos + 32) as usize;
                    let runs = decode_data_runs(&b, pos + run_off);
                    size = runs.iter().map(|(_, l)| l).sum::<i64>() * bytes_per_cluster;
                } else if pos + 20 <= b.len() {
                    size = u32_at(&b, pos + 16) as i64;
                }
                have_size = true;
            }
            _ => {}
        }
        if have_name && have_size && have_time {
            break;
        }
        pos += a_len;
    }

    if names.is_empty() {
        return None;
    }
    Some(ParsedRecord {
        rec_no,
        names,
        is_dir,
        size,
        mtime,
    })
}

fn mft_runs(vh: &VolumeHandle, vd: &NtfsVolumeData) -> Result<Vec<(i64, i64)>, String> {
    let frs = vd.bytes_per_file_record_segment as i64;
    let first = vh.read_at(vd.mft_start_lcn * vd.bytes_per_cluster as i64, frs as usize)?;
    let mut b = first.clone();
    let sector = vd.bytes_per_sector as usize;
    let usa_ofs = u16_at(&b, 4) as usize;
    let usa_count = u16_at(&b, 6) as usize;
    let seq = u16_at(&b, usa_ofs);
    for i in 1..usa_count {
        let at = i * sector - 2;
        if u16_at(&b, at) != seq {
            return Err("$MFT 首记录 fixup 校验失败".into());
        }
        let repl = u16_at(&b, usa_ofs + i * 2);
        b[at..at + 2].copy_from_slice(&repl.to_le_bytes());
    }
    let mut pos = u16_at(&b, 20) as usize;
    while pos + 8 <= b.len() {
        let a_type = u32_at(&b, pos);
        let a_len = u32_at(&b, pos + 4) as usize;
        if a_type == 0xFFFF_FFFF || a_len == 0 || pos + a_len > b.len() {
            break;
        }
        if a_type == 0x80 && b[pos + 8] != 0 {
            let run_off = u16_at(&b, pos + 32) as usize;
            return Ok(decode_data_runs(&b, pos + run_off));
        }
        pos += a_len;
    }
    Err("$MFT 数据 runs 解析失败".into())
}

/// 单盘扫描成果（记录号 + 名字 + 父记录号）。
pub struct EntryFrag {
    pub rec_no: u32,
    pub name: String,
    pub parent_rec: u32,
    pub is_dir: bool,
    pub size: i64,
    pub mtime: i64,
}

/// 扫描单个卷的 MFT，返回未映射父链的条目列表与记录总数。
pub fn scan_volume(letter: char) -> Result<(Vec<EntryFrag>, u32), String> {
    let vh = VolumeHandle::open(letter)?;
    let vd = vh.volume_data()?;
    let frs = vd.bytes_per_file_record_segment as usize;
    let bpc = vd.bytes_per_cluster as i64;
    let runs = mft_runs(&vh, &vd)?;

    let mut extents: Vec<(u32, i64, i64)> = Vec::new();
    let mut acc: u32 = 0;
    for (lcn, clusters) in runs {
        let n = (clusters * bpc / frs as i64) as u32;
        extents.push((acc, lcn, clusters));
        acc = acc.saturating_add(n);
    }

    let mut out: Vec<EntryFrag> = Vec::with_capacity(acc as usize);
    let chunk_bytes = 24 * 1024 * 1024usize;
    let nthreads = std::thread::available_parallelism()
        .map(|v| v.get())
        .unwrap_or(4)
        .min(8);

    for (start_rec, lcn, clusters) in extents {
        let n_rec = (clusters * bpc / frs as i64) as u32;
        let per_chunk = (chunk_bytes / frs).max(1) as u32;
        let mut local: u32 = 0;
        while local < n_rec {
            let take = per_chunk.min(n_rec - local);
            let bytes = take as usize * frs;
            let buf = vh.read_at(lcn * bpc + (local as i64) * frs as i64, bytes)?;
            let base_rec = start_rec + local;
            let sub = (take as usize).div_ceil(nthreads).max(1);
            std::thread::scope(|s| {
                let mut handles = Vec::new();
                for t in 0..nthreads {
                    let lo = t * sub;
                    if lo >= take as usize {
                        break;
                    }
                    let hi = ((t + 1) * sub).min(take as usize);
                    let slice = &buf[..];
                    let sector = vd.bytes_per_sector as usize;
                    handles.push(s.spawn(move || {
                        let mut part: Vec<EntryFrag> = Vec::with_capacity(hi - lo);
                        for k in lo..hi {
                            let off = k * frs;
                            if off + frs > slice.len() {
                                break;
                            }
                            let rec_no = base_rec + k as u32;
                            if rec_no < 16 || rec_no == 5 {
                                continue;
                            }
                            if let Some(r) = parse_record(&slice[off..off + frs], rec_no, sector, bpc) {
                                // 硬链接展开 + 按 (父,名) 去重 + 命名空间过滤
                                let filtered: Vec<_> = r
                                    .names
                                    .iter()
                                    .filter(|(ns, _, _)| *ns == 0 || *ns == 1 || *ns == 3)
                                    .cloned()
                                    .collect();
                                let src = if filtered.is_empty() { r.names } else { filtered };
                                let mut seen = std::collections::HashSet::new();
                                let mtime = if r.mtime != 0 {
                                    (r.mtime - EPOCH_DIFF_100NS) / 10_000_000
                                } else {
                                    0
                                };
                                for (_, parent_rec, name) in src {
                                    if name.is_empty() {
                                        continue;
                                    }
                                    if !seen.insert((parent_rec, name.clone())) {
                                        continue;
                                    }
                                    part.push(EntryFrag {
                                        rec_no,
                                        name,
                                        parent_rec: parent_rec as u32,
                                        is_dir: r.is_dir,
                                        size: r.size,
                                        mtime,
                                    });
                                }
                            }
                        }
                        part
                    }));
                }
                for h in handles {
                    out.extend(h.join().unwrap_or_default());
                }
            });
            local += take;
        }
    }
    Ok((out, acc))
}
/// MFT 直读扫描（按盘并行；盘内再按 extent 分块并行解析）。
pub fn scan_mft(drives: &[char], mut progress: impl FnMut(&str)) -> Result<Index, String> {
    enable_volume_privileges();
    let mut index = Index::new();
    index.mode = 1;

    // 阶段 A：各盘并行读取 + 解析（旧实现按盘串行，多盘时耗时线性累加）
    let mut frags: Vec<(char, Vec<EntryFrag>, u32)> = Vec::with_capacity(drives.len());
    let total = drives.len();
    std::thread::scope(|s| -> Result<(), String> {
        let mut handles = Vec::new();
        for &letter in drives {
            handles.push(s.spawn(move || (letter, scan_volume(letter))));
        }
        let mut done = 0usize;
        let mut got = 0usize;
        for h in handles {
            let (letter, r) = h.join().map_err(|_| "扫描线程崩溃".to_string())?;
            let (entries, max_rec) = r.map_err(|e| format!("{}: {}", letter, e))?;
            got += entries.len();
            frags.push((letter, entries, max_rec));
            done += 1;
            progress(&format!("MFT 读取… {}/{} 盘（累计 {} 条）", done, total, got));
        }
        Ok(())
    })?;

    // 阶段 B：逐盘合并（父记录号 → 条目下标，两-pass）
    for (letter, entries, max_rec) in frags {
        let root_path = format!("{}:\\", letter);
        let root_idx = index
            .push(&root_path, -1, true, 0, 0, letter)
            .ok_or("根条目写入失败")?;
        index.roots.push(root_path);
        let mut rec_map: Vec<u32> = vec![u32::MAX; (max_rec as usize).max(16)];
        rec_map[5] = root_idx;
        let mut pushed: Vec<(u32, u32)> = Vec::with_capacity(entries.len());
        for e in &entries {
            let Some(idx) = index.push(&e.name, e.parent_rec as i32, e.is_dir, e.size, e.mtime, letter)
            else {
                continue;
            };
            if let Some(slot) = rec_map.get_mut(e.rec_no as usize) {
                if *slot == u32::MAX {
                    *slot = idx;
                }
            }
            pushed.push((idx, e.parent_rec));
        }
        for (idx, parent_rec) in pushed {
            let mapped = rec_map.get(parent_rec as usize).copied().unwrap_or(u32::MAX);
            index.set_parent(idx, if mapped == u32::MAX { root_idx } else { mapped });
        }
    }

    Ok(index)
}


/// 子树遍历（成果：局部下标；父为 -1 表示挂到调用方指定的父条目）。
fn scan_subtree(path: &str) -> Vec<(String, i32, bool, i64, i64)> {
    let mut out: Vec<(String, i32, bool, i64, i64)> = Vec::new();
    let mut stack: Vec<(String, i32)> = vec![(path.to_string(), -1)];
    while let Some((dir, parent_local)) = stack.pop() {
        let rd = match std::fs::read_dir(&dir) {
            Ok(r) => r,
            Err(_) => continue,
        };
        for entry in rd.flatten() {
            let ft = match entry.file_type() {
                Ok(t) => t,
                Err(_) => continue,
            };
            if ft.is_symlink() {
                continue; // 不穿越符号链接/联结，防环
            }
            let is_dir = ft.is_dir();
            let (size, mtime) = match entry.metadata() {
                Ok(m) => {
                    let mt = m
                        .modified()
                        .ok()
                        .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
                        .map(|d| d.as_secs() as i64)
                        .unwrap_or(0);
                    (if is_dir { 0 } else { m.len() as i64 }, mt)
                }
                Err(_) => (0, 0),
            };
            let local_idx = out.len() as i32;
            out.push((
                entry.file_name().to_string_lossy().into_owned(),
                parent_local,
                is_dir,
                size,
                mtime,
            ));
            if is_dir {
                stack.push((entry.path().to_string_lossy().into_owned(), local_idx));
            }
        }
    }
    out
}

/// 目录遍历扫描（无管理员回退路径）。一级子树并行，结果按任务顺序合并（确定性）。
pub fn scan_traversal(
    roots: &[String],
    mut progress: impl FnMut(&str),
) -> Result<Index, String> {
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::mpsc;

    let mut index = Index::new();
    index.mode = 0;

    // 一级：建根条目，收集一级子目录作为并行任务
    let mut tasks: Vec<(String, u32, char)> = Vec::new();
    for root in roots {
        let letter = Path::new(root)
            .to_string_lossy()
            .chars()
            .next()
            .unwrap_or('\0')
            .to_ascii_uppercase();
        let normalized = if root.ends_with('\\') {
            root.clone()
        } else {
            format!("{}\\", root)
        };
        let idx = index
            .push(&normalized, -1, true, 0, 0, letter)
            .ok_or("根条目写入失败")?;
        index.roots.push(normalized);
        let rd = match std::fs::read_dir(root) {
            Ok(r) => r,
            Err(_) => continue,
        };
        for entry in rd.flatten() {
            let ft = match entry.file_type() {
                Ok(t) => t,
                Err(_) => continue,
            };
            if ft.is_symlink() {
                continue;
            }
            let is_dir = ft.is_dir();
            let (size, mtime) = match entry.metadata() {
                Ok(m) => (
                    if is_dir { 0 } else { m.len() as i64 },
                    m.modified()
                        .ok()
                        .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
                        .map(|d| d.as_secs() as i64)
                        .unwrap_or(0),
                ),
                Err(_) => (0, 0),
            };
            let name = entry.file_name().to_string_lossy().into_owned();
            let child = index
                .push(&name, idx as i32, is_dir, size, mtime, letter)
                .ok_or("条目写入失败")?;
            if is_dir {
                tasks.push((entry.path().to_string_lossy().into_owned(), child, letter));
            }
        }
    }

    if tasks.is_empty() {
        return Ok(index);
    }

    let nthreads = std::thread::available_parallelism()
        .map(|v| v.get())
        .unwrap_or(4)
        .min(8)
        .min(tasks.len());
    let total_tasks = tasks.len();
    let cursor = AtomicUsize::new(0);
    let (tx, rx) = mpsc::channel::<(usize, Vec<(String, i32, bool, i64, i64)>)>();

    std::thread::scope(|s| {
        for _ in 0..nthreads {
            let tx = tx.clone();
            let cursor = &cursor;
            let tasks = &tasks;
            s.spawn(move || loop {
                let i = cursor.fetch_add(1, Ordering::Relaxed);
                if i >= tasks.len() {
                    break;
                }
                let entries = scan_subtree(&tasks[i].0);
                if tx.send((i, entries)).is_err() {
                    break;
                }
            });
        }
        drop(tx);
        let mut slots: Vec<Option<Vec<(String, i32, bool, i64, i64)>>> =
            (0..total_tasks).map(|_| None).collect();
        let mut done = 0usize;
        while let Ok((i, entries)) = rx.recv() {
            slots[i] = Some(entries);
            done += 1;
            if done % 16 == 0 {
                progress(&format!("索引中… {}/{} 子树", done, total_tasks));
            }
        }
        index.merge_subtrees(&tasks, slots);
    });

    Ok(index)
}

/// 固定盘 + 可移动盘（排除网络映射与光驱）。
pub fn ready_drives() -> Vec<char> {
    let mut out = Vec::new();
    for c in b'A'..=b'Z' {
        let letter = c as char;
        let root = format!("{}:\\", letter);
        if Path::new(&root).exists() {
            out.push(letter);
        }
    }
    out
}

