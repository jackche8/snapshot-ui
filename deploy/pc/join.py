#!/usr/bin/env python3
"""把这台电脑加入 PVE 上的保险库。由保险库页面的「添加电脑」生成，在电脑上运行一次：

    curl -fsS '<页面地址>/j/<加入码>/install.py' -o /tmp/vault-join.py \
      && echo '<SHA-256>  /tmp/vault-join.py' | sha256sum -c - && sudo python3 /tmp/vault-join.py

它做的事（每一步先看是否已经做过，做过就跳过，所以可以重复运行）：
  1. 检测这台电脑有没有 ZFS；
  2. 有 ZFS：安装本机快照 zfs-autosnap 和它的定时器；没有 ZFS：只加入保险库；
  3. 先在临时目录里以 zfsbackup 身份、读着将要写入的配置试运行新的 zfs-vault-agent，能用才写配置、
     安装它和找回命令 code-vault-restore；试运行失败就停下，配置、程序和安装清单都不动，
     这一次为试运行新建的 zfsbackup 账号也删掉；
  4. 把本机 SSH 主机公钥报给页面，等你在页面上核对指纹；
  5. 写入两行只读授权：同步容器只能用 rrsync -ro 读备份根目录、只能调用 zfs-vault-agent，
     并且只接受来自同步容器 IP 的连接。只改它自己写过的那一行（记在安装清单里）；
     你手写的行一概不动，已经有等价的手写授权就不再写；同一把公钥、写法不等价时停下说明。

它不会：改 sshd 的全局设置、打开 root 密码登录、安装软件包、删除任何文件或快照。
卸载：sudo python3 /usr/local/lib/snapshot-ui/vault-uninstall.py
"""

from __future__ import annotations

import base64
import glob
import hashlib
import io
import ipaddress
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from typing import Any

PARAMS = None  # @PARAMS@

# 仅测试用：把所有路径放到一个临时目录下，系统命令只记录不执行
PREFIX = os.environ.get("CODE_VAULT_JOIN_PREFIX", "")
MARK = "# snapshot-ui:code-vault"
SBIN = "/usr/local/sbin"
LIB = "/usr/local/lib/snapshot-ui"
CONFIG = "/etc/zfs-autosnap/config.json"
MANAGED = "/etc/zfs-autosnap/vault-managed.json"
MANIFEST = "/var/lib/zfs-autosnap/join-manifest.json"
REQUEST = "/var/lib/zfs-autosnap/vault-request/request"
RRSYNC = "/usr/bin/rrsync"
POLKIT = "/usr/share/polkit-1/actions/org.ppbox.zfs-autosnap.policy"
UNIT_DIRS = ("/etc/systemd/system", "/usr/lib/systemd/system", "/lib/systemd/system")
TIMERS = {"frequent": "*:0/15", "hourly": "hourly", "daily": "daily", "weekly": "weekly"}
HOST_KEY_RE = re.compile(r"^(ssh-ed25519|ecdsa-sha2-nistp(?:256|384|521)|ssh-rsa) ([A-Za-z0-9+/]{32,1024}={0,2})$")
AUTH_KEY_RE = re.compile(r"^(ssh-ed25519|ecdsa-sha2-nistp(?:256|384|521)|ssh-rsa|sk-[\w@.-]+) ([A-Za-z0-9+/]+={0,2})(?:\s|$)")
PUBKEY_RE = re.compile(r"^ssh-ed25519 [A-Za-z0-9+/]{40,120}={0,2}( [\w.:@-]{1,80})?$")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
ROOT_RE = re.compile(r"^/[A-Za-z0-9._/@+-]{1,199}$")
WAIT_SECONDS = 30 * 60
BUNDLE_FILES = ("zfs-vault-agent", "code_vault_common.py", "code-vault-restore", "zfs-autosnap", "zfs-autosnap-admin",
                "org.ppbox.zfs-autosnap.policy", "vault-uninstall.py")
DEFAULT_EXCLUDES = [".pp/tmp/", "node_modules/", ".venv*/", "venv/", "__pycache__/", ".pytest_cache/", ".mypy_cache/",
                    ".ruff_cache/", ".gradle/", ".next/", ".turbo/", ".cache/"]


class Stop(Exception):
    pass


