#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PYMC 老式控制台启动器（修复版）
================================================
修复要点（相对原版）：
  1. natives 本地库（dll）正确识别与解压（原版硬编码 "windows" 导致一个 dll 都没解压）
  2. 完整参数占位符表（username/uuid/token/userType/userProperties 等）
  3. 不再硬编码启动参数，改为读取版本 JSON 的 arguments(game/jvm)，支持规则(rules)与特性(features)
  4. 支持 1.8.9 的 minecraftArguments 旧格式，支持 Fabric(继承) 版本
  5. 自动按版本要求选择 Java（1.8.9→8，1.13.2→8，1.21.11→21/25），并支持版本目录 PCL/config.json 的强制 Java
  6. Assets 资源索引与 objects 校验/补全；菜单 07 可跳过 objects 校验
  7. 下载支持重试 + BMCLAPI 镜像兜底 + sha1/大小校验 + .part 原子落盘
  8. 继承版本合并修正（libraries/arguments/downloads）
  9. 控制台隐藏改用 CREATE_NO_WINDOW；HIDE_GAME_CONSOLE 大小写不再误判
 10. 游戏输出实时流式打印（不再等进程结束后才一次性吐出）
"""

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

# ===================== 控制台颜色 (Windows ANSI) =====================
RED = "\033[91m"
YELLOW = "\033[93m"
GREEN = "\033[92m"
CYAN = "\033[96m"
RESET = "\033[0m"

NO_COLOR = False


def _enable_ansi():
    """开启 Windows 控制台 ANSI 颜色（失败无所谓）。"""
    if platform.system() != "Windows":
        return
    try:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        subprocess.run(
            ["reg", "add", r"HKCU\Console", "/v", "VirtualTerminalLevel",
             "/t", "REG_DWORD", "/d", "1", "/f"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            startupinfo=si, timeout=10,
        )
    except Exception:
        pass


def c(text, color):
    if NO_COLOR:
        return text
    return f"{color}{text}{RESET}"


# ===================== 常量 =====================
CFG_NAME = "cfg.txt"
MIRROR = "https://bmclapi2.bangbang93.com"
MANIFEST_URLS = [
    "https://launchermeta.mojang.com/mc/game/version_manifest.json",
    f"{MIRROR}/mc/game/version_manifest.json",
]
HEADERS = {"User-Agent": "pymc-launcher/1.1"}

OS_NAME = {"windows": "windows", "darwin": "osx", "linux": "linux"}.get(
    platform.system().lower(), platform.system().lower()
)
BITS = 64 if sys.maxsize > 2 ** 32 else 32
ARCH_BITS_TAG = "64" if BITS == 64 else "32"
IS_ARM64 = platform.machine().lower() in ("arm64", "aarch64")

CREATE_NO_WINDOW = 0x08000000


# ===================== 路径工具 =====================
def get_app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def human(n) -> str:
    try:
        n = float(n)
    except Exception:
        return str(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{int(n)}B"
        n /= 1024.0
    return f"{n:.1f}GB"


def safe_decode(data: bytes) -> str:
    if not data:
        return ""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        return data.decode("gbk")
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="replace")


def sha1_of(path: Path) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1 << 16)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


# ===================== 配置读写 =====================
DEFAULT_CFG = {
    "VERSION_ID": "1.8.9",
    "JAVA_PATH": r"D:\Javas\8\bin\java.exe",
    "MC_ROOT": r"D:\MCland\.minecraft",
    "XMS": "1G",
    "XMX": "2G",
    "HIDE_GAME_CONSOLE": "False",
    "USERNAME": "PyMCUser",
}


def load_cfg() -> dict:
    cfg_path = get_app_dir() / CFG_NAME
    cfg = {}
    if cfg_path.exists():
        with open(cfg_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                cfg[k.strip()] = v.strip()
    for k, v in DEFAULT_CFG.items():
        cfg.setdefault(k, v)
    if not cfg_path.exists():
        save_cfg(cfg)
    return cfg


def save_cfg(cfg) -> None:
    cfg_path = get_app_dir() / CFG_NAME
    with open(cfg_path, "w", encoding="utf-8") as f:
        f.write("# ==============================================\n")
        f.write("#     PYMC 老式控制台菜单 | cfg仅用于UI菜单\n")
        f.write("# ==============================================\n")
        for k in DEFAULT_CFG:
            if k in cfg:
                f.write(f"{k}={cfg[k]}\n")
        for k, v in cfg.items():
            if k not in DEFAULT_CFG:
                f.write(f"{k}={v}\n")


def cfg_bool(v) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "on", "y")


# ===================== 网络 =====================
def http_get(url: str, timeout: int = 25, retries: int = 2) -> bytes:
    last_err = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as e:  # noqa: BLE001
            last_err = e
            if attempt < retries:
                time.sleep(0.6 * (attempt + 1))
    raise last_err  # type: ignore[misc]


_MANIFEST_CACHE = None


def fetch_manifest() -> dict:
    global _MANIFEST_CACHE
    if _MANIFEST_CACHE is not None:
        return _MANIFEST_CACHE
    errors = []
    for url in MANIFEST_URLS:
        try:
            data = json.loads(http_get(url).decode("utf-8"))
            if "versions" in data:
                _MANIFEST_CACHE = data
                return data
        except Exception as e:  # noqa: BLE001
            errors.append(f"{url}: {e}")
    raise RuntimeError("版本清单获取失败：\n  " + "\n  ".join(errors))


def download_file(url: str, dst: Path, sha1: str = None, size: int = None,
                  mirrors=None, quiet: bool = False) -> bool:
    """下载到 dst。已存在且校验通过则跳过；校验失败会重新下载。

    mirrors 为备用 URL 列表（例如 BMCLAPI），主地址失败时依次尝试。
    """
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)

    if dst.exists():
        ok = True
        if sha1:
            try:
                ok = sha1_of(dst) == sha1.lower()
            except Exception:
                ok = False
        elif size and dst.stat().st_size != int(size):
            ok = False
        if ok:
            return True
        if not quiet:
            print(c(f"  [REDO] 校验失败，重新下载: {dst.name}", YELLOW))
        try:
            dst.unlink()
        except Exception:
            pass

    urls = [url] + [m for m in (mirrors or []) if m]
    part = dst.with_name(dst.name + ".part")
    last_err = None
    for attempt_url in urls:
        try:
            req = urllib.request.Request(attempt_url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=45) as resp:
                total = int(resp.headers.get("Content-Length") or 0)
                with open(part, "wb") as f:
                    done = 0
                    while True:
                        chunk = resp.read(1 << 16)
                        if not chunk:
                            break
                        f.write(chunk)
                        done += len(chunk)
                        if not quiet and total > 1024 * 256:
                            pct = int(done * 100 / total)
                            if pct % 20 == 0:
                                print(f"\r  [DOWN] {dst.name} {pct}% {human(done)}/{human(total)}", end="")
            if not quiet and total > 1024 * 256:
                print()
            last_err = None
            break
        except Exception as e:  # noqa: BLE001
            last_err = e
            try:
                part.unlink()
            except Exception:
                pass
            continue

    if last_err is not None:
        print(c(f"  [FAIL] 下载失败 {dst.name}: {last_err}", RED))
        return False

    # 校验
    if sha1:
        if sha1_of(part) != sha1.lower():
            print(c(f"  [FAIL] sha1 不匹配 {dst.name}", RED))
            part.unlink(missing_ok=True)
            return False
    if size and part.stat().st_size != int(size):
        print(c(f"  [FAIL] 大小不符 {dst.name}（{part.stat().st_size} != {size}）", RED))
        part.unlink(missing_ok=True)
        return False

    part.replace(dst)
    return True


def fetch_json(url: str, mirrors=None) -> dict:
    last = None
    for u in [url] + list(mirrors or []):
        try:
            return json.loads(http_get(u).decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            last = e
    raise RuntimeError(f"JSON 获取失败 {url}: {last}")


# ===================== 版本 JSON =====================
def _lib_key(lib: dict) -> str:
    parts = (lib.get("name") or "").split(":")
    if len(parts) >= 2:
        key = f"{parts[0]}:{parts[1]}"
        if len(parts) >= 4:
            key += ":" + parts[3]
        return key
    return lib.get("name") or ""


def _merge_arguments(parent: dict, child: dict) -> dict:
    out = {}
    for scope in ("game", "jvm"):
        plist = (parent.get(scope) or [])
        clist = (child.get(scope) or [])
        if not isinstance(plist, list):
            plist = [plist]
        if not isinstance(clist, list):
            clist = [clist]
        # 子版本参数追加在父版本之后（与官方启动器一致：后出现的同名参数生效）
        out[scope] = list(plist) + list(clist)
    return out


def load_version_json(version_id: str, mc_root: Path, _depth: int = 0) -> dict:
    if _depth > 6:
        raise RuntimeError(f"继承层级过深：{version_id}")

    ver_dir = mc_root / "versions" / version_id
    json_path = ver_dir / f"{version_id}.json"

    if json_path.exists():
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    else:
        manifest = fetch_manifest()
        entry = next((x for x in manifest.get("versions", []) if x["id"] == version_id), None)
        if not entry:
            raise RuntimeError(f"本地没有 {version_id}.json，且 Mojang 清单里也找不到该版本")
        data = fetch_json(entry["url"], [f"{MIRROR}/version/{version_id}/json"])
        # 顺手缓存到本地，下次离线可用
        try:
            ver_dir.mkdir(parents=True, exist_ok=True)
            with open(json_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            print(f"[LOCAL] 已缓存版本 json 到 {json_path}")
        except Exception:
            pass

    if data.get("inheritsFrom"):
        base_id = data["inheritsFrom"]
        print(c(f"[INFO] {version_id} 继承自 {base_id}", CYAN))
        parent = load_version_json(base_id, mc_root, _depth + 1)

        merged = dict(parent)
        merged["libraries"] = []
        p_libs = parent.get("libraries") or []
        seen = {}
        for lib in p_libs:
            seen[_lib_key(lib)] = len(merged["libraries"])
            merged["libraries"].append(lib)
        for lib in data.get("libraries") or []:
            k = _lib_key(lib)
            if k in seen:
                merged["libraries"][seen[k]] = lib   # 同坐标用子版本覆盖
            else:
                seen[k] = len(merged["libraries"])
                merged["libraries"].append(lib)

        # arguments
        par_args = parent.get("arguments") or {}
        chi_args = data.get("arguments") or {}
        if par_args or chi_args:
            merged["arguments"] = _merge_arguments(par_args, chi_args)
            # minecraftArguments 旧格式：子版本有则覆盖
            if data.get("minecraftArguments"):
                merged["minecraftArguments"] = data["minecraftArguments"]
            elif "minecraftArguments" in parent:
                merged["minecraftArguments"] = parent["minecraftArguments"]
        else:
            merged.pop("arguments", None)

        # downloads：子版本若有 client 则用子版本，其余保留父版本
        p_dl = parent.get("downloads") or {}
        c_dl = data.get("downloads") or {}
        if c_dl:
            dl = dict(p_dl)
            for k, v in c_dl.items():
                if k in ("client", "client_mappings", "server", "server_mappings") or not v:
                    dl[k] = v
                else:
                    dl[k] = v
            merged["downloads"] = dl
        else:
            merged["downloads"] = p_dl

        for k, v in data.items():
            if k in ("libraries", "arguments", "downloads", "minecraftArguments"):
                continue
            merged[k] = v
        return merged

    return data


# ===================== 规则 / 参数判断 =====================
def _match_rule(rule: dict, features: dict) -> bool:
    os_cond = rule.get("os") or {}
    if os_cond:
        name = os_cond.get("name")
        if name is not None and name != OS_NAME:
            return False
        arch = os_cond.get("arch")
        if arch is not None:
            if arch == "x86" and BITS != 32:
                return False
            if arch in ("x86_64", "amd64") and BITS != 64:
                return False
            if arch in ("arm64", "aarch64") and not IS_ARM64:
                return False
        ver = os_cond.get("version")
        if ver is not None:
            try:
                if not re.match(ver, platform.version()):
                    return False
            except re.error:
                pass
    feats = rule.get("features") or {}
    for k, v in feats.items():
        if bool(features.get(k, False)) != bool(v):
            return False
    return True


def check_rules(rules, features=None) -> bool:
    """标准 Mojang 规则：按顺序应用，默认不允许。"""
    if not rules:
        return True
    allowed = False
    for rule in rules:
        if not _match_rule(rule, features or {}):
            continue
        allowed = (rule.get("action") == "allow")
    return allowed


def dedup_args(args) -> list:
    """仅去掉完全重复的 (选项, 值) 对，绝不会吞掉无值开关。"""
    out = []
    seen = set()
    i = 0
    n = len(args)
    while i < n:
        a = args[i]
        if isinstance(a, str) and a.startswith("-") and i + 1 < n \
                and isinstance(args[i + 1], str) and not args[i + 1].startswith("-"):
            pair = (a, args[i + 1])
            if pair in seen:
                i += 2
                continue
            seen.add(pair)
            out.extend([a, args[i + 1]])
            i += 2
        else:
            out.append(a)
            i += 1
    return out


def replace_tokens(args, var_map) -> list:
    out = []
    leftover = set()
    for item in args:
        if isinstance(item, dict):
            continue
        s = str(item)
        for k, v in var_map.items():
            if k in s:
                s = s.replace(k, str(v))
        for m in re.findall(r"\$\{[A-Za-z0-9_]+\}", s):
            leftover.add(m)
        out.append(s)
    if leftover:
        print(c(f"[WARN] 未替换的占位符: {', '.join(sorted(leftover))}", YELLOW))
        out = [re.sub(r"\$\{[A-Za-z0-9_]+\}", "", x) for x in out]
    return out


def expand_args(raw_list, features) -> list:
    """把 arguments 数组（含条件 dict）展开成字符串参数列表。"""
    out = []
    for item in raw_list or []:
        if isinstance(item, dict):
            if not check_rules(item.get("rules"), features):
                continue
            val = item.get("value")
            if isinstance(val, list):
                out.extend(val)
            elif val is not None:
                out.append(val)
        elif item is not None:
            out.append(item)
    # 注意：空字符串不能丢（如 --clientId ""、--xuid "" 是合法取值）
    return [("" if x is None else str(x)) for x in out]


def split_legacy_args(cmdline: str) -> list:
    """把 legacy 的 minecraftArguments 字符串按空格切开（占位符替换后再拼接）。"""
    return [t for t in cmdline.split(" ") if t]


# ===================== Java 探测 =====================
_JAVA_MAJOR_CACHE = {}


def java_major(java_exe: Path) -> int:
    key = str(java_exe).lower()
    if key in _JAVA_MAJOR_CACHE:
        return _JAVA_MAJOR_CACHE[key]
    major = 0
    try:
        si = None
        if os.name == "nt":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        proc = subprocess.run(
            [str(java_exe), "-version"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            startupinfo=si, timeout=20,
            creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        text = safe_decode(proc.stdout)
        m = re.search(r'version\s+"(\d+)(?:\.(\d+))?', text)
        if m:
            first = int(m.group(1))
            major = first if first >= 9 else int(m.group(2) or 0)
        elif "Could not reserve enough space" in text:
            major = 0
    except Exception:
        major = 0
    _JAVA_MAJOR_CACHE[key] = major
    return major


def collect_java_candidates() -> list:
    cands = []

    def add(p):
        try:
            p = Path(p)
        except Exception:
            return
        if p.is_file() and p.name.lower().startswith("java"):
            if str(p).lower() not in [str(x).lower() for x in cands]:
                cands.append(p)

    roots = [
        Path(r"D:\Javas"),
        Path(r"C:\Javas"),
        Path(r"C:\Program Files\Java"),
        Path(r"C:\Program Files\Eclipse Adoptium"),
        Path(r"C:\Program Files\Microsoft"),
        Path(r"C:\Program Files\Zulu"),
        Path(r"C:\Program Files\BellSoft"),
        Path(os.environ.get("USERPROFILE", "C:/")) / ".jdks",
    ]
    for root in roots:
        if not root.is_dir():
            continue
        try:
            children = [root] if root.name.lower().startswith("j") and (root / "bin").is_dir() else \
                [d for d in root.iterdir() if d.is_dir()]
        except Exception:
            children = []
        for child in children:
            for name in ("java.exe", "java"):
                p = child / "bin" / name
                if p.is_file():
                    add(p)
    # PATH 里的 java
    for d in os.environ.get("PATH", "").split(os.pathsep):
        p = Path(d) / ("java.exe" if os.name == "nt" else "java")
        if p.is_file():
            add(p)
    return cands


def read_pcl_forced_java(mc_root: Path, version_id: str):
    p = mc_root / "versions" / version_id / "PCL" / "config.json"
    if not p.exists():
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            js = json.load(f)
        folder = ((js.get("InstanceForcedJava") or {}).get("Folder") or "").strip()
        if not folder:
            return None
        fp = Path(folder)
        exe = fp if fp.is_file() else (fp / ("java.exe" if os.name == "nt" else "java"))
        return exe if exe.is_file() else None
    except Exception:
        return None


def compatible(java_mj: int, required: int) -> bool:
    if required <= 8:
        return java_mj == 8
    return java_mj >= required


def pick_java(cfg_java_path: str, required_major: int, forced: Path = None, verbose=True) -> Path:
    """按优先级选 Java：版本强制 > 配置 > 自动匹配 > 任意可用。"""
    if forced and forced.is_file():
        mj = java_major(forced)
        if compatible(mj, required_major):
            if verbose:
                print(f"[JAVA] 使用版本强制 Java：{forced}（Java {mj}，需要 {required_major}）")
            return forced
        if verbose:
            print(c(f"[WARN] 版本强制 Java {forced} 是 Java {mj}，不满足 {required_major}", YELLOW))

    cfg_path = Path(cfg_java_path.strip().strip('"')) if cfg_java_path else None
    cands = []
    if cfg_path and cfg_path.is_file():
        cands.append(cfg_path)
    for p in collect_java_candidates():
        if str(p).lower() not in [str(x).lower() for x in cands]:
            cands.append(p)

    good = []
    for p in cands:
        mj = java_major(p)
        if mj and compatible(mj, required_major):
            good.append((abs(mj - required_major), mj, p))
    if good:
        good.sort(key=lambda x: (x[0], x[1]))
        mj, best = good[0][1], good[0][2]
        if verbose:
            print(f"[JAVA] 自动选择：{best}（Java {mj}，需要 {required_major}）")
        return best

    if cfg_path and cfg_path.is_file():
        mj = java_major(cfg_path)
        print(c(f"[WARN] 配置里的 Java {cfg_path} 是 Java {mj}，但该版本需要 {required_major}，"
                f"启动大概率失败。请用菜单 03 换一个 Java。", YELLOW))
        return cfg_path

    raise RuntimeError(
        f"找不到满足要求的 Java {required_major}。请把 JDK 放到 D:\\Javas\\{required_major}\\bin\\java.exe，"
        f"或用菜单 03 指定 java.exe 路径。"
    )


# ===================== 库下载 / natives =====================
def maven_path_from_name(name: str):
    parts = name.split(":")
    if len(parts) < 3:
        return None
    group, artifact, version = parts[0], parts[1], parts[2]
    classifier = parts[3] if len(parts) >= 4 else None
    fn = f"{artifact}-{version}" + (f"-{classifier}" if classifier else "") + ".jar"
    rel = "/".join(group.split(".")) + f"/{artifact}/{version}/{fn}"
    return rel


def native_classifier_matches_arch(cls: str) -> bool:
    """现代版本 natives 分类器带的架构后缀过滤（避免把 x86/arm64 的 dll 也解出来）。"""
    low = cls.lower()
    if "arm64" in low or "aarch_64" in low or "arm32" in low:
        return IS_ARM64 and "arm32" not in low
    if "x86_64" in low:
        return BITS == 64
    if low.endswith("-x86"):
        return BITS == 32
    return True


def lib_to_classifier(lib: dict):
    """返回 (natives分类器名, 'legacy'|'modern')；非 natives 库返回 (None, None)。"""
    # 现代格式：name 带 :natives-windows 等
    parts = (lib.get("name") or "").split(":")
    if len(parts) >= 4 and parts[3].startswith("natives-"):
        return parts[3], "modern"
    # 旧格式：natives 映射
    nmap = lib.get("natives") or {}
    if nmap:
        tpl = nmap.get(OS_NAME)
        if not tpl:
            return None, None
        return tpl.replace("${arch}", ARCH_BITS_TAG), "legacy"
    return None, None


def extract_natives(jar_path: Path, native_dirs, label: str = "") -> int:
    """把 natives jar 里的原生文件解到所有目标目录（26.x 需要 java/jna/lwjgl/netty 分目录）。"""
    if isinstance(native_dirs, (str, Path)):
        native_dirs = [native_dirs]
    count = 0
    if not jar_path.exists():
        return 0
    try:
        with zipfile.ZipFile(jar_path, "r") as zf:
            for info in zf.infolist():
                name = info.filename
                if info.is_dir():
                    continue
                low = name.lower()
                if low.startswith("meta-inf/"):
                    continue
                if not (low.endswith(".dll") or low.endswith(".so") or low.endswith(".dylib")
                        or low.endswith(".jnilib")):
                    # 少数 natives jar 里带 exe/配置文件，照旧解出
                    if not (low.endswith(".exe") or low.endswith(".licence") or low.endswith(".txt")):
                        continue
                base = os.path.basename(name)
                for nd in native_dirs:
                    target = Path(nd) / base
                    try:
                        with zf.open(info) as src, open(target, "wb") as dst:
                            shutil.copyfileobj(src, dst)
                        count += 1
                    except Exception:
                        pass
    except Exception as e:  # noqa: BLE001
        print(c(f"[WARN] 解压 natives 失败 {jar_path.name}: {e}", YELLOW))
    if count and label:
        print(f"[NATIVE] 解出 {count} 个原生文件 <- {label}")
    return count


def natives_subdirs(ver_json: dict) -> list:
    """从 arguments.jvm 里提取 ${natives_directory}/xxx 的子目录名（26.x 新布局）。"""
    subs = set()
    for a in (ver_json.get("arguments") or {}).get("jvm") or []:
        if isinstance(a, str):
            for m in re.findall(r"\$\{natives_directory\}/([A-Za-z0-9_.-]+)", a):
                subs.add(m)
    return sorted(subs)


def prepare_libraries(mc_root: Path, libraries: list, native_dirs,
                      features: dict) -> tuple:
    """下载全部库、解压 natives、返回 (classpath列表, 错误列表)。"""
    if isinstance(native_dirs, (str, Path)):
        native_dirs = [native_dirs]
    cp = []
    errors = []
    skipped_rules = 0
    for lib in libraries:
        if not check_rules(lib.get("rules"), features):
            skipped_rules += 1
            continue

        cls_name, cls_kind = lib_to_classifier(lib)
        downloads = lib.get("downloads") or {}

        if cls_name:
            if not native_classifier_matches_arch(cls_name):
                continue
            info = None
            cls_map = downloads.get("classifiers") or {}
            if cls_name in cls_map:
                info = cls_map[cls_name]
            elif cls_kind == "modern":
                info = downloads.get("artifact")
            if not info:
                name = lib.get("name", "")
                rel = maven_path_from_name(name)
                if rel:
                    info = {
                        "path": rel,
                        "url": f"https://libraries.minecraft.net/{rel}",
                    }
            dst = mc_root / "libraries" / info["path"]
            ok = download_file(info["url"], dst, info.get("sha1"), info.get("size"),
                               [f"{MIRROR}/maven/{info['path']}"], quiet=True)
            if not ok:
                errors.append(f"{lib.get('name')} -> natives 下载失败")
                continue
            extract_natives(dst, native_dirs, lib.get("name", ""))
            continue

        art = downloads.get("artifact")
        if not art:
            rel = maven_path_from_name(lib.get("name", ""))
            if not rel:
                continue
            art = {"path": rel, "url": f"https://libraries.minecraft.net/{rel}"}
        dst = mc_root / "libraries" / art["path"]
        ok = download_file(art["url"], dst, art.get("sha1"), art.get("size"),
                           [f"{MIRROR}/maven/{art['path']}"], quiet=True)
        if not ok:
            errors.append(f"{lib.get('name')} -> 下载失败")
            continue
        cp.append(str(dst))

    if skipped_rules:
        print(f"[RULE] 因系统规则跳过 {skipped_rules} 个库")
    return cp, errors


def jar_has_mainclass(jar_path: Path) -> bool:
    if not jar_path.exists():
        return False
    try:
        with zipfile.ZipFile(jar_path, "r") as zf:
            names = set(zf.namelist())
        return "net/minecraft/client/main/Main.class" in names or \
               "net/minecraft/client/main/Main.class" in names
    except Exception:
        return False


# ===================== Assets =====================
def ensure_assets(mc_root: Path, ver_json: dict, skip_objects: bool, features: dict) -> None:
    ai = ver_json.get("assetIndex") or {}
    idx_id = ai.get("id")
    if not idx_id:
        print(c("[WARN] 版本 json 没有 assetIndex，跳过资源校验", YELLOW))
        return
    assets_dir = mc_root / "assets"
    idx_path = assets_dir / "indexes" / f"{idx_id}.json"
    if not idx_path.exists():
        url = ai.get("url")
        if url:
            ok = download_file(url, idx_path, ai.get("sha1"), ai.get("size"),
                               [f"{MIRROR}/indexes/{idx_id}.json"])
            if not ok:
                print(c(f"[WARN] 资源索引 {idx_id}.json 下载失败", YELLOW))
                return
    if skip_objects:
        print(c(f"[ASSETS] 已按设置跳过 objects 校验（索引 {idx_id} 已就绪）", YELLOW))
        return

    try:
        with open(idx_path, "r", encoding="utf-8") as f:
            idx = json.load(f)
    except Exception as e:  # noqa: BLE001
        print(c(f"[WARN] 资源索引解析失败: {e}", YELLOW))
        return

    objects = idx.get("objects") or {}
    if not objects:
        print(c(f"[WARN] 资源索引 {idx_id} 里没有 objects", YELLOW))
        return

    total = len(objects)
    missing = []
    for name, obj in objects.items():
        h = obj.get("hash") or ""
        if len(h) < 4:
            continue
        rel = h[:2] + "/" + h
        p = assets_dir / "objects" / rel
        if not p.exists() or p.stat().st_size != int(obj.get("size") or 0):
            missing.append((name, h, obj.get("size")))

    if not missing:
        print(f"[ASSETS] 索引 {idx_id}：{total} 个资源全部就位")
        return

    print(f"[ASSETS] 索引 {idx_id}：缺 {len(missing)}/{total} 个资源，开始补全...")
    fail = 0
    for i, (name, h, size) in enumerate(missing, 1):
        rel = h[:2] + "/" + h
        dst = assets_dir / "objects" / rel
        ok = download_file(f"https://resources.download.minecraft.net/{rel}", dst, h, size,
                           [f"{MIRROR}/assets/{rel}"], quiet=True)
        if not ok:
            fail += 1
        if i % 200 == 0:
            print(f"  ...{i}/{len(missing)}")
    if fail:
        print(c(f"[ASSETS] 仍有 {fail} 个资源下载失败（可能影响贴图/语言）", YELLOW))
    else:
        print(c(f"[ASSETS] 补全完成", GREEN))


# ===================== 组装启动命令 =====================
def offline_uuid(name: str) -> str:
    h = hashlib.md5(("OfflinePlayer:" + name).encode("utf-8")).hexdigest()
    return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


def build_gamedir(mc_root: Path, ver_id: str) -> Path:
    """PCL 风格版本隔离：游戏目录 = versions/<版本>。"""
    return mc_root / "versions" / ver_id


def launch(cfg: dict, version_id: str = None, skip_assets: bool = False,
           dry_run: bool = False, wait_seconds: int = 0,
           keep_natives: bool = False, java_override: str = None,
           features_override: dict = None) -> int:
    version_id = (version_id or cfg.get("VERSION_ID") or "").strip()
    if not version_id:
        raise RuntimeError("没有指定版本号")

    mc_root = Path(cfg["MC_ROOT"].strip().strip('"')).expanduser()
    if not mc_root.is_dir():
        raise RuntimeError(f"MC 根目录不存在：{mc_root}")

    gamedir = build_gamedir(mc_root, version_id)
    if not gamedir.is_dir():
        raise RuntimeError(f"版本目录不存在：{gamedir}")

    username = (cfg.get("USERNAME") or "PyMCUser").strip() or "PyMCUser"
    features = dict(features_override or {})

    print(f"\n=============== 启动 {version_id} ===============")
    print(f"[PATH] MC根目录 : {mc_root}")
    print(f"[PATH] 游戏目录 : {gamedir}")

    # ---- 1. 版本 JSON
    ver_json = load_version_json(version_id, mc_root)
    main_class = ver_json.get("mainClass") or "net.minecraft.client.main.Main"
    print(f"[INFO] mainClass : {main_class}")
    print(f"[INFO] 版本类型   : {ver_json.get('type', 'release')}")

    # ---- 2. Java
    required = int((ver_json.get("javaVersion") or {}).get("majorVersion") or 8)
    forced = read_pcl_forced_java(mc_root, version_id)
    java = pick_java(java_override or cfg.get("JAVA_PATH"), required, forced)

    # ---- 3. 客户端 jar
    jar_path = gamedir / f"{version_id}.jar"
    client_dl = (ver_json.get("downloads") or {}).get("client") or {}
    if client_dl.get("url"):
        ok = download_file(client_dl["url"], jar_path, client_dl.get("sha1"), client_dl.get("size"),
                           [f"{MIRROR}/version/{version_id}/client"])
        if not ok and not jar_path.exists():
            raise RuntimeError(f"客户端 jar 下载失败：{jar_path}")
    if not jar_path.exists():
        raise RuntimeError(f"缺少客户端 jar：{jar_path}")

    # ---- 4. natives 目录（版本名可能带空格，做一次安全替换）
    tag = re.sub(r"[^A-Za-z0-9_.-]", "_", version_id)[:12]
    native_dir = Path(tempfile.mkdtemp(prefix=f"pymc_natives_{tag}_"))
    print(f"[NATIVE] 解压目录 : {native_dir}")

    try:
        # ---- 5. 库 & natives
        libraries = ver_json.get("libraries") or []
        # 26.x 起 natives 被拆成 <natives>/java、jna、lwjgl、netty 等子目录
        subs = natives_subdirs(ver_json)
        native_targets = [native_dir]
        if subs:
            for s in subs:
                d = native_dir / s
                d.mkdir(parents=True, exist_ok=True)
                native_targets.append(d)
            print(f"[NATIVE] 目录布局 : {', '.join(subs)}（26.x 多目录模式）")
        cp_libs, lib_errors = prepare_libraries(mc_root, libraries, native_targets, features)
        if lib_errors:
            print(c("[ERROR] 以下库缺失/下载失败：", RED))
            for e in lib_errors[:20]:
                print("   - " + e)
            if len(lib_errors) > 20:
                print(f"   ... 共 {len(lib_errors)} 个")
            raise RuntimeError("依赖库不完整，无法启动")

        dlls = [p.name for p in native_dir.iterdir() if p.is_file()]
        if not dlls:
            print(c("[WARN] natives 目录里没有任何原生文件，游戏很可能启动失败", YELLOW))
        else:
            print(f"[NATIVE] 共 {len(dlls)} 个原生文件，例如：{', '.join(sorted(dlls)[:6])}")
        for s in subs:
            sub_files = [p.name for p in (native_dir / s).iterdir() if p.is_file()]
            print(f"[NATIVE] {s}/ : {len(sub_files)} 个文件"
                  + (f"（{', '.join(sorted(sub_files)[:4])}）" if sub_files else ""))
            if not sub_files:
                print(c(f"[WARN] {s}/ 为空，26.x 可能需要它，游戏可能因缺原生库退出", YELLOW))

        # ---- 6. 客户端 jar 校验
        if not jar_has_mainclass(jar_path):
            print(c(f"[WARN] {jar_path.name} 中未找到 net/minecraft/client/main/Main.class", YELLOW))

        # ---- 7. 资源
        ensure_assets(mc_root, ver_json, skip_assets, features)

        # ---- 8. 日志配置
        jvm_prefix = []
        logging_client = ((ver_json.get("logging") or {}).get("client") or {})
        log_file = logging_client.get("file") or {}
        if log_file.get("url"):
            log_id = log_file.get("id") or "client.xml"
            log_dst = mc_root / "assets" / "log_configs" / log_id
            if download_file(log_file["url"], log_dst, log_file.get("sha1"), log_file.get("size"),
                             [f"{MIRROR}/assets/{log_file.get('sha1','')[:2]}/{log_file.get('sha1','')}"],
                             quiet=True):
                arg = (logging_client.get("argument") or "-Dlog4j.configurationFile=${path}")
                jvm_prefix.append(arg.replace("${path}", str(log_dst)))

        # ---- 9. 占位符
        asset_index_id = (ver_json.get("assetIndex") or {}).get("id") or version_id
        cp = os.pathsep.join(cp_libs + [str(jar_path)])
        var_map = {
            "${auth_player_name}": username,
            "${auth_uuid}": offline_uuid(username),
            "${auth_access_token}": "0",
            "${auth_session}": "0",
            "${auth_xuid}": "",
            "${clientid}": "",
            "${user_type}": "legacy",
            "${user_properties}": "{}",
            "${version_name}": version_id,
            "${version_type}": ver_json.get("type", "release"),
            "${game_directory}": str(gamedir),
            "${game_assets}": str(mc_root / "assets" / "virtual" / "legacy"),
            "${assets_root}": str(mc_root / "assets"),
            "${assets_index_name}": asset_index_id,
            "${natives_directory}": str(native_dir),
            "${library_directory}": str(mc_root / "libraries"),
            "${classpath}": cp,
            "${classpath_separator}": os.pathsep,
            "${launcher_name}": "pymc",
            "${launcher_version}": "1.1",
            "${resolution_width}": "854",
            "${resolution_height}": "480",
        }

        # ---- 10. JVM 参数
        raw_jvm = (ver_json.get("arguments") or {}).get("jvm") or []
        jvm_from_json = expand_args(raw_jvm, features)
        jvm_from_json = replace_tokens(jvm_from_json, var_map)
        jvm_from_json = dedup_args(jvm_from_json)

        if jvm_from_json:
            # 去掉 JSON 里的 -cp / classpath（我们自己保证唯一且顺序正确）
            cleaned = []
            i = 0
            while i < len(jvm_from_json):
                t = jvm_from_json[i]
                if t == "-cp" or t == "-classpath":
                    i += 2
                    continue
                if t.startswith("-cp=") or t.startswith("-classpath="):
                    i += 1
                    continue
                cleaned.append(t)
                i += 1
            jvm_args = cleaned[:]
        else:
            jvm_args = []

        if not any(a.startswith("-Djava.library.path") for a in jvm_args):
            jvm_args.insert(0, f"-Djava.library.path={native_dir}")
        mem = []
        if cfg.get("XMS"):
            mem.append(f"-Xms{cfg['XMS'].strip()}")
        if cfg.get("XMX"):
            mem.append(f"-Xmx{cfg['XMX'].strip()}")
        jvm_args = jvm_prefix + mem + jvm_args

        # ---- 11. 游戏参数
        raw_game = (ver_json.get("arguments") or {}).get("game") or []
        legacy_line = ver_json.get("minecraftArguments")
        if raw_game:
            game_args = replace_tokens(expand_args(raw_game, features), var_map)
        elif legacy_line:
            game_args = replace_tokens(split_legacy_args(legacy_line), var_map)
        else:
            # 极端兜底（例如只有 mainClass 的破损 json）
            game_args = [
                "--username", username, "--version", version_id,
                "--gameDir", str(gamedir), "--assetsDir", str(mc_root / "assets"),
                "--assetIndex", asset_index_id,
                "--uuid", var_map["${auth_uuid}"], "--accessToken", "0",
                "--userType", "legacy", "--userProperties", "{}",
            ]
        game_args = dedup_args(game_args)
        if not any(a == "--gameDir" for a in game_args):
            game_args = ["--gameDir", str(gamedir)] + game_args

        cmd = [str(java)] + jvm_args + ["-cp", cp, main_class] + game_args

        # ---- 12. 输出
        print("\n[JAVA] " + str(java))
        print(f"[CP]   classpath 共 {len(cp_libs) + 1} 项")
        print("[CMD]  启动命令：")
        i = 0
        while i < len(cmd):
            part = cmd[i]
            if part == "-cp":
                print(f"       -cp <classpath，共 {len(cp_libs) + 1} 项>")
                i += 2
                continue
            if " " in part:
                print(f'       "{part}"')
            else:
                print(f"       {part}")
            i += 1

        if dry_run:
            print(c("\n[DRY-RUN] 仅自检，不启动游戏。", CYAN))
            return 0

        # ---- 13. 启动
        hide = cfg_bool(cfg.get("HIDE_GAME_CONSOLE"))
        print(c("\n启动游戏中...\n", GREEN))
        code = run_process(cmd, gamedir, hide, wait_seconds)
        print(f"\n[EXIT] 游戏进程退出码：{code}")
        if code != 0:
            sig = code - 2 ** 32 if code > 2 ** 31 else code   # Windows 无符号退出码转有符号
            print(c(f"[HINT] 启动失败常见原因（退出码 {sig}）：", YELLOW))
            if sig == -3:
                print("  → 原生库(lwjgl.dll 等)没能加载：检查 natives 目录是否被正确解压/传入")
                print("  → 也常见于 Java 版本太旧，26.x 必须 Java 25")
            print("  1) Java 版本不匹配（1.8.9→8，1.13.2→8，1.17+→17，1.20.5+→21，26.x→25）")
            print("  2) 依赖库/资源下载不完整（重跑一次；或看上面 [FAIL] 行）")
            print("  3) 模组冲突或模组缺失（逐个移出 mods 排查）")
            print(f"  崩溃报告：{gamedir / 'crash-reports'}；日志：{gamedir / 'logs' / 'latest.log'}")
        return code
    finally:
        if keep_natives:
            print(f"[NATIVE] 保留 natives 目录：{native_dir}")
        else:
            shutil.rmtree(native_dir, ignore_errors=True)


def run_process(cmd: list, cwd: Path, hide: bool, wait_seconds: int) -> int:
    flags = 0
    if os.name == "nt":
        flags = CREATE_NO_WINDOW if hide else 0
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=flags,
        bufsize=0,
    )

    stop_flag = threading.Event()

    def reader():
        try:
            buf = b""
            while True:
                chunk = proc.stdout.readline()
                if not chunk:
                    break
                buf += chunk
                # 逐行输出，保留原始内容
                text = safe_decode(buf)
                buf = b""
                for line in text.splitlines():
                    print(line)
        except Exception:
            pass

    t = threading.Thread(target=reader, daemon=True)
    t.start()

    start = time.time()
    killed_by_test = False
    try:
        while proc.poll() is None:
            time.sleep(0.2)
            if wait_seconds and (time.time() - start) > wait_seconds:
                killed_by_test = True
                print(c(f"\n[TEST] 已运行 {wait_seconds}s，按测试要求结束进程", YELLOW))
                proc.terminate()
                time.sleep(2)
                if proc.poll() is None:
                    proc.kill()
                break
    except KeyboardInterrupt:
        print(c("\n[中断] 正在结束游戏进程...", YELLOW))
        proc.terminate()
        try:
            proc.wait(5)
        except Exception:
            proc.kill()
    finally:
        stop_flag.set()
        t.join(timeout=3)
        try:
            proc.wait(timeout=10)
        except Exception:
            pass
    if killed_by_test:
        return 0
    return proc.returncode if proc.returncode is not None else -1


# ===================== 菜单 =====================
def list_local_versions(mc_root: Path) -> list:
    vdir = mc_root / "versions"
    if not vdir.is_dir():
        return []
    out = []
    for d in sorted(vdir.iterdir()):
        if d.is_dir() and (d / f"{d.name}.json").exists():
            out.append(d.name)
    return out


def menu(cfg) -> str:
    while True:
        os.system("cls" if os.name == "nt" else "clear")
        root = Path(cfg["MC_ROOT"])
        locals_ = list_local_versions(root)
        print("==========================================")
        print("        PYMC 老式启动器控制台菜单")
        print("==========================================")
        print(f"  01 - 启动游戏（当前版本：{cfg['VERSION_ID']}）")
        print("  02 - 修改版本号")
        print("  03 - 修改JAVA路径（留空=自动选择）")
        print("  04 - 修改MC根目录")
        print("  05 - 修改内存 Xms/Xmx")
        print("  06 - 列出线上版本列表")
        print("  07 - 启动游戏【跳过Assets资源校验】")
        print(f"  08 - 切换游戏窗口隐藏[{cfg['HIDE_GAME_CONSOLE']}]")
        print(f"  09 - 修改离线用户名[{cfg['USERNAME']}]")
        print("  10 - 列出本地版本（含 Java 需求）")
        print("  11 - 环境自检（不启动游戏）")
        print("  00 - 退出程序")
        print("==========================================")
        sel = input("请输入选项数字 > ").strip()

        if sel == "00":
            sys.exit(0)
        elif sel == "02":
            if locals_:
                print("本地版本：" + "、".join(locals_))
            cfg["VERSION_ID"] = input("输入新版本ID：").strip() or cfg["VERSION_ID"]
            save_cfg(cfg)
        elif sel == "03":
            p = input("输入 java.exe 完整路径（留空=每次自动选择）：").strip().strip('"\'')
            cfg["JAVA_PATH"] = p
            save_cfg(cfg)
        elif sel == "04":
            p = input("输入MC根目录：").strip().strip('"\'')
            cfg["MC_ROOT"] = p
            save_cfg(cfg)
        elif sel == "05":
            cfg["XMS"] = input("Xms：").strip() or cfg["XMS"]
            cfg["XMX"] = input("Xmx：").strip() or cfg["XMX"]
            save_cfg(cfg)
        elif sel == "08":
            cfg["HIDE_GAME_CONSOLE"] = "False" if cfg_bool(cfg["HIDE_GAME_CONSOLE"]) else "True"
            save_cfg(cfg)
        elif sel == "09":
            cfg["USERNAME"] = input("输入离线用户名：").strip() or cfg["USERNAME"]
            save_cfg(cfg)
        elif sel == "06":
            print("[INFO] 拉取版本清单...")
            try:
                mf = fetch_manifest()
                for v in mf["versions"][:30]:
                    print(f"  {v['id']} | {v['type']}")
            except Exception as e:  # noqa: BLE001
                print(c(f"[ERROR] {e}", RED))
            input("回车返回菜单")
        elif sel == "10":
            if not locals_:
                print("本地没有可用版本")
            for name in locals_:
                req = "?"
                try:
                    js = load_version_json(name, root)
                    req = (js.get("javaVersion") or {}).get("majorVersion", "?")
                except Exception:
                    pass
                print(f"  {name:<28} Java>={req}")
            input("回车返回菜单")
        elif sel == "11":
            v = cfg["VERSION_ID"]
            print(f"\n[自检] 版本 {v}")
            try:
                launch(cfg, v, skip_assets=cfg_bool(cfg.get("SKIP_ASSETS")), dry_run=True)
            except Exception as e:  # noqa: BLE001
                print(c(f"[自检失败] {e}", RED))
            input("\n回车返回菜单")
        elif sel == "01":
            return "launch"
        elif sel == "07":
            return "launch_skip_assets"
        else:
            print("无效选项")
            time.sleep(0.6)


def main():
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--version", "-v", default=None, help="直接启动指定版本（走非交互模式）")
    parser.add_argument("--dry-run", action="store_true", help="只做环境自检，不启动游戏")
    parser.add_argument("--skip-assets", action="store_true", help="跳过 Assets objects 校验")
    parser.add_argument("--wait", type=int, default=0, help="运行 N 秒后自动结束（测试用）")
    parser.add_argument("--keep-natives", action="store_true", help="保留临时 natives 目录")
    parser.add_argument("--java", default=None, help="临时指定 java.exe 路径")
    parser.add_argument("--no-color", action="store_true", help="关闭彩色输出")
    args = parser.parse_args()

    global NO_COLOR
    if args.no_color:
        NO_COLOR = True
    else:
        _enable_ansi()

    cfg = load_cfg()

    if args.version:
        skip = args.skip_assets
        try:
            code = launch(cfg, args.version, skip_assets=skip, dry_run=args.dry_run,
                          wait_seconds=args.wait, keep_natives=args.keep_natives,
                          java_override=args.java)
            return code
        except Exception as e:  # noqa: BLE001
            print(c(f"[ERROR] {e}", RED))
            return 1

    while True:
        action = menu(cfg)
        if action == "launch":
            skip = False
        else:
            skip = True
        cfg = load_cfg()
        try:
            launch(cfg, cfg["VERSION_ID"], skip_assets=skip, dry_run=False,
                  wait_seconds=0, keep_natives=False)
        except Exception as e:  # noqa: BLE001
            print(c(f"\n[ERROR] 启动失败：{e}", RED))
        input("\n按回车返回菜单")


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass
    try:
        sys.exit(main() or 0)
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception:
        traceback.print_exc()
        try:
            input("\n按回车关闭窗口 >>>")
        except Exception:
            pass

