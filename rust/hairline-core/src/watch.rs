//! 变更监控：ReadDirectoryChangesW（无需管理员，MFT/遍历模式通用）。
//!
//! 每个根一个 overlapped 目录句柄，单线程 WaitForMultipleObjects 收事件，
//! 解析 FILE_NOTIFY_INFORMATION 后把变更应用到索引。
//!
//! 路径解析不维护额外映射表（3.3M 条目的全路径字典要 500 MB+）：
//! 用 `Index::find_by_path` —— 借名字 blob 定位候选，再逐候选重建路径比对。
//! 删除目录时置墓碑，并由调用方触发一次后代清扫（一遍遍历约十余毫秒）。

use std::ffi::c_void;
use std::ptr;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, RwLock};
use std::thread::JoinHandle;
use std::time::Duration;

use crate::Index;

type Handle = *mut c_void;
type Bool = i32;
type Dword = u32;

const INVALID_HANDLE_VALUE: Handle = -1isize as Handle;
const FILE_LIST_DIRECTORY: Dword = 0x0001;
const FILE_SHARE_READ: Dword = 1;
const FILE_SHARE_WRITE: Dword = 2;
const FILE_SHARE_DELETE: Dword = 4;
const OPEN_EXISTING: Dword = 3;
const FILE_FLAG_BACKUP_SEMANTICS: Dword = 0x0200_0000;
const FILE_FLAG_OVERLAPPED: Dword = 0x4000_0000;

const NOTIFY_FILE_NAME: Dword = 0x0000_0001;
const NOTIFY_DIR_NAME: Dword = 0x0000_0002;
const NOTIFY_SIZE: Dword = 0x0000_0010;
const NOTIFY_LAST_WRITE: Dword = 0x0000_0020;
const NOTIFY_CREATION: Dword = 0x0000_0040;

const WAIT_TIMEOUT: Dword = 0x0000_0102;
const WAIT_FAILED: Dword = 0xFFFF_FFFF;
const BUF_SIZE: usize = 64 * 1024;

#[repr(C)]
struct Overlapped {
    internal: usize,
    internal_high: usize,
    offset: Dword,
    offset_high: Dword,
    h_event: Handle,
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
    fn CreateEventW(
        attrs: *mut c_void,
        manual_reset: Bool,
        initial: Bool,
        name: *const u16,
    ) -> Handle;
    fn ResetEvent(h: Handle) -> Bool;
    fn WaitForMultipleObjects(
        count: Dword,
        handles: *const Handle,
        wait_all: Bool,
        millis: Dword,
    ) -> Dword;
    fn GetOverlappedResult(
        file: Handle,
        ov: *mut Overlapped,
        transferred: *mut Dword,
        wait: Bool,
    ) -> Bool;
    fn ReadDirectoryChangesW(
        dir: Handle,
        buf: *mut c_void,
        len: Dword,
        subtree: Bool,
        filter: Dword,
        returned: *mut Dword,
        ov: *mut Overlapped,
        completion: *mut c_void,
    ) -> Bool;
    fn CancelIoEx(file: Handle, ov: *mut Overlapped) -> Bool;
}

fn wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

/// 索引上的变更应用（与 Python 版语义一致）。
impl Index {
    /// 按完整路径查找条目：用名字 blob 定位候选，再逐候选比对重建路径。
    ///
    /// 比较时忽略末尾反斜杠：根条目名是 `E:\\`（带尾斜杠），
    /// 而监控事件给的是 `E:\dir`（不带），不归一化就永远匹配不上。
    pub fn find_by_path(&self, path: &str) -> Option<u32> {
        let want = path.trim_end_matches('\\');
        let base = want.rsplit('\\').next().unwrap_or(want);
        if base.is_empty() {
            return None;
        }
        let mut needle = base.as_bytes().to_vec();
        for b in needle.iter_mut() {
            if b.is_ascii_uppercase() {
                *b += 32;
            }
        }
        for cand in self.substr_candidates(&needle, false, false) {
            let full = self.full_path(cand);
            if full.trim_end_matches('\\').eq_ignore_ascii_case(want) {
                return Some(cand);
            }
        }
        None
    }

    /// 路径的父目录（"C:\a\b" → "C:\a"；"C:\a" → "C:\"）。
    fn parent_dir_of(path: &str) -> String {
        match path.rfind('\\') {
            Some(p) if p <= 2 => format!("{}\\", &path[..p]),
            Some(p) => path[..p].to_string(),
            None => path.to_string(),
        }
    }