def P(path: str) -> str:
    return PREFIX + path


def say(tag: str, text: str) -> None:
    print(f"[{tag}] {text}", flush=True)


def sysrun(cmd: list[str], check: bool = True) -> int:
    if PREFIX:
        with open(P("/commands.log"), "a", encoding="utf-8") as fh:
            fh.write(" ".join(cmd) + "\n")
        return 0
    proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, check=False)
    if check and proc.returncode != 0:
        raise Stop(f"命令失败：{' '.join(cmd)}")
    return proc.returncode


def chown(path: str, user: str) -> None:
    if PREFIX:
        return
    info = pwd.getpwnam(user)
    os.chown(path, info.pw_uid, info.pw_gid)


def http(path: str, body: dict[str, Any] | None = None, raw: bool = False) -> Any:
    url = f"{PARAMS['base_url']}/j/{PARAMS['code']}/{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"} if data else {})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=30) as resp:
            payload = resp.read(32 * 1024 * 1024)
    except urllib.error.HTTPError as exc:
        try:
            msg = json.loads(exc.read(65536).decode("utf-8")).get("error", "")
        except (ValueError, OSError, AttributeError):
            msg = ""
        raise Stop(msg or f"保险库页面返回了错误（{exc.code}）") from None
    except (urllib.error.URLError, OSError) as exc:
        raise Stop(f"连不上保险库页面 {PARAMS['base_url']}：{getattr(exc, 'reason', exc)}") from None
    return payload if raw else json.loads(payload.decode("utf-8"))


# ---------- 记录本次新建了什么，卸载时只撤销这些 ----------
class Manifest:
    def __init__(self) -> None:
        try:
            with open(P(MANIFEST), encoding="utf-8") as fh:
                self.data = json.load(fh)
        except (OSError, ValueError):
            self.data = {}
        for key, default in (("files", []), ("replaced", {}), ("units", []), ("auth_files", []), ("users", []),
                             ("auth_lines", {})):
            self.data.setdefault(key, default)

    def add(self, key: str, value: str) -> None:
        if value not in self.data[key]:
            self.data[key].append(value)

    def save(self) -> None:
        os.makedirs(os.path.dirname(P(MANIFEST)), mode=0o755, exist_ok=True)
        write_file(MANIFEST, json.dumps(self.data, ensure_ascii=False, indent=1).encode("utf-8") + b"\n", 0o644)


def write_file(path: str, data: bytes, mode: int, owner: str | None = None) -> None:
    """原子写入；目标是链接时拒绝。"""
    real = P(path)
    if os.path.islink(real):
        raise Stop(f"{path} 是一个链接，已停止（不往链接里写）")
    os.makedirs(os.path.dirname(real), mode=0o755, exist_ok=True)
    tmp = f"{real}.tmp-{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(tmp, mode)
        if owner:
            chown(tmp, owner)
        os.rename(tmp, real)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def install_file(man: Manifest, name: str, data: bytes, dest: str, mode: int) -> None:
    real = P(dest)
    if os.path.isfile(real) and not os.path.islink(real):
        with open(real, "rb") as fh:
            if fh.read() == data:
                say("跳过", f"{dest} 已是这个版本")
                return
        if dest not in man.data["files"] and dest not in man.data["replaced"]:
            backup = f"{dest}.before-vault-join"
            shutil.copy2(real, P(backup))
            man.data["replaced"][dest] = backup
        write_file(dest, data, mode)
        say("更新", f"{dest}（原文件留在 {man.data['replaced'].get(dest, '原处')}）")
        return
    write_file(dest, data, mode)
    man.add("files", dest)
    say("安装", dest)


def ensure_dir(path: str, mode: int, owner: str | None = None) -> None:
    real = P(path)
    if os.path.islink(real):
        raise Stop(f"{path} 是一个链接，已停止")
    if not os.path.isdir(real):
        os.makedirs(real, mode=mode)
        os.chmod(real, mode)
        if owner:
            chown(real, owner)


def has_zfs(root: str) -> bool:
    if PREFIX:
        return os.environ.get("CODE_VAULT_JOIN_FAKE_ZFS") == "1"
    if not shutil.which("zfs") or not shutil.which("findmnt"):
        return False
    proc = subprocess.run(["findmnt", "-n", "-o", "FSTYPE", "-T", root], capture_output=True, text=True, check=False)
    return proc.returncode == 0 and proc.stdout.strip() == "zfs"


