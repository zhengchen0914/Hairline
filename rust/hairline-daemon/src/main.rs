//! Hairline 常驻服务：一份索引，多个客户端共享。
//!
//! 传输：Windows 命名管道（字节模式 + u32 长度前缀帧），不监听任何 TCP 端口。
//! 协议：JSON，与 PyO3 边界的 wire format 完全一致（B 阶段不需要新格式）。
//!
//! 用法：
//!   hairline-daemon --pipe hairline-search --drives C,D,E \
//!                   [--mode mft|traversal] [--idle-exit 秒数，0=不退出]
//!   请求：{"op":"search","query":{...}} / {"op":"stats"} / {"op":"ping"} / {"op":"shutdown"}
//!   响应：{"ok":true,"data":...} 或 {"ok":false,"error":"..."}
//!
//! 生命周期：所有客户端断开后，若空闲超过 --idle-exit 秒则自动退出
//! （客户端按需再拉起，不影响体验；默认 1800 秒）。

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
const PIPE_INSTANCES: usize = 4;
const DEFAULT_IDLE_EXIT_SECS: u64 = 1800;
const IDLE_CHECK_INTERVAL_MS: u64 = 5000;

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

fn now_ms() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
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
    /// 最近一次活动（UNIX 毫秒）：建索引完成 / 建立连接 / 处理请求
    last_activity_ms: AtomicU64,
    /// 当前连接数（GUI 保持连接时不会空闲退出）
    active: AtomicU64,
    /// 空闲多少秒后退出；0 = 永不退出
    idle_exit_secs: u64,
}

impl Shared {
    fn touch(&self) {
        self.last_activity_ms.store(now_ms(), Ordering::SeqCst);
    }

    fn idle_secs(&self) -> u64 {
        let last = self.last_activity_ms.load(Ordering::SeqCst);
        if last == 0 {
            return 0;
        }
        now_ms().saturating_sub(last) / 1000
    }
}

fn main() {
    let mut pipe_name = "hairline-search".to_string();
    let mut drives: Vec<char> = hl::ready_drives();
    let mut mode = if hl::is_admin() { "mft" } else { "traversal" }.to_string();
    let mut idle_exit_secs = std::env::var("HAIRLINE_IDLE_EXIT")
        .ok()
        .and_then(|s| s.parse::<u64>().ok())
        .unwrap_or(DEFAULT_IDLE_EXIT_SECS);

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
            "--idle-exit" => {
                if i + 1 < args.len() {
                    idle_exit_secs = args[i + 1].parse().unwrap_or(DEFAULT_IDLE_EXIT_SECS);
                }
                i += 2;
            }
            _ => i += 1,
        }
    }

    eprintln!(
        "[daemon] pipe={} drives={:?} mode={} idle_exit={}s",
        pipe_name, drives, mode, idle_exit_secs
    );

    let index = if mode == "mft" {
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

    let stats = index.stats();
    eprintln!(
        "[daemon] 索引就绪 {} 条（{} MB, mode={}）",
        index.len(),
        stats.total_bytes / 1048576,
        index.mode
    );

    let shared = Arc::new(Shared {
        index: Arc::new(RwLock::new(index)),
        shutdown: AtomicBool::new(false),
        served: AtomicU64::new(0),
        last_activity_ms: AtomicU64::new(now_ms()),
        active: AtomicU64::new(0),
        idle_exit_secs,
    });

    // 监控（随进程存活）
    {
        let idx = Arc::clone(&shared.index);
        let roots = idx.read().map(|g| g.roots.clone()).unwrap_or_default();
        let w = hl::start_watch(idx, roots);
        std::mem::forget(w);
    }

    // 空闲退出监视
    if idle_exit_secs > 0 {
        let shared = Arc::clone(&shared);
        std::thread::spawn(move || loop {
            std::thread::sleep(std::time::Duration::from_millis(IDLE_CHECK_INTERVAL_MS));
            if shared.shutdown.load(Ordering::SeqCst) {
                return;
            }
            let idle = shared.idle_secs();
            let active = shared.active.load(Ordering::SeqCst);
            if active == 0 && idle >= shared.idle_exit_secs {
                eprintln!("[daemon] 空闲 {} 秒（无客户端），自动退出", idle);
                std::process::exit(0);
            }
        });
    }

    // 多个管道实例并发服务
    let full_name = format!("\\\\.\\pipe\\{}", pipe_name);
    let mut threads = Vec::new();
    for _ in 0..PIPE_INSTANCES {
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
    eprintln!(
        "[daemon] 退出，累计服务 {} 次请求",
        shared.served.load(Ordering::SeqCst)
    );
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

    shared.active.fetch_add(1, Ordering::SeqCst);
    shared.touch();

    loop {
        let req = match read_frame(pipe) {
            Some(v) => v,
            None => break,
        };
        shared.served.fetch_add(1, Ordering::SeqCst);
        shared.touch();
        let resp = handle(&req, shared);
        if write_frame(pipe, &resp).is_none() {
            break;
        }
        if shared.shutdown.load(Ordering::SeqCst) {
            break;
        }
    }

    shared.active.fetch_sub(1, Ordering::SeqCst);
    shared.touch();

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
        "ping" => serde_json::to_vec(&Response::ok(serde_json::json!({
            "pid": std::process::id(),
            "version": env!("CARGO_PKG_VERSION"),
            "active": shared.active.load(Ordering::SeqCst),
            "idle_secs": shared.idle_secs(),
            "idle_exit_secs": shared.idle_exit_secs,
            "served": shared.served.load(Ordering::SeqCst),
        })))
        .unwrap_or_default(),
        "stats" => {
            let g = match shared.index.read() {
                Ok(g) => g,
                Err(_) => {
                    return serde_json::to_vec(&Response::<Value>::err("索引锁中毒".into()))
                        .unwrap_or_default()
                }
            };
            let mut v = match serde_json::to_value(g.stats()) {
                Ok(v) => v,
                Err(e) => {
                    return serde_json::to_vec(&Response::<Value>::err(e.to_string()))
                        .unwrap_or_default()
                }
            };
            if let Some(obj) = v.as_object_mut() {
                obj.insert("pid".into(), serde_json::json!(std::process::id()));
                obj.insert("active".into(), serde_json::json!(shared.active.load(Ordering::SeqCst)));
                obj.insert("idle_secs".into(), serde_json::json!(shared.idle_secs()));
                obj.insert(
                    "idle_exit_secs".into(),
                    serde_json::json!(shared.idle_exit_secs),
                );
            }
            serde_json::to_vec(&Response::ok(v)).unwrap_or_default()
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
                Err(e) => serde_json::to_vec(&Response::<Value>::err(e)).unwrap_or_default(),
            }
        }
        "shutdown" => {
            shared.shutdown.store(true, Ordering::SeqCst);
            serde_json::to_vec(&Response::ok(serde_json::json!({ "bye": true }))).unwrap_or_default()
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
