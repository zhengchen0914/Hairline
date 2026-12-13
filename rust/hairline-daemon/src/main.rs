//! Hairline 常驻服务：一份索引，多个客户端共享。
//!
//! 传输：Windows 命名管道（字节模式 + 长度前缀帧），不监听任何 TCP 端口。
//! 协议：JSON，与 PyO3 边界的 wire format 完全一致（B 阶段不需要新格式）。
//!
//! 用法：
//!   hairline-daemon --pipe hairline-search --drives C,D,E [--mode mft|traversal]
//!   请求：{"op":"search","query":{...}} / {"op":"stats"} / {"op":"ping"} / {"op":"shutdown"}
//!   响应：{"ok":true,"data":...} 或 {"ok":false,"error":"..."}

use std::ffi::c_void;
use std::ptr;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, RwLock};

use serde::{Deserialize, Serialize};
use serde_json::Value;

use hairline_core as hl;

type Handle = *mut c_void;
type Bool = i32;
type Dword = u32;

const PIPE_ACCESS_DUPLEX: Dword = 0x0000_0003;
const PIPE_TYPE_BYTE: Dword = 0x0000_0000;
const PIPE_READMODE_BYTE: Dword = 0x0000_0000;
const PIPE_WAIT: Dword = 0x0000_0000;
const PIPE_UNLIMITED_INSTANCES: Dword = 255;
const ERROR_BROKEN_PIPE: Dword = 109;
const ERROR_PIPE_CONNECTED: Dword = 535;
const INVALID_HANDLE_VALUE: Handle = -1isize as Handle;

#[link(name = "kernel32")]
extern "system" {
    fn CreateNamedPipeW(
        name: *const u16,
        open_mode: Dword,
        pipe_mode: Dword,
        max_instances: Dword,
        out_buf: Dword,
        in_buf: Dword,
        timeout: Dword,
        security: *mut c_void,
    ) -> Handle;
    fn ConnectNamedPipe(pipe: Handle, overlapped: *mut c_void) -> Bool;
    fn DisconnectNamedPipe(pipe: Handle) -> Bool;
    fn ReadFile(h: Handle, buf: *mut u8, to_read: Dword, read: *mut Dword, ov: *mut c_void)
        -> Bool;
    fn WriteFile(h: Handle, buf: *const u8, to_write: Dword, written: *mut Dword, ov: *mut c_void)
        -> Bool;
    fn FlushFileBuffers(h: Handle) -> Bool;
    fn CloseHandle(h: Handle) -> Bool;
    fn GetLastError() -> Dword;
}

fn wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

#[derive(Debug, Deserialize)]
struct Request {
    op: String,
    #[serde(default)]
    query: Option<Value>,
}

#[derive(Debug, Serialize)]
struct Response<T: Serialize> {
    ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    data: Option<T>,
    #[serde(skip_serializing_if = "Option::is_none")]
    error: Option<String>,
}

impl<T: Serialize> Response<T> {
    fn ok(data: T) -> Self {
        Response { ok: true, data: Some(data), error: None }
    }
    fn err(msg: String) -> Self {
        Response { ok: false, data: None, error: Some(msg) }
    }
}

struct Shared {
    index: Arc<RwLock<hl::Index>>,
    shutdown: AtomicBool,
    served: AtomicU64,
}