def host_keys() -> list[str]:
    keys = []
    for path in sorted(glob.glob(P("/etc/ssh/ssh_host_*_key.pub"))):
        try:
            with open(path, encoding="ascii") as fh:
                parts = fh.read().split()
        except (OSError, UnicodeDecodeError):
            continue
        line = " ".join(parts[:2])
        if HOST_KEY_RE.fullmatch(line):
            keys.append(line)
    keys.sort(key=lambda k: (not k.startswith("ssh-ed25519"), k))
    if not keys:
        raise Stop("没有找到 SSH 主机公钥（/etc/ssh/ssh_host_*_key.pub）。请先安装并启动 openssh-server，再运行这条命令")
    return keys[:4]


def fingerprint(line: str) -> str:
    kind, blob = line.split(" ", 1)
    digest = base64.b64encode(hashlib.sha256(base64.b64decode(blob)).digest()).decode("ascii").rstrip("=")
    return f"SHA256:{digest} ({kind})"


def _parse_auth(line: str) -> tuple[frozenset[str], str] | None:
    """authorized_keys 的一行 → (选项集合, "类型 公钥")；注释和空行为 None。选项按逗号拆开，引号里的逗号不算。"""
    text = line.strip()
    if not text or text.startswith("#"):
        return None
    opts_text, rest, quoted = "", text, False
    if not AUTH_KEY_RE.match(text):
        for i, ch in enumerate(text):
            if ch == '"':
                quoted = not quoted
            elif ch in " \t" and not quoted:
                opts_text, rest = text[:i], text[i:].lstrip()
                break
        else:
            return None
    m = AUTH_KEY_RE.match(rest)
    if not m:
        return None
    opts, cur, quoted = [], "", False
    for ch in opts_text:
        if ch == '"':
            quoted = not quoted
        if ch == "," and not quoted:
            opts.append(cur)
            cur = ""
        else:
            cur += ch
    if cur:
        opts.append(cur)
    return frozenset(opts), f"{m.group(1)} {m.group(2)}"


def _read_lines(path: str) -> list[str]:
    real = P(path)
    if os.path.islink(real):
        raise Stop(f"{path} 是一个链接，已停止")
    if not os.path.exists(real):
        return []
    with open(real, encoding="utf-8", errors="surrogateescape") as fh:
        lines = fh.read().split("\n")
    return lines[:-1] if lines and lines[-1] == "" else lines


def plan_auth_line(man: Manifest, path: str, line: str) -> list[str] | None:
    """这个授权文件要写成什么样；None 表示不用改。只计算，不写。

    只认清单里记为本命令写入的那一行（auth_lines[path].added），换成新的一行；没有就加在最后。
    其余的行一概不动，带不带本项目的标记都一样（例如以前按说明手写的）。
    别的行已经用同一把公钥：选项一致（顺序、注释不算）就是已经授权，什么都不改；不一致就停下说明。
    """
    lines = _read_lines(path)
    want = _parse_auth(line)
    own = (man.data["auth_lines"].get(path) or {}).get("added")
    same_key = [ln for ln in lines if ln != own and (got := _parse_auth(ln)) is not None and want and got[1] == want[1]]
    for ln in same_key:
        if _parse_auth(ln) != want:
            raise Stop(f"{path} 里已经有一行使用同一把公钥、但写法不等价的授权（不是这个命令写的）。为了不改动你的授权，"
                       f"已停止，两个授权文件都没有改。请核对那一行，改成下面这样或删掉之后再运行：\n    {line}")
    if same_key:
        return None
    if own is not None and own in lines:
        return None if own == line else [line if ln == own else ln for ln in lines]
    return [*lines, line]