    /// 确保父目录存在（新建目录链时逐级补建），返回父条目下标。
    fn ensure_parent(&mut self, path: &str, letter: char) -> Option<u32> {
        let parent = Self::parent_dir_of(path);
        if let Some(i) = self.find_by_path(&parent) {
            return Some(i);
        }
        if parent.len() <= 3 {
            // 盘符根
            return self.find_by_path(&parent);
        }
        let gp = self.ensure_parent(&parent, letter)?;
        let name = parent.rsplit('\\').next().unwrap_or("").to_string();
        if name.is_empty() {
            return None;
        }
        self.push(&name, gp as i32, true, 0, now_secs(), letter)
    }

    /// 应用单条变更。action 取值同 FILE_NOTIFY_INFORMATION。
    pub fn apply_change(&mut self, action: u32, full_path: &str) {
        let letter = full_path
            .chars()
            .next()
            .map(|c| c.to_ascii_uppercase())
            .unwrap_or('\0');
        match action {
            1 | 5 => {
                // ADDED / RENAME_NEW
                if self.find_by_path(full_path).is_some() {
                    return;
                }
                let meta = match std::fs::metadata(full_path) {
                    Ok(m) => m,
                    Err(_) => return,
                };
                let is_dir = meta.is_dir();
                let size = if is_dir { 0 } else { meta.len() as i64 };
                let mtime = meta
                    .modified()
                    .ok()
                    .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
                    .map(|d| d.as_secs() as i64)
                    .unwrap_or(0);
                let name = full_path.rsplit('\\').next().unwrap_or("");
                if name.is_empty() {
                    return;
                }
                if let Some(parent) = self.ensure_parent(full_path, letter) {
                    self.push(name, parent as i32, is_dir, size, mtime, letter);
                }
            }
            2 | 4 => {
                // REMOVED / RENAME_OLD
                if let Some(i) = self.find_by_path(full_path) {
                    let was_dir = self.is_dir(i);
                    self.set_tomb(i);
                    if was_dir {
                        self.tomb_descendants();
                    }
                }
            }
            3 => {
                // MODIFIED
                if let Some(i) = self.find_by_path(full_path) {
                    if self.is_dir(i) || self.is_tomb(i) {
                        return;
                    }
                    if let Ok(m) = std::fs::metadata(full_path) {
                        let mt = m
                            .modified()
                            .ok()
                            .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
                            .map(|d| d.as_secs() as i64)
                            .unwrap_or(0);
                        self.update_meta(i, m.len() as i64, mt);
                    }
                }
            }
            _ => {}
        }
    }
}

fn now_secs() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

pub struct Watcher {
    stop: Arc<AtomicBool>,
    handle: Option<JoinHandle<()>>,
    pub applied: Arc<AtomicBool>, // 占位，便于后续统计
}

impl Watcher {
    pub fn stop(mut self) {
        self.stop.store(true, Ordering::SeqCst);
        if let Some(h) = self.handle.take() {
            let _ = h.join();
        }
    }

    pub fn is_running(&self) -> bool {
        self.handle.is_some() && !self.stop.load(Ordering::SeqCst)
    }
}

/// 启动监控线程（daemon 语义：进程退出即结束）。
pub fn start_watch(index: Arc<RwLock<Index>>, roots: Vec<String>) -> Watcher {
    let stop = Arc::new(AtomicBool::new(false));
    let stop2 = stop.clone();
    let handle = std::thread::spawn(move || {
        watch_loop(index, &roots, &stop2);
    });
    Watcher {
        stop,
        handle: Some(handle),
        applied: Arc::new(AtomicBool::new(false)),
    }
}

struct Root {
    dir: Handle,
    event: Handle,
    buf: Vec<u8>,
    ov: Box<Overlapped>,
    path: String,
}

fn issue_read(root: &mut Root, filter: Dword) -> bool {
    let Root {
        dir,
        event,
        buf,
        ov,
        ..
    } = root;
    unsafe {
        let o = ov.as_mut() as *mut Overlapped;
        (*o).internal = 0;
        (*o).internal_high = 0;
        (*o).offset = 0;
        (*o).offset_high = 0;
        (*o).h_event = *event;
        ReadDirectoryChangesW(
            *dir,
            buf.as_mut_ptr() as *mut c_void,
            BUF_SIZE as Dword,
            1,
            filter,
            ptr::null_mut(),
            o,
            ptr::null_mut(),
        ) != 0
    }
}

