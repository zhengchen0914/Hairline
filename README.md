# Sift — 自主索引的桌面文件搜索

**独立项目**：与 Mio / Everything 无任何代码或运行依赖。索引完全自主建立。
（工作名 Sift，可改。）

## 原理路线（Everything 的核心思想，自主实现）

| 阶段 | 内容 | 状态 |
|---|---|---|
| 1 | 无管理员回退：`os.scandir` 遍历建内存索引（父引用存储、路径按需重建） | ✅ 本轮 |
| 2 | NTFS MFT 直读（`FSCTL_GET_NTFS_VOLUME_DATA` + `$MFT` 数据 runs）秒级建索引；USN 日志（`FSCTL_READ_USN_JOURNAL`）增量更新；需管理员 | 路线 |
| 3 | `ReadDirectoryChangesW` 变更监控（无管理员路径实时性）；索引持久化 warm start | 路线 |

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
