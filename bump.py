"""bump.py — 自动版本号：更新 version.py → 提交 → 打 annotated tag。

用法：
    python bump.py            # 无 tag 时初始 v0.1.0；否则 patch +1
    python bump.py minor      # 功能版本
    python bump.py major      #  breaking 版本
    python bump.py patch -m "说明"   # 自定义 tag/commit 说明

规则：语义化版本；tag 形如 v0.1.0；取最大 tag 递增（非最新提交）。
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def git(*args) -> str:
    out = subprocess.run(["git", *args], cwd=ROOT, capture_output=True,
                         text=True, check=True).stdout
    return (out or "").strip()


def main() -> int:
    kind = "patch"
    message = ""
    args = sys.argv[1:]
    if args and args[0] in ("patch", "minor", "major"):
        kind = args.pop(0)
    if "-m" in args:
        i = args.index("-m")
        message = args[i + 1] if i + 1 < len(args) else ""

    tags = [t for t in git("tag", "-l", "v*").splitlines()
            if re.fullmatch(r"v\d+\.\d+\.\d+", t)]
    if not tags:
        new = "0.1.0"
    else:
        latest = max(tags, key=lambda t: tuple(int(x) for x in t[1:].split(".")))
        a, b, c = (int(x) for x in latest[1:].split("."))
        if kind == "major":
            a, b, c = a + 1, 0, 0
        elif kind == "minor":
            a, b, c = a, b + 1, 0
        else:
            c += 1
        new = f"{a}.{b}.{c}"

    (ROOT / "version.py").write_text(f'__version__ = "{new}"\n', encoding="utf-8")
    vi = ROOT / "design" / "version_info.txt"
    if vi.exists():
        t = vi.read_text(encoding="utf-8")
        tup = ", ".join(new.split(".") + ["0"])
        t = re.sub(r"filevers=\([\d, ]+\)", f"filevers=({tup})", t)
        t = re.sub(r"prodvers=\([\d, ]+\)", f"prodvers=({tup})", t)
        t = re.sub(r"u'FileVersion', u'[\d.]+'", f"u'FileVersion', u'{new}.0'", t)
        t = re.sub(r"u'ProductVersion', u'[\d.]+'", f"u'ProductVersion', u'{new}.0'", t)
        vi.write_text(t, encoding="utf-8")
    rd = ROOT / "README.md"
    if rd.exists():
        t = rd.read_text(encoding="utf-8")
        # README 里下载链接统一走 releases/latest，不含版本号；
        # 若历史文本里仍有 vX.Y.Z 直链则一并更新（兼容旧文本）。
        t = re.sub(r"(releases/download/)v\d+\.\d+\.\d+(/Hairline)", rf"\g<1>v{new}\g<2>", t)
        t = re.sub(r"(直链 )v\d+\.\d+\.\d+", rf"\g<1>v{new}", t)
        rd.write_text(t, encoding="utf-8")
    git("add", "-A")
    subj = message or f"Hairline v{new}"
    # 无改动时 commit 会报错，忽略；tag 已存在则跳过
    try:
        git("commit", "-m", subj)
    except subprocess.CalledProcessError:
        pass
    existing = git("tag", "-l", f"v{new}")
    if not existing:
        git("tag", "-a", f"v{new}", "-m", subj)
    print(f"v{new} committed & tagged ({kind})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
