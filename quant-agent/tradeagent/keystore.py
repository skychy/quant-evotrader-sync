# -*- coding: utf-8 -*-
"""凭据热存：在网页弹窗里填 API Key，写进 .env 并立刻生效，不用重启进程。

为什么必须有这一层
------------------
原来密钥只能手改 .env 再重启。用户要的是「交易所接入」弹窗 —— 填完点保存，
页面立刻能用。而 broker 的 `cfg.api_key` 是 property，每次读 `os.environ`，
所以只要把值写进环境变量 + 重建 broker，就完成了热更新，不需要碰 config.yaml。

三条硬约束
----------
1. **永不回显完整明文**。页面上只看得到 `ab12****cd34`，看得到长度和首尾
   就足够判断「我填的是哪把钥匙」，多一个字符都是泄漏面。
2. **写入是原子的**。先写 .env.tmp 再 os.replace，中途断电不会留下半个文件
   —— 半个 .env 意味着启动时读不到 key，症状是「昨天还好好的，今天连不上」。
3. **保留文件里的注释和其他键**。直接重写整个文件会把用户手写的注释
   （包括「提现权限别开」这种关键提醒）全抹掉。
"""
from __future__ import annotations

import os
import re
from pathlib import Path

# .env 一行一个 KEY=VALUE。允许 `export ` 前缀和引号，Windows 用户手写过
# `$env:KEY=...` 的那种不认（那是 PowerShell 语法，不是 dotenv）。
_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


def default_env_path() -> Path:
    """默认 .env 位置：项目根目录（进程 CWD）。

    run.py 启动时会读 `config.yaml 同目录/.env` 和 `./.env` 两份，
    这里统一写后者 —— 前者是部署时手工放的，不该被网页覆盖。
    """
    return Path(".env")


def mask(secret: str) -> str:
    """把密钥打码成 ab12****cd34。

    长度 <= 8 的直接全遮：短串露出首尾两位等于露出 50%。
    """
    s = str(secret or "")
    if not s:
        return ""
    if len(s) <= 8:
        return "*" * len(s)
    return f"{s[:4]}{'*' * 6}{s[-4:]}"


def read_env(path: str | Path | None = None) -> dict[str, str]:
    """读 .env 成 dict。不存在返回空 dict（不抛异常）。"""
    p = Path(path) if path else default_env_path()
    if not p.is_file():
        return {}
    out: dict[str, str] = {}
    try:
        for raw in p.read_text(encoding="utf-8").splitlines():
            m = _LINE_RE.match(raw)
            if not m:
                continue
            k, v = m.group(1), m.group(2).strip()
            if v[:1] in ('"', "'") and v[-1:] == v[:1] and len(v) >= 2:
                v = v[1:-1]
            out[k] = v
    except Exception:  # noqa: BLE001 - 读不了就当没有，不要挡住页面
        return {}
    return out


def write_env(path: str | Path | None, updates: dict[str, str]) -> Path:
    """把 updates 合并进 .env，保留注释与未涉及的键，原子落盘。

    空字符串表示**删除这一行**（用户点「清除密钥」时用），不是写一个空值：
    写 `KEY=` 会让 broker 的 `if not api_key` 判断照常生效，但 .env 里
    多一行空的看起来像「配过了」，排查时极具误导性。
    """
    p = Path(path) if path else default_env_path()
    p.parent.mkdir(parents=True, exist_ok=True)

    lines: list[str] = []
    if p.is_file():
        try:
            lines = p.read_text(encoding="utf-8").splitlines()
        except Exception:  # noqa: BLE001
            lines = []

    pending = {k: str(v) for k, v in updates.items()}
    seen: set[str] = set()
    out: list[str] = []

    for raw in lines:
        m = _LINE_RE.match(raw)
        if not m:
            out.append(raw)          # 注释行、空行原样保留
            continue
        key = m.group(1)
        if key not in pending:
            out.append(raw)
            continue
        seen.add(key)
        val = pending[key]
        if val == "":
            continue                 # 删除这一行
        out.append(f"{key}={_quote(val)}")

    # 文件里原本没有的键，追加到末尾
    for key, val in pending.items():
        if key in seen or val == "":
            continue
        out.append(f"{key}={_quote(val)}")

    text = "\n".join(out).rstrip("\n") + "\n"
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    _restrict(tmp)
    os.replace(tmp, p)
    return p


def _restrict(p: Path) -> None:
    """把文件权限收到「只有属主能读」，失败不影响主流程。

    POSIX 上 `chmod 600` 就够了。Windows 上不是 —— `os.chmod` 只能切只读位，
    实测写出来仍是 `0o666`，也就是同机任何账户都能读到 API Key。所以要额外
    调一次 icacls 把继承的 ACE 全摘掉，只留当前用户。
    """
    try:
        os.chmod(p, 0o600)
    except Exception:  # noqa: BLE001
        pass
    if os.name != "nt":
        return
    try:
        import subprocess

        user = os.environ.get("USERNAME") or ""
        if not user:
            return
        # /inheritance:r 去掉从父目录继承来的 Everyone / Users 之类，
        # /grant:r 再显式给当前用户完全控制。两步都得做：只 grant 不摘继承，
        # 原有的 Everyone 读权限还在，等于没改。
        subprocess.run(
            ["icacls", str(p), "/inheritance:r", "/grant:r", f"{user}:F"],
            capture_output=True,
            timeout=8,
            check=False,
        )
    except Exception:  # noqa: BLE001 - 权限收紧是加分项，不能因为失败就存不了 key
        pass


def _quote(v: str) -> str:
    """含空格/井号/引号的值加引号，否则原样写。

    不加引号时 `KEY=abc #备注` 会被 dotenv 解析成 `abc`，而用户以为
    自己填的是 `abc #备注` —— 这种静默截断在密钥上表现为「签名失败」，
    极难定位。
    """
    if v == "":
        return ""
    if any(ch in v for ch in (' ', '\t', '#', '"', "'")):
        return '"' + v.replace('"', '\\"') + '"'
    return v


def apply_env(updates: dict[str, str]) -> list[str]:
    """把值同步进当前进程的环境变量，返回实际变更的键。

    这是「热生效」的关键一步：broker 的 property 每次调用都读 os.environ，
    所以这里改完，下一次 `cfg.api_key` 拿到的就是新值。
    """
    changed: list[str] = []
    for k, v in updates.items():
        if v == "":
            if os.environ.pop(k, None) is not None:
                changed.append(k)
            continue
        if os.environ.get(k) != v:
            os.environ[k] = v
            changed.append(k)
    return changed


def status(path: str | Path | None, keys: list[str]) -> dict[str, dict]:
    """每个键的「配没配 / 打码值 / 来源」。

    来源分两种，对用户是有意义的区别：
      env  —— 进程环境变量里有（可能来自 .env，也可能来自 systemd/export）
      file —— 只有 .env 文件里有，但当前进程还没载入
    两者都没有 = 没配。
    """
    from_file = read_env(path)
    out: dict[str, dict] = {}
    for k in keys:
        live = os.environ.get(k) or ""
        on_disk = from_file.get(k) or ""
        val = live or on_disk
        out[k] = {
            "set": bool(val),
            "masked": mask(val),
            "length": len(val),
            "in_process": bool(live),
            "in_file": bool(on_disk),
            "source": "env" if live else ("file" if on_disk else ""),
        }
    return out