def write_auth_line(man: Manifest, path: str, line: str, lines: list[str] | None, owner: str) -> None:
    if lines is None:
        say("跳过", f"{path} 里已经有这一行授权（等价的手写行或之前写入的），原样保留")
        return
    record = man.data["auth_lines"].get(path) or {}
    ensure_dir(os.path.dirname(path), 0o700, owner)
    man.data["auth_lines"][path] = {"added": line, "replaced": record.get("replaced", [])}
    man.add("auth_files", path)
    man.save()  # 先记下再写：写到一半停下，卸载也知道哪一行是自己的
    write_file(path, "".join(ln + "\n" for ln in lines).encode("utf-8", errors="surrogateescape"), 0o600, owner)
    say("写入", f"{path}（只读授权，一行）")


def plan_config(zfs: bool) -> tuple[bytes | None, bytes | None]:
    """要写入的保险库设置，只计算不写：返回 (原文件内容，没有文件时为 None；新内容，不用改时为 None)。"""
    name, root = PARAMS["name"], PARAMS["root"]
    vault = {"source_name": name, "root": root, "dirs": [], "exclude": DEFAULT_EXCLUDES, "dir_excludes": {},
             "keep_env": True, "respect_gitignore": True, "every_minutes": 20, "keep_all_days": 7, "keep_daily_days": 30}
    real = P(CONFIG)
    if os.path.islink(real):
        raise Stop(f"{CONFIG} 是一个链接，已停止")
    if not os.path.exists(real):
        cfg = {"dirs": [root] if zfs else [], "keep": {"frequent": 96, "hourly": 48, "daily": 90, "weekly": 52},
               "retired": {}, "vault": vault}
        return None, json.dumps(cfg, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
    try:
        with open(real, "rb") as fh:
            original = fh.read()
        cfg = json.loads(original.decode("utf-8"))
    except (OSError, ValueError):
        raise Stop(f"{CONFIG} 读不懂，已停止。请先检查这个文件") from None
    if not isinstance(cfg, dict):
        raise Stop(f"{CONFIG} 读不懂，已停止")
    cur = cfg.get("vault")
    if isinstance(cur, dict):
        if cur.get("source_name") != name or cur.get("root", "/data") != root:
            raise Stop(f"{CONFIG} 里登记的是电脑名 {cur.get('source_name')!r}、根目录 {cur.get('root', '/data')!r}，"
                       f"和页面上填的 {name!r}、{root!r} 不一样。请在页面上按现有的值重新添加")
        say("跳过", f"{CONFIG} 已有保险库设置（电脑名 {name}，根目录 {root}）")
        return original, None
    cfg["vault"] = vault
    return original, json.dumps(cfg, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"


def write_config(original: bytes | None, data: bytes) -> None:
    """写入试运行时用过的同一份配置。已有的文件先留一份原样的副本，权限照旧；期间被别人改过就停下。"""
    real = P(CONFIG)
    if original is None:
        if os.path.exists(real):
            raise Stop(f"{CONFIG} 在运行期间被别的程序建出来了，已停止（没有覆盖它）")
        write_file(CONFIG, data, 0o644)
        say("写入", CONFIG)
        return
    with open(real, "rb") as fh:
        if fh.read() != original:
            raise Stop(f"{CONFIG} 在运行期间被别的程序改过，已停止（没有覆盖它）")
    mode = os.stat(real).st_mode & 0o7777
    shutil.copy2(real, real + ".before-vault-join")
    write_file(CONFIG, data, mode)
    say("更新", f"{CONFIG}：加入保险库设置")


def preflight(files: dict[str, bytes], name: str, config: bytes | None) -> None:
    """写入或替换任何文件之前，按 sshd 以后运行它的方式（zfsbackup 身份）试运行新的 agent：
    它必须读得到旁边的 code_vault_common.py 和配置，并认出这台电脑的名字。config 不是 None 时，
    用的是将要写入的那份配置（放在临时目录里）；是 None 时读本机现有的配置。
    还要确认 rrsync 会拒绝指向备份根目录之外的链接（含 `unsafe arg` 检查的版本）。"""
    if not PREFIX:
        try:
            with open(RRSYNC, "rb") as fh:
                checks_links = b"unsafe arg" in fh.read()
        except OSError:
            raise Stop(f"读不到 {RRSYNC}。请先安装 rsync（例如：sudo apt install rsync），再运行这条命令") from None
        if not checks_links:
            raise Stop(f"{RRSYNC} 版本太旧（不检查指向根目录之外的链接）。请先升级 rsync，再运行这条命令")
    os.makedirs(P("/tmp"), exist_ok=True)
    stage = tempfile.mkdtemp(prefix="vault-join-check-", dir=P("/tmp"))
    try:
        os.chmod(stage, 0o755)
        staged = [("zfs-vault-agent", files["zfs-vault-agent"], 0o755),
                  ("code_vault_common.py", files["code_vault_common.py"], 0o644)]
        if config is not None:
            staged.append(("config.json", config, 0o644))
        for fname, data, mode in staged:
            with open(os.path.join(stage, fname), "wb") as fh:
                fh.write(data)
            os.chmod(os.path.join(stage, fname), mode)
        agent = os.path.join(stage, "zfs-vault-agent")
        config_path = os.path.join(stage, "config.json") if config is not None else P(CONFIG)
        if PREFIX:  # 仅测试：没有 zfsbackup 账号可切换，直接运行，路径换到临时目录下
            cmd = [sys.executable, "-I", agent]
            env: dict[str, str] | None = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                                          "SSH_ORIGINAL_COMMAND": "config", "ZFS_AUTOSNAP_CONFIG": config_path,
                                          "ZFS_VAULT_REQUEST_FILE": P(REQUEST)}
        else:
            cmd = ["runuser", "-u", "zfsbackup", "--", "/usr/bin/env", "-i", "PATH=/usr/bin:/bin", "LANG=C.UTF-8",
                   f"ZFS_AUTOSNAP_CONFIG={config_path}", "SSH_ORIGINAL_COMMAND=config", "/usr/bin/python3", "-I", agent]
            env = None
        proc = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=60, check=False)
    finally:
        shutil.rmtree(stage, ignore_errors=True)  # 只是上面刚建的临时目录
    try:
        out = json.loads(proc.stdout.decode("utf-8")) if proc.returncode == 0 else None
    except (UnicodeDecodeError, ValueError):
        out = None
    if not isinstance(out, dict) or out.get("source_name") != name:
        tail = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        why = tail[-1][:200] if tail else f"退出码 {proc.returncode}"
        raise Stop(f"新的回传程序不能以 zfsbackup 身份运行（{why}），已停止：没有替换任何文件，原来的程序继续工作")
    say("检查", "新的回传程序能以 zfsbackup 身份运行，并认出了这台电脑")


