# Hairline — 自主索引的桌面文件搜索

**独立项目**：与 Mio / Everything 无任何代码或运行依赖。索引完全自主建立。
名字 Hairline = 毫发级精度：再细再藏的文件也找得到。

## 原理路线（Everything 的核心思想，自主实现）

| 阶段 | 内容 | 状态 |
|---|---|---|
| 1 | 无管理员回退：`os.scandir` 遍历建内存索引（父引用存储、路径按需重建） | ✅ |
| 2 | NTFS MFT 直读（`FSCTL_GET_NTFS_VOLUME_DATA` + `$MFT` 数据 runs）秒级建索引 | ✅ 实测 C 盘 229 万条目 / 19.3s |
| 2b | USN 日志增量（`FSCTL_READ_USN_JOURNAL`） | ⚠️ 本机环境受阻（见下），改由阶段 3 监控覆盖 |
| 3 | `ReadDirectoryChangesW` 变更监控（两种模式通用、无需管理员）；索引持久化 warm start | ✅ 实测 |

### 阶段 3 实测

- 监控：fixture 内 新建/修改/改名/删除/新目录子树/目录删除子树 6 项全过（事件 O(1) 定位：全路径→下标映射）
- 持久化：自定义二进制 SFTX v1（names blob + 定长数组），save/load/损坏回退/TTL 全过
- 暖启动端到端：首启 E 盘 601,831 条目 → 关闭保存 → 二启 **0.2s** 加载（TTL 10 分钟，roots 不符自动回退重建）
- 测试清单：`test_engine.py` / `test_mft.py`（合成+提权实卷）/ `test_watcher.py` / `test_persist.py` / `test_warmstart.py` / `SIFT_SELFTEST=1 app.py`

### MFT 实现要点（踩坑实录）

- 硬链接：一条 MFT 记录多个 `$FILE_NAME`；**Win11 24H2 的 System32 硬链接名存放在
  POSIX 命名空间(ns=0)**，只取 Win32 名会丢链接；按 (父,名) 去重后全展开
- MFT 槽序不保证父记录先于子记录 → 两-pass：先存父记录号，扫完统一映射
- 非 resident `$DATA` 的 runs 合计是 cluster 数，需乘 BytesPerCluster
- ctypes marshalling：`GetCurrentProcess` 伪句柄必须 restype=HANDLE；
  错误码用 `WinDLL(use_last_error=True)` + `ctypes.WinError` 保留 winerror
- USN 需启用 SeManageVolumePrivilege（已实现 enable_volume_privileges）

### USN 环境受阻记录

本机（Win11 24H2）提权后 `FSCTL_QUERY_USN_JOURNAL`/`READ_USN_JOURNAL` 均返回
ERROR_INVALID_FUNCTION(1)；已排除：句柄 share/flags/access 矩阵、输入缓冲、V0/V2 输出结构、
FSCTL 编码暴破(0x900B0–0x900BF)、特权启用；同进程内 `fsutil usn queryjournal` 成功
（journal 存在，最大记录版本 4）。原因未明，增量监控改走 ReadDirectoryChangesW。

参考（原理学习，非代码依赖）：
- [nfi.py — NTFS MFT 解析的 Python 实现](https://gist.github.com/UserUnknownFactor/465182a34594090246bda1f2e4a4724f)
- [ultrasearch — MFT 枚举 + 全文索引的 Rust 架构](https://github.com/Dicklesworthstone/ultrasearch)
- [FSearch — Linux 下的同类开源实现](https://github.com/cboxdoerfer/fsearch)
- [FSCTL_GET_NTFS_VOLUME_DATA](https://learn.microsoft.com/en-us/windows/win32/api/winioctl/ni-winioctl-fsctl_get_ntfs_volume_data) /
  [FSCTL_READ_USN_JOURNAL](https://learn.microsoft.com/en-us/windows/win32/api/winioctl/ni-winioctl-fsctl_read_usn_journal)

## 运行

```powershell
pip install PySide6-Essentials
python app.py                 # 全盘点索引（首次几十秒），之后即时搜索
python test_engine.py         # fixture 自测（完全独立，不借助外部搜索软件）
SIFT_SELFTEST=1 python app.py # GUI 离屏自检
python bump.py [patch|minor|major]   # 自动版本号：更新 version.py + 提交 + 打 tag
```

环境变量：`SIFT_SCAN_DRIVES=E,D` 限定盘；`SIFT_SCAN_ROOTS=路径;路径` 限定根（测试/文件夹索引用）。

## 功能（v0.0.1）

- 关键词搜索（空格分词 = AND）、结果内二次搜索、盘符多选 chip、大类/精确后缀过滤
- 区分大小写 / 匹配路径 / 全词 / 正则；表头排序（名称/大小/修改时间/路径）；分页加载
- 右键打开 / 资源管理器定位 / 复制路径 / 导出 CSV；Ctrl+F、F5、双击打开
- 设计语言：工程极简（单强调蓝 #2F5FE3 + 中性阶、8pt 栅格、两种圆角）

## 已知限制（v0.0.1）

- 遍历索引受 ACL 限制：无权限目录跳过（MFT 路径实现后消除）
- 不穿越符号链接/联结（防环）
- 索引在内存，重启重建；无实时变更监控（阶段 3）
- 搜索为线性扫描（60 万条目约 0.1–0.5s）；MFT + 倒排/三元组优化在路线中

## 结构

```
engine.py       自主索引引擎（存储/扫描/搜索）
app.py          PySide6 GUI + 搜索工作线程
test_engine.py  fixture 自测
```
