<p align="center">
  <img src="design/hairline_icon.png" width="96" alt="Hairline" />
</p>

<h1 align="center">Hairline</h1>

<p align="center">自主索引的桌面文件搜索工具 · 不依赖 Everything 或任何外部搜索软件</p>

---

Hairline 自己建立文件索引、自己搜索，毫秒级响应。核心引擎用 Rust 写成，提供两个版本：

| | **纯 Rust 版**（v0.4.2，推荐） | Qt 版（v0.3.0） |
|---|---|---|
| 下载物 | `Hairline-Rust.exe` | `Hairline.exe` + `hairline-daemon.exe` |
| 体积 | **5.2 MB 单文件** | 38 MB |
| 运行时依赖 | **无**（静态链接，仅系统组件） | 已打包 Python + Qt |
| 界面 | Rust + egui | Qt |
| 暖启动 | ✅ 全盘约 0.23 s | ✅ |
| 管理员 MFT 直读 | ✅ 自动 | ✅ 自动 |
| 多窗口共享一份索引 | — | ✅ 常驻服务 |
| 文件变动实时监控 | —（重启刷新） | ✅ 秒级 |

**怎么选**：日常搜索用**纯 Rust 版**（轻、快、零依赖）；需要同时开多个窗口共享索引、或要文件变动实时反映，用 **Qt 版**。两版搜索内核相同，结果一致，索引缓存互通。

## 介绍

- **自主索引引擎（Rust）**：管理员模式直读 NTFS MFT，覆盖权限盲区，全盘 330 万条约 3.8 秒；普通模式自动回退目录遍历，无需管理员
- **暖启动**：索引自动缓存到本地，第二次起秒级恢复（全盘约 0.23 秒），不用重建
- **毫秒级搜索**：全量索引下，选择性关键词查询 3–5 ms，宽泛查询 30–210 ms
- **搜索能力**：关键词（空格分词＝同时包含）、在结果中二次搜索、盘符多选、文件大类/精确后缀过滤、区分大小写/匹配路径/全词/正则、按名称/大小/修改时间/路径排序、分页加载
- **文件操作**：双击打开、右键资源管理器定位、复制路径、导出 CSV（Excel 直接打开）
- **顺手交互**：Ctrl/Shift 多选、表头点击排序、列宽拖拽、系统托盘
- 工程极简界面 + 深色品牌图标（毫发细环·聚焦锁定），单文件免安装

## 使用

### 下载运行

1. 到 [最新 Releases](https://github.com/zhengchen0914/Hairline/releases/latest) 下载：
   - 纯 Rust 版：`Hairline-Rust-v*-win64.zip`（解压得 `Hairline-Rust.exe`）
   - Qt 版：`Hairline-v*-win64.zip`（含 `Hairline.exe` 与可选 `hairline-daemon.exe`）
2. 双击即用（普通模式＝遍历索引）
3. 想要更全更快：**右键 → 以管理员身份运行**（自动改用 MFT 直读）

首次运行建立索引（界面立即可用），之后走暖启动秒开。索引缓存于 `%LOCALAPPDATA%\Hairline\`，两版共用。

### 快捷键

| 键 | 作用 |
|---|---|
| Ctrl+F | 聚焦搜索框 |
| Ctrl+E | 导出当前结果为 CSV |
| F5 | 刷新查询 |
| Esc | 清除选中 |
| ↑ / ↓ | 移动选中行 |
| Enter | 打开选中项 |

### 托盘

程序运行时有托盘图标（Windows 11 可能默认收进溢出区，可拖出固定）：悬停看索引条目数与命中数，右键菜单显示窗口/退出，双击恢复窗口。

### Qt 版专属：常驻服务（多窗口共享）

把 `hairline-daemon.exe` 与 `Hairline.exe` 放同目录，设环境变量 `HL_ENGINE=daemon` 后启动：

- 索引只建一份（服务端持有），第二个窗口约 **0.06 秒**接入
- 关闭某个窗口不影响服务与其它窗口
- 所有窗口关闭后空闲 **30 分钟**自动退出（下次搜索自动拉起）
- 传输走本机命名管道，**不开放任何网络端口**

## 从源码运行

**纯 Rust 版**（需 Rust stable-msvc）：

```powershell
pwsh -File build-gui.ps1   # 静态 CRT，产出 dist\Hairline-Rust.exe
```

**Qt 版**（需 Python 3.12 + PySide6）：

```powershell
pip install PySide6-Essentials
python app.py              # HL_ENGINE=rust（默认）/ daemon / python
```

开发内幕与架构见 [`rust/README.md`](rust/README.md)。

## 说明

- 仅支持 Windows x64
- 遍历模式跳过无权限目录；MFT 模式无此限制
- 正则不支持 lookaround / 反向引用；正则模式下盘符/类型过滤自动禁用
- 少数畸形文件名（非法 UTF-16）会被跳过
- 纯 Rust 版暂不含实时监控与多窗口共享（见上表），需要请用 Qt 版