def install_timers(man: Manifest) -> None:
    present = [d for d in UNIT_DIRS if os.path.exists(P(f"{d}/zfs-autosnap-frequent.timer"))]
    if present and not man.data["units"]:
        say("跳过", "本机快照的定时器已经存在")
        return
    for label, when in TIMERS.items():
        service = (f"[Unit]\nDescription=ZFS auto snapshot ({label})\n\n[Service]\nType=oneshot\n"
                   f"ExecStart={SBIN}/zfs-autosnap {label}\n")
        timer = (f"[Unit]\nDescription=ZFS auto snapshot timer ({label})\n\n[Timer]\nOnCalendar={when}\n"
                 "Persistent=true\n\n[Install]\nWantedBy=timers.target\n")
        for suffix, text in (("service", service), ("timer", timer)):
            dest = f"/etc/systemd/system/zfs-autosnap-{label}.{suffix}"
            if not os.path.exists(P(dest)):
                write_file(dest, text.encode("utf-8"), 0o644)
                man.add("units", dest)
    sysrun(["systemctl", "daemon-reload"])
    sysrun(["systemctl", "enable", "--now", *[f"zfs-autosnap-{label}.timer" for label in TIMERS]])
    say("完成", "本机快照定时器已启用（每 15 分钟、每小时、每天、每周）")


def verify_only() -> int:
    """加入码已经用过：只检查本机装好了什么，不再改动。"""
    say("提示", "这条命令已经用过一次。下面只检查本机的状态，不做改动：")
    checks = {
        "回传程序 zfs-vault-agent": os.path.isfile(P(f"{SBIN}/zfs-vault-agent")),
        "找回命令 code-vault-restore": os.path.isfile(P(f"{SBIN}/code-vault-restore")),
        "保险库设置": os.path.isfile(P(CONFIG)),
        "root 的只读拉取授权": _has_mark("/root/.ssh/authorized_keys"),
        "回传授权": _has_mark("/var/lib/zfsbackup/.ssh/authorized_keys"),
        "由页面管理的标记": os.path.isfile(P(MANAGED)),
    }
    for what, ok in checks.items():
        say("已装好" if ok else "缺少", what)
    if all(checks.values()):
        return 0
    say("提示", "有缺少的部分：请在页面上重新「添加电脑」，生成一条新命令再运行")
    return 1


