# Hairline Rust 内核（A 阶段）

替代原 Python 索引/搜索内核。**PySide6 界面不动**，通过 PyO3 扩展接入。

## 为什么这样分层（为 B/C 阶段预留）

```
hairline-core   ← 纯 Rust，零 Python 依赖（索引结构 / MFT 解析 / 搜索 / 监控 / 持久化）
     ↑
hairline-py     ← 唯一职责：类型转换（PyO3）
     ↑
Python 界面      ← A 阶段：PySide6 进程内调用
                   B 阶段：换成 IPC 客户端（core 变成常驻服务）
                   C 阶段：Rust GUI 直接调 core
```

三条纪律（违反任一，B/C 阶段就要返工）：

1. **core 里不许出现 pyo3 类型**。绑定层只做转换，不含任何搜索/索引逻辑。
2. **边界类型即协议**：`Query` / `SearchResult` / `Hit` 是普通 serde 结构，
   目前以 JSON 字符串过边界（`search_json`），B 阶段这条 wire format 直接变成 IPC 体。
3. **状态收进单一 owner**：对外只有 `&Index` / `&mut Index`；并发由调用方用 RwLock 包，
   B 阶段的多客户端无需重构内核。

## 构建

```powershell
$env:PYO3_PYTHON = "<你的 python.exe>"      # 必须指定，否则会误用系统里其它 Python
cd rust
cargo build --release
Copy-Item .\target\release\hairline_core.dll ..\hairline_core.pyd -Force
```

（`build.ps1` 封装了这套流程。）

## 内存布局（省内存的关键）

- 名字与「ASCII 小写名字」各一份连续 blob，**共享同一份 offset/length 表**
  （小写化只改 ASCII 字节，保证长度不变）
- 路径不落库：需要时沿父链重建到可复用缓冲区（带深度/边界保护，损坏索引也不会失控）
- 后缀/盘符用惰性倒排（首次过滤查询时构建）

实测 329 万条目：索引 **224 MB**，load **0.09s**，选择性搜索 **3–5 ms**。

## 扫描器（已搬进 Rust）

| 模式 | Python | Rust | 说明 |
|---|---|---|---|
| MFT 直读（C 盘，229 万条） | 12.99 s | **3.39 s**（3.8×） | 分块读取 + 8 线程解析 + 批量灌入 |
| 目录遍历（E 盘，60 万条） | 1.53 s | **1.15 s** | Python 版已用多进程，Rust 目前单线程 |

**同一份数据不再经 Python 往返**：`Index.scan_mft()` / `scan_traversal()` 在 Rust 内建好索引，
调用期间释放 GIL（`py.allow_threads`），可传进度回调。

### MFT 路径正确性（比 Python 版更准）

全集比对（C 盘）：

| 项 | 结果 |
|---|---|
| 仅 Rust 有的路径 | 35,828 条，抽样 **199/200 ~ 500/500 真实存在** |
| 仅 Python 有的路径 | 10,275 条，抽样 **0/200 存在**（全是假路径） |

根因：Python 版按 `$` 前缀跳过名字，把 `$RECYCLE.BIN`、`$WinREAgent` 这类**合法目录**也跳了，
其子项因父记录缺失被回退挂到根目录 → 造出 `C:\msdt.exe` 之类不存在的路径。
Rust 版只跳过 `rec_no < 16` 的真正元文件，不再按名字前缀过滤。

## 监控与界面接线（A 阶段收口）

- **监控已搬进 Rust**：`ReadDirectoryChangesW` + overlapped I/O，
  `Index.start_watch()` / `stop_watch()`；索引放在 `Arc<RwLock<Index>>` 后面
  （正好是 B 阶段多客户端要的形状），监控线程与查询线程共用同一份。
  路径解析**不建全路径字典**（330 万条要 500 MB+），改用
  `find_by_path`：借名字 blob 定位候选再逐候选重建比对。
- **界面已接上**：`HL_ENGINE=rust`（默认）/`python`（旧内核回退）；
  Rust 不可用时自动回退。`rust_backend.py` 把 Rust 内核包装成与
  `NativeIndex` 相同的接口，GUI 代码不需要区分后端。