fn watch_loop(index: Arc<RwLock<Index>>, roots: &[String], stop: &AtomicBool) {
    let filter =
        NOTIFY_FILE_NAME | NOTIFY_DIR_NAME | NOTIFY_SIZE | NOTIFY_LAST_WRITE | NOTIFY_CREATION;
    let mut entries: Vec<Root> = Vec::new();
    for root in roots {
        let w = wide(root);
        let dir = unsafe {
            CreateFileW(
                w.as_ptr(),
                FILE_LIST_DIRECTORY,
                FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                ptr::null_mut(),
                OPEN_EXISTING,
                FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OVERLAPPED,
                ptr::null_mut(),
            )
        };
        if dir == INVALID_HANDLE_VALUE || dir.is_null() {
            continue;
        }
        let event = unsafe { CreateEventW(ptr::null_mut(), 1, 0, ptr::null()) };
        if event.is_null() {
            unsafe { CloseHandle(dir) };
            continue;
        }
        let mut r = Root {
            dir,
            event,
            buf: vec![0u8; BUF_SIZE],
            ov: Box::new(Overlapped {
                internal: 0,
                internal_high: 0,
                offset: 0,
                offset_high: 0,
                h_event: event,
            }),
            path: root.clone(),
        };
        if !issue_read(&mut r, filter) {
            unsafe {
                CloseHandle(event);
                CloseHandle(dir);
            }
            continue;
        }
        entries.push(r);
    }
    if entries.is_empty() {
        return;
    }

    let handles: Vec<Handle> = entries.iter().map(|e| e.event).collect();
    while !stop.load(Ordering::SeqCst) {
        let wait = unsafe {
            WaitForMultipleObjects(handles.len() as Dword, handles.as_ptr(), 0, 300)
        };
        if wait == WAIT_FAILED {
            break;
        }
        if wait == WAIT_TIMEOUT || wait as usize >= entries.len() {
            continue;
        }
        let i = wait as usize;
        let mut transferred: Dword = 0;
        let ok = unsafe {
            let Root { dir, ov, .. } = &mut entries[i];
            GetOverlappedResult(*dir, ov.as_mut() as *mut Overlapped, &mut transferred, 0)
        };
        if ok == 0 {
            break;
        }
        let n = transferred as usize;
        if n > 0 {
            let changes = parse_notifications(&entries[i].buf[..n], &entries[i].path);
            if !changes.is_empty() {
                if let Ok(mut guard) = index.write() {
                    for (action, path) in changes {
                        guard.apply_change(action, &path);
                    }
                }
            }
        }
        unsafe { ResetEvent(entries[i].event) };
        if !issue_read(&mut entries[i], filter) {
            break;
        }
    }

    for e in &entries {
        unsafe {
            CancelIoEx(e.dir, ptr::null_mut());
            CloseHandle(e.event);
            CloseHandle(e.dir);
        }
    }
}

fn parse_notifications(buf: &[u8], root: &str) -> Vec<(u32, String)> {
    let mut out = Vec::new();
    let mut pos = 0usize;
    while pos + 12 <= buf.len() {
        let next = u32::from_le_bytes([buf[pos], buf[pos + 1], buf[pos + 2], buf[pos + 3]]) as usize;
        let action = u32::from_le_bytes([
            buf[pos + 4],
            buf[pos + 5],
            buf[pos + 6],
            buf[pos + 7],
        ]);
        let name_len = u32::from_le_bytes([
            buf[pos + 8],
            buf[pos + 9],
            buf[pos + 10],
            buf[pos + 11],
        ]) as usize;
        let start = pos + 12;
        let end = (start + name_len).min(buf.len());
        if end > start && (end - start) % 2 == 0 {
            let units: Vec<u16> = buf[start..end]
                .chunks_exact(2)
                .map(|c| u16::from_le_bytes([c[0], c[1]]))
                .collect();
            let rel = String::from_utf16_lossy(&units);
            let full = if root.ends_with('\\') {
                format!("{}{}", root, rel)
            } else {
                format!("{}\\{}", root, rel)
            };
            out.push((action, full));
        }
        if next == 0 {
            break;
        }
        pos += next;
    }
    out
}

/// 供测试/诊断：等待索引稳定（当前线程睡眠）。
pub fn settle(ms: u64) {
    std::thread::sleep(Duration::from_millis(ms));
}