def _has_mark(path: str) -> bool:
    try:
        with open(P(path), encoding="utf-8", errors="replace") as fh:
            return any(ln.rstrip().endswith(MARK) for ln in fh)
    except OSError:
        return False


def main() -> int:
    if PARAMS is None:
        print("这个脚本要从保险库页面的「添加电脑」下载，不能直接运行仓库里的这一份", file=sys.stderr)
        return 2
    name, root = PARAMS["name"], PARAMS["root"]
    if not NAME_RE.fullmatch(name) or not ROOT_RE.fullmatch(root) or ".." in root.split("/"):
        raise Stop("命令里的参数不对，请在页面上重新生成")
    if sys.version_info < (3, 11):
        raise Stop("需要 Python 3.11 或更新的版本")
    if not PREFIX and os.geteuid() != 0:
        raise Stop("请用 sudo 运行这条命令")
    if not os.path.isdir(P(root)):
        raise Stop(f"备份根目录 {root} 不存在。请在页面上重新添加并填对目录")
    if not PREFIX and not os.path.exists("/usr/bin/rrsync"):
        raise Stop("没有找到 /usr/bin/rrsync。请先安装 rsync（例如：sudo apt install rsync），再运行这条命令")

    keys = host_keys()
    zfs = has_zfs(root)
    say("检测", "这台电脑有 ZFS：安装本机快照，并加入保险库" if zfs else "这台电脑没有 ZFS：只加入保险库")
    hello = http("hello", {"host_keys": keys, "has_zfs": zfs, "hostname": os.uname().nodename})
    if hello.get("state") == "used":
        return verify_only()

    raw = http("bundle.tar", raw=True)
    if hashlib.sha256(raw).hexdigest() != PARAMS["bundle_sha256"]:
        raise Stop("下载的安装包校验不一致，已停止（没有安装任何东西）")
    files: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tar:
        for member in tar:
            if member.isreg() and member.name in BUNDLE_FILES:
                files[member.name] = tar.extractfile(member).read()  # type: ignore[union-attr]
    if set(files) != set(BUNDLE_FILES):
        raise Stop("安装包内容不完整，已停止")

    man = Manifest()
    # 先只算出要写的配置，在临时目录里以 zfsbackup 身份试运行新的 agent；通过之前不写任何正式位置
    original_config, new_config = plan_config(zfs)
    if PREFIX:  # 仅测试：临时目录里有它的家目录就算账号已存在
        exists = os.path.isdir(P("/var/lib/zfsbackup"))
    else:
        try:
            pwd.getpwnam("zfsbackup")
            exists = True
        except KeyError:
            exists = False
    if exists:
        say("跳过", "账号 zfsbackup 已存在")
    else:
        sysrun(["useradd", "--system", "--no-create-home", "--home-dir", "/var/lib/zfsbackup", "--shell", "/bin/sh",
                "--comment", "Restricted ZFS vault config/report agent", "zfsbackup"])
        sysrun(["passwd", "-l", "zfsbackup"])
        say("新建", "受限账号 zfsbackup（只能回传配置和报告，不能登录）")
    try:
        preflight(files, name, new_config)
    except Stop:
        if not exists:
            sysrun(["userdel", "zfsbackup"], check=False)
            say("撤销", "试运行没有通过：刚为它新建的账号 zfsbackup 已删除")
        raise
    if not exists:
        man.add("users", "zfsbackup")

    desktop_user = os.environ.get("SUDO_USER") or "root"
    ensure_dir("/etc/zfs-autosnap", 0o755)
    ensure_dir("/var/lib/zfs-autosnap", 0o755)
    ensure_dir("/var/lib/zfs-autosnap/vault", 0o755, "zfsbackup")
    ensure_dir("/var/lib/zfs-autosnap/vault-request", 0o755, desktop_user)
    ensure_dir("/var/lib/zfsbackup", 0o750, "zfsbackup")
    ensure_dir("/var/lib/zfsbackup/.ssh", 0o700, "zfsbackup")
    if new_config is not None:
        write_config(original_config, new_config)
    ensure_dir(LIB, 0o755)
    install_file(man, "vault-uninstall.py", files["vault-uninstall.py"], f"{LIB}/vault-uninstall.py", 0o755)
    install_file(man, "code_vault_common.py", files["code_vault_common.py"], f"{SBIN}/code_vault_common.py", 0o644)
    install_file(man, "zfs-vault-agent", files["zfs-vault-agent"], f"{SBIN}/zfs-vault-agent", 0o755)
    install_file(man, "code-vault-restore", files["code-vault-restore"], f"{SBIN}/code-vault-restore", 0o755)
    if zfs:
        install_file(man, "zfs-autosnap", files["zfs-autosnap"], f"{SBIN}/zfs-autosnap", 0o755)
        install_file(man, "zfs-autosnap-admin", files["zfs-autosnap-admin"], f"{SBIN}/zfs-autosnap-admin", 0o755)
        if os.path.isdir(P(os.path.dirname(POLKIT))):
            install_file(man, "policy", files["org.ppbox.zfs-autosnap.policy"], POLKIT, 0o644)
    man.save()
    if zfs and original_config is None:
        sysrun([f"{SBIN}/zfs-autosnap-admin", "seed-map"], check=False)

    print()
    say("核对", "请回到页面，核对下面的主机指纹和页面上显示的是否一致，一致就点「一致，继续」：")
    for key in keys:
        print(f"        {fingerprint(key)}")
    print()
    deadline = time.monotonic() + WAIT_SECONDS
    result: dict[str, Any] = {}
    while True:
        result = http("wait")
        if result.get("state") == "ready":
            break
        if result.get("state") == "failed":
            raise Stop(f"PVE 上的登记没有成功：{result.get('error') or '原因未知'}")
        if result.get("state") in ("expired", "done"):
            raise Stop("加入码已过期或已用完，请在页面上重新生成命令")
        if time.monotonic() > deadline:
            raise Stop("等了 30 分钟还没有在页面上确认。确认之后重新运行这条命令即可（已装好的部分会跳过）")
        time.sleep(float(os.environ.get("CODE_VAULT_JOIN_POLL", "3")))

    pull, report, ct_ip = result.get("pull_pub", ""), result.get("report_pub", ""), result.get("ct_ip", "")
    try:
        ct_ip = str(ipaddress.ip_address(ct_ip))
    except ValueError:
        raise Stop("页面返回的同步容器地址不对，已停止（没有写入授权）") from None
    if not PUBKEY_RE.fullmatch(pull) or not PUBKEY_RE.fullmatch(report) or result.get("root") != root:
        raise Stop("页面返回的授权信息不对，已停止（没有写入授权）")
    auth = [("/var/lib/zfsbackup/.ssh/authorized_keys", "zfsbackup",
             f'from="{ct_ip}",command="{SBIN}/zfs-vault-agent",no-pty,no-port-forwarding,no-agent-forwarding,'
             f"no-X11-forwarding,restrict {report} {MARK}"),
            ("/root/.ssh/authorized_keys", "root", f'command="/usr/bin/rrsync -ro {root}",from="{ct_ip}",restrict {pull} {MARK}')]
    plans = [plan_auth_line(man, path, line) for path, _owner, line in auth]  # 两个文件都核对过才写第一个
    for (path, owner, line), lines in zip(auth, plans):
        write_auth_line(man, path, line, lines, owner)
    write_file(MANAGED, json.dumps({"url": PARAMS["base_url"], "source": name}).encode("utf-8") + b"\n", 0o644)
    man.add("files", MANAGED)
    if zfs:
        install_timers(man)
    man.data["source"] = name
    man.save()
    http("done", {"steps": {"zfs": "yes" if zfs else "no", "agent": "ok", "authorized": "ok"}})
    print()
    say("完成", f"这台电脑已加入保险库，名字是 {name}。回到页面选择要备份的文件夹")
    say("提示", f"卸载：sudo python3 {LIB}/vault-uninstall.py")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Stop as exc:
        print(f"[停止] {exc}", file=sys.stderr)
        sys.exit(1)