fn main() {
    let mut pipe_name = "hairline-search".to_string();
    let mut drives: Vec<char> = hl::ready_drives();
    let mut mode = if hl::is_admin() { "mft" } else { "traversal" }.to_string();

    let args: Vec<String> = std::env::args().skip(1).collect();
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--pipe" => {
                if i + 1 < args.len() {
                    pipe_name = args[i + 1].clone();
                }
                i += 2;
            }
            "--drives" => {
                if i + 1 < args.len() {
                    drives = args[i + 1]
                        .split(',')
                        .filter_map(|s| s.trim().chars().next())
                        .map(|c| c.to_ascii_uppercase())
                        .collect();
                }
                i += 2;
            }
            "--mode" => {
                if i + 1 < args.len() {
                    mode = args[i + 1].clone();
                }
                i += 2;
            }
            _ => i += 1,
        }
    }

    eprintln!("[daemon] pipe={} drives={:?} mode={}", pipe_name, drives, mode);

    // 建索引（失败直接退出：客户端会读不到 pipe 并回退进程内内核）
    let mut index = if mode == "mft" {
        match hl::scan_mft(&drives, |m| eprintln!("[daemon] {}", m)) {
            Ok(idx) => idx,
            Err(e) => {
                eprintln!("[daemon] MFT 失败（{}），回退遍历", e);
                match hl::scan_traversal(
                    &drives.iter().map(|d| format!("{}:\\", d)).collect::<Vec<_>>(),
                    |m| eprintln!("[daemon] {}", m),
                ) {
                    Ok(idx) => idx,
                    Err(e2) => {
                        eprintln!("[daemon] 遍历也失败: {}", e2);
                        std::process::exit(2);
                    }
                }
            }
        }
    } else {
        match hl::scan_traversal(
            &drives.iter().map(|d| format!("{}:\\", d)).collect::<Vec<_>>(),
            |m| eprintln!("[daemon] {}", m),
        ) {
            Ok(idx) => idx,
            Err(e) => {
                eprintln!("[daemon] 遍历失败: {}", e);
                std::process::exit(2);
            }
        }
    };

    eprintln!(
        "[daemon] 索引就绪 {} 条（{} MB, {} 秒）",
        index.len(),
        index.stats().total_bytes / 1048576,
        index.mode
    );

    let shared = Arc::new(Shared {
        index: Arc::new(RwLock::new(index)),
        shutdown: AtomicBool::new(false),
        served: AtomicU64::new(0),
    });

    // 监控
    {
        let idx = Arc::clone(&shared.index);
        let roots = idx.read().map(|g| g.roots.clone()).unwrap_or_default();
        let _w = hl::start_watch(idx, roots);
        // watcher 随进程存活；这里泄漏是有意的（daemon 生命周期 = 进程生命周期）
        std::mem::forget(_w);
    }

    // 4 个管道实例并发服务
    let mut threads = Vec::new();
    let full_name = format!("\\\\.\\pipe\\{}", pipe_name);
    for _ in 0..4 {
        let name = full_name.clone();
        let shared = Arc::clone(&shared);
        threads.push(std::thread::spawn(move || loop {
            if shared.shutdown.load(Ordering::SeqCst) {
                break;
            }
            if !serve_once(&name, &shared) {
                break;
            }
        }));
    }
    eprintln!("[daemon] 就绪，等待客户端连接 {}", full_name);

    for t in threads {
        let _ = t.join();
    }
    eprintln!("[daemon] 退出，累计服务 {} 次请求", shared.served.load(Ordering::SeqCst));
}

/// 建立一次连接并服务直到客户端断开。返回 false 表示应停止服务。
fn serve_once(name: &str, shared: &Arc<Shared>) -> bool {
    let wname = wide(name);
    let pipe = unsafe {
        CreateNamedPipeW(
            wname.as_ptr(),
            PIPE_ACCESS_DUPLEX,
            PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT,
            PIPE_UNLIMITED_INSTANCES,
            1024 * 1024,
            1024 * 1024,
            0,
            ptr::null_mut(),
        )
    };
    if pipe == INVALID_HANDLE_VALUE || pipe.is_null() {
        eprintln!("[daemon] CreateNamedPipeW 失败: {}", unsafe { GetLastError() });
        return false;
    }

    let connected = unsafe { ConnectNamedPipe(pipe, ptr::null_mut()) };
    if connected == 0 {
        let err = unsafe { GetLastError() };
        if err != ERROR_PIPE_CONNECTED {
            unsafe { CloseHandle(pipe) };
            return !shared.shutdown.load(Ordering::SeqCst);
        }
    }

    loop {
        let req = match read_frame(pipe) {
            Some(v) => v,
            None => break,
        };
        shared.served.fetch_add(1, Ordering::SeqCst);
        let resp = handle(&req, shared);
        if write_frame(pipe, &resp).is_none() {
            break;
        }
        if shared.shutdown.load(Ordering::SeqCst) {
            break;
        }
    }

    unsafe {
        FlushFileBuffers(pipe);
        DisconnectNamedPipe(pipe);
        CloseHandle(pipe);
    }
    !shared.shutdown.load(Ordering::SeqCst)
}