| 端到端实测（E 盘 60 万条） | 结果 |
|---|---|
| 冷启动到可用 | **1.3 s** |
| 暖启动 | **0.1 s** |
| UI 查询 / 计数一致 / 监控启动 / 落盘 | 全 PASS |

## B 阶段：常驻服务（一份索引，多客户端共享）

```
hairline-daemon.exe  ← 进程外服务：持索引 + 监控，命名管道对外
      ↑ 长度前缀 JSON 帧（与 PyO3 边界同一套 wire format）
Python 客户端 / GUI  ← HL_ENGINE=daemon
```

- **传输**：Windows 命名管道（字节模式 + u32 长度前缀），**不监听任何 TCP 端口**，
  不会触发防火墙提示。
- **并发**：4 个管道实例并行服务；索引在 `Arc<RwLock<Index>>` 后面（A 阶段就是这么设计的，
  B 阶段零重构）。
- **协议**：`{"op":"search","query":{...}}` / `stats` / `ping` / `shutdown`；
  响应 `{"ok":true,"data":...}`。搜索请求体与响应体正是 A 阶段的 `Query` / `SearchResult`。
- **客户端**：[hairline_client.py](../hairline_client.py) 自动拉起守护进程并等待就绪；
  连接断开会自动重连一次。

实测（E 盘 60 万条）：

| 项 | 结果 |
|---|---|
| 守护进程建索引 | 0.8 s |
| 查询往返（含 IPC） | **0.8 ms** |
| 第二个客户端接入 | **0.06 s**（同一份索引） |
| 关闭一个客户端 | 服务与其它客户端不受影响 |
| 新建文件 | 服务端监控捕获，所有客户端可见 |

三种后端由 `HL_ENGINE` 选择：`daemon`（共享）/ `rust`（进程内，默认）/ `python`（旧内核）。

### 生命周期与状态

- **空闲退出**：所有客户端断开后，空闲超过 `--idle-exit` 秒（默认 1800，`0` 关闭）
  服务自动退出；客户端按需再拉起。注意 `active` 连接计数决定是否算空闲——
  只要 GUI 连着就不会退出。
- **状态可观测**：`ping` / `stats` 返回 `pid` / `active` / `idle_secs` / `idle_exit_secs` / `served`，
  界面托盘据此显示"常驻服务（MFT）· 603,376 条 · 连接 2 · 空闲 3s"。
- **托盘控制**：重启服务 / 退出服务均在后台线程执行，不阻塞界面；
  客户端连接读写加锁（`RLock`），避免托盘操作与查询并发踩踏。

## 已知差异 / 限制

- **畸形文件名**：`\udcXX` 孤立代理字符（NTFS 中的非法 UTF-16 名）无法用 UTF-8 表示，
  灌入时跳过并计数（全盘实测 329 万条中 1 条）。Python 版用 surrogateescape 能显示它们。
- **大小写折叠**：core 用 ASCII-only 小写（保证 blob 长度不变），
  非 ASCII 的大小写折叠不生效（中文等无大小写，不受影响）。
- **正则**：用 Rust `regex` crate，不支持 lookaround / 反向引用。
  复杂正则需回退 Python 引擎（尚未接线）。
- 首次后缀过滤查询要建倒排（全盘约 0.2–0.5 s，一次性）。

## 验证

| 测试 | 内容 |
|---|---|
| `test_rust_parity.py` | 与 Python 内核逐条对齐（14 类查询），`--all` 跑全盘 |
| `test_rust_persist.py` | save/load 往返 + 新进程独立内存测量 |
| `test_rust_scan.py` | 扫描器对比（遍历默认 / `--mft` 需管理员，全集比对 + 存在性裁决） |

全盘（3,292,407 条目）14/14 查询结果与 Python 完全一致；MFT 扫描 3.8× 且路径更完整。

## 待办（A 阶段剩余）

- [ ] 遍历扫器多线程化（当前单线程 1.15 s，Python 多进程 1.53 s，还有余量）
- [ ] 监控（RDW）搬进 Rust 并暴露增量接口
- [ ] 界面上线开关：`HL_ENGINE=rust` 走新内核，保留 Python 回退
