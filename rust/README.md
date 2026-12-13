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

全盘（3,292,407 条目）14/14 查询结果与 Python 完全一致。

## 待办（A 阶段剩余）

- [ ] 扫描器搬进 Rust（当前仍由 Python 扫描后灌入，冷启动仍受 Python 限制）
- [ ] MFT 直读搬进 Rust（预期 13.1 s → 4–6 s）
- [ ] 监控（RDW）搬进 Rust 并暴露增量接口
- [ ] 界面上线开关：`HL_ENGINE=rust` 走新内核，保留 Python 回退