fn handle(raw: &[u8], shared: &Arc<Shared>) -> Vec<u8> {
    let req: Request = match serde_json::from_slice(raw) {
        Ok(r) => r,
        Err(e) => {
            return serde_json::to_vec(&Response::<Value>::err(format!("请求解析失败: {}", e)))
                .unwrap_or_default()
        }
    };
    match req.op.as_str() {
        "ping" => serde_json::to_vec(&Response::ok(
            serde_json::json!({ "pid": std::process::id(), "version": env!("CARGO_PKG_VERSION") }),
        ))
        .unwrap_or_default(),
        "stats" => {
            let g = match shared.index.read() {
                Ok(g) => g,
                Err(_) => {
                    return serde_json::to_vec(&Response::<Value>::err("索引锁中毒".into()))
                        .unwrap_or_default()
                }
            };
            serde_json::to_vec(&Response::ok(g.stats())).unwrap_or_default()
        }
        "search" => {
            let qv = match req.query {
                Some(v) => v,
                None => {
                    return serde_json::to_vec(&Response::<Value>::err("缺少 query".into()))
                        .unwrap_or_default()
                }
            };
            let q: hl::Query = match serde_json::from_value(qv) {
                Ok(q) => q,
                Err(e) => {
                    return serde_json::to_vec(&Response::<Value>::err(format!("query 无效: {}", e)))
                        .unwrap_or_default()
                }
            };
            let g = match shared.index.read() {
                Ok(g) => g,
                Err(_) => {
                    return serde_json::to_vec(&Response::<Value>::err("索引锁中毒".into()))
                        .unwrap_or_default()
                }
            };
            match g.search(&q) {
                Ok(r) => serde_json::to_vec(&Response::ok(r)).unwrap_or_default(),
                Err(e) => {
                    serde_json::to_vec(&Response::<Value>::err(e)).unwrap_or_default()
                }
            }
        }
        "shutdown" => {
            shared.shutdown.store(true, Ordering::SeqCst);
            serde_json::to_vec(&Response::ok(serde_json::json!({ "bye": true })))
                .unwrap_or_default()
        }
        other => serde_json::to_vec(&Response::<Value>::err(format!("未知 op: {}", other)))
            .unwrap_or_default(),
    }
}

fn read_exact(pipe: Handle, buf: &mut [u8]) -> bool {
    let mut got = 0usize;
    while got < buf.len() {
        let mut read: Dword = 0;
        let ok = unsafe {
            ReadFile(
                pipe,
                buf[got..].as_mut_ptr(),
                (buf.len() - got) as Dword,
                &mut read,
                ptr::null_mut(),
            )
        };
        if ok == 0 || read == 0 {
            let _ = ERROR_BROKEN_PIPE;
            return false;
        }
        got += read as usize;
    }
    true
}

fn read_frame(pipe: Handle) -> Option<Vec<u8>> {
    let mut hdr = [0u8; 4];
    if !read_exact(pipe, &mut hdr) {
        return None;
    }
    let len = u32::from_le_bytes(hdr) as usize;
    if len == 0 || len > 64 * 1024 * 1024 {
        return None;
    }
    let mut body = vec![0u8; len];
    if !read_exact(pipe, &mut body) {
        return None;
    }
    Some(body)
}

fn write_frame(pipe: Handle, payload: &[u8]) -> Option<()> {
    let mut frame = Vec::with_capacity(4 + payload.len());
    frame.extend_from_slice(&(payload.len() as u32).to_le_bytes());
    frame.extend_from_slice(payload);
    let mut written = 0usize;
    while written < frame.len() {
        let mut n: Dword = 0;
        let ok = unsafe {
            WriteFile(
                pipe,
                frame[written..].as_ptr(),
                (frame.len() - written) as Dword,
                &mut n,
                ptr::null_mut(),
            )
        };
        if ok == 0 || n == 0 {
            return None;
        }
        written += n as usize;
    }
    Some(())
}
