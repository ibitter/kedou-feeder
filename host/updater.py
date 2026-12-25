"""updater.py - 从公开仓 GitHub Releases 检查并下载新版固件 / 助手

数据源：ibitter/kedou-feeder 的 Release（公开仓库，API 无需 token）。
Release 资产约定：
    feeder_image.hex            固件合并镜像
    SHA256SUMS.txt              固件校验
    PhotonFeederAssistant.exe   助手安装本体（单文件 EXE）
    app_manifest.json           {"app_version": "1.5.0"}

只使用标准库 urllib，不引入 requests 依赖。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

REPO = "ibitter/kedou-feeder"
API_LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{REPO}/releases"

FW_HEX = "feeder_image.hex"
FW_SUMS = "SHA256SUMS.txt"
APP_EXE = "PhotonFeederAssistant.exe"
APP_MANIFEST = "app_manifest.json"

HTTP_TIMEOUT = 15          # 元数据请求
DOWNLOAD_TIMEOUT = 90      # EXE / HEX 下载
SPEED_TIMEOUT = 6          # 延迟检测单次超时

# 访问方式只有两种：direct=直连 GitHub；mirror=镜像加速。
# 镜像源分两类：
#   jsDelivr（cdn./fastly.jsdelivr.net）：按 gh/<repo>@main/<路径> 提供【仓库内】文件，
#     不能代理 Release 附件，因此发布流程会把固件一并提交到公开仓 dist/；
#   自定义 gh-proxy 前缀：直接代理 GitHub 原始 URL（含 Release 附件）。
MODES = ("direct", "mirror")
MIRROR_SOURCES = ("cdn.jsdelivr.net", "fastly.jsdelivr.net", "custom")
DEFAULT_CUSTOM_MIRROR = "https://gh-proxy.com/"
CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".photon_feeder_assistant.json")
_config = {"mode": "direct", "source": "cdn.jsdelivr.net",
           "custom": DEFAULT_CUSTOM_MIRROR}

# Release 附件名 → 公开仓 git 内的路径（jsDelivr 只能读 git 树）
GIT_PATHS = {
    FW_HEX: "dist/feeder_image.hex",
    FW_SUMS: "dist/SHA256SUMS.txt",
    APP_MANIFEST: "dist/app_manifest.json",
    APP_EXE: "dist/Photon飞达管理助手.exe",
}
PROBE_RAW = f"https://raw.githubusercontent.com/{REPO}/main/README.md"


def configure(mode: str = "direct", source: str = "cdn.jsdelivr.net",
              custom: str = "") -> None:
    """设置访问方式（内存生效，save_config() 可持久化）。"""
    if mode not in MODES:
        raise ValueError(f"未知访问方式：{mode}")
    if source not in MIRROR_SOURCES:
        raise ValueError(f"未知镜像源：{source}")
    _config["mode"] = mode
    _config["source"] = source
    _config["custom"] = (custom or DEFAULT_CUSTOM_MIRROR).strip()


def get_config() -> dict:
    return dict(_config)


def load_config() -> None:
    """读取上次设置；兼容旧版（system/http → direct，mirror 前缀 → custom）。"""
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return
    mode = cfg.get("mode", "direct")
    if mode not in MODES:                    # 旧配置 system/http 等一律按直连处理
        mode = "direct"
    custom = cfg.get("custom") or cfg.get("mirror") or DEFAULT_CUSTOM_MIRROR
    try:
        configure(mode, cfg.get("source", "cdn.jsdelivr.net"), custom)
    except ValueError:
        pass


def save_config() -> None:
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(_config, f, ensure_ascii=False, indent=2)
    except OSError:
        pass                       # 写不进配置不影响本次使用


def jsdelivr_url(prefix: str, git_path: str, ref: str = "main") -> str:
    """jsDelivr 仓库文件地址；中文路径需要 URL 编码。

    下载用 Release tag 作 ref：tag 快照不受后续 main 强推影响，版本一一对应。
    """
    from urllib.parse import quote
    return f"{prefix.rstrip('/')}/gh/{REPO}@{ref}/{quote(git_path)}"


def download_url(release: dict, name: str) -> str | None:
    """按当前访问方式给出某个附件的实际下载地址。"""
    raw = asset_url(release, name)
    if _config["mode"] == "direct":
        return raw
    if _config["source"] == "custom":
        return (_config["custom"].rstrip("/") + "/" + raw) if raw else None
    # jsDelivr：只能读 git 树，没有对应仓库路径的附件无法走镜像
    git_path = GIT_PATHS.get(name)
    if not git_path:
        return raw
    # 统一取 main 快照：公开仓由 sync-public 单提交强推，dist/ 里始终是
    # 最新助手与最新固件；Release tag 快照可能是助手功能加入前的旧提交
    return jsdelivr_url(f"https://{_config['source']}", git_path, "main")


def probe_url(mode: str, source: str = "cdn.jsdelivr.net", custom: str = "") -> str:
    """延迟检测用的小文件地址（公开仓 README，几 KB）。"""
    if mode == "direct":
        return PROBE_RAW
    if source == "custom":
        return (custom or DEFAULT_CUSTOM_MIRROR).rstrip("/") + "/" + PROBE_RAW
    return jsdelivr_url(f"https://{source}", "README.md")


def measure_latency(mode: str, source: str = "cdn.jsdelivr.net", custom: str = "",
                    timeout: int = SPEED_TIMEOUT) -> int | None:
    """GET 探针文件并计时，返回毫秒；失败/超时返回 None。"""
    import time
    url = probe_url(mode, source, custom)
    start = time.perf_counter()
    try:
        data = _http_get(url, timeout=timeout)
    except UpdateError:
        return None
    if not data:
        return None
    return int((time.perf_counter() - start) * 1000)


class UpdateError(Exception):
    """网络、资产缺失、校验失败等统一异常。"""


# ---------------- 基础 HTTP ----------------
def _http_get(url: str, timeout: int = HTTP_TIMEOUT) -> bytes:
    # 元数据 API 始终直连 api.github.com；下载地址由 download_url() 决定
    req = urllib.request.Request(url, headers={
        "User-Agent": "PhotonFeederAssistant",
        "Accept": "application/vnd.github+json",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            raise UpdateError(
                f"HTTP 403（多为 GitHub API 限流，未登录每小时 60 次）：{url}") from exc
        raise UpdateError(f"服务器返回 HTTP {exc.code}：{url}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise UpdateError(f"网络请求失败：{exc}") from exc


def get_latest_release() -> dict:
    """最新 Release 的完整 JSON（tag_name / assets / body ...）。"""
    return json.loads(_http_get(API_LATEST).decode("utf-8"))


# ---------------- 免 API 回退：直接读公开仓版本清单 ----------------
def manifest_candidates() -> list[str]:
    """版本清单的候选地址，按当前访问方式排序，其余作兜底。

    公开仓 dist/app_manifest.json 由 sync-public 生成，包含助手与固件版本，
    有了它就不必调用有调用额度限制的 GitHub API。
    """
    js = [f"https://{s}/gh/{REPO}@main/dist/app_manifest.json"
          for s in ("cdn.jsdelivr.net", "fastly.jsdelivr.net")]
    raw = f"https://raw.githubusercontent.com/{REPO}/main/dist/app_manifest.json"
    latest = f"https://github.com/{REPO}/releases/latest/download/app_manifest.json"
    custom = _config["custom"].rstrip("/") + "/" + raw
    if _config["mode"] == "mirror":
        if _config["source"] == "custom":
            ordered = [custom] + js + [raw, latest]
        else:
            first = f"https://{_config['source']}/gh/{REPO}@main/dist/app_manifest.json"
            ordered = [first] + [u for u in js if u != first] + [raw, latest]
    else:
        # 公开仓 main 清单由 sync-public 生成、更新最及时；
        # Release 附件里的清单可能是旧发布留下的，放最后兜底
        ordered = js + [raw, latest]
    seen, out = set(), []
    for u in ordered:                       # 去重保持顺序
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def synthetic_release(manifest: dict) -> dict:
    """用版本清单拼出 Release 结构（资产 URL 按 GitHub 固定规则推导）。"""
    tag = f"fw-v{manifest.get('firmware', '')}"
    assets = [{"name": name,
               "browser_download_url":
                   f"https://github.com/{REPO}/releases/download/{tag}/{name}"}
              for name in (FW_HEX, FW_SUMS, APP_EXE, APP_MANIFEST)]
    return {"tag_name": tag, "assets": assets, "synthetic": True,
            "_manifest": manifest}


def get_release_with_fallback() -> tuple[dict, str]:
    """优先走 GitHub API；限流/失败时改读公开仓版本清单。

    返回 (release, 来源描述)。
    """
    try:
        return get_latest_release(), "GitHub API"
    except (UpdateError, ValueError) as api_err:
        last_err: Exception = api_err
        for url in manifest_candidates():
            try:
                man = json.loads(_http_get(url).decode("utf-8"))
                if man.get("firmware"):
                    return synthetic_release(man), f"公开仓清单（{url.split('/')[2]}）"
            except Exception as exc:               # 继续尝试下一条线路
                last_err = exc
        raise UpdateError(f"无法获取版本信息：{last_err}") from last_err


def asset_url(release: dict, name: str) -> str | None:
    for a in release.get("assets", []):
        if a.get("name") == name:
            return a.get("browser_download_url")
    return None


# ---------------- 版本号 ----------------
def fw_version_of(release: dict) -> str:
    """tag `fw-v3.8` → `3.8`。"""
    tag = release.get("tag_name", "")
    m = re.search(r"fw-v(\d+(?:\.\d+)*)", tag)
    return m.group(1) if m else tag


def parse_version(text: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", text or "")
    return tuple(int(n) for n in nums) if nums else (0,)


def is_newer(remote: str, current: str) -> bool:
    """remote 版本是否比 current 新（按数字段逐位比较）。"""
    if not remote:
        return False
    r, c = parse_version(remote), parse_version(current)
    length = max(len(r), len(c))
    r += (0,) * (length - len(r))
    c += (0,) * (length - len(c))
    return r > c


# ---------------- 固件 ----------------
def parse_sha256(sums_text: str, filename: str = FW_HEX) -> str | None:
    """从 SHA256SUMS.txt 里取某个文件的哈希。"""
    for line in sums_text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[-1].lstrip("*") == filename:
            return parts[0]
    return None


def _sha256_of_sums(release: dict, names: tuple[str, ...], what: str) -> str:
    """从 SHA256SUMS.txt 取某个文件的哈希；取不到就拒绝，绝不静默跳过校验。"""
    sums_url = download_url(release, FW_SUMS)
    if not sums_url:
        raise UpdateError(f"该 Release 没有 SHA256SUMS.txt，无法校验{what}，已拒绝下载")
    text = _http_get(sums_url).decode("utf-8", "replace")
    for name in names:
        expected = parse_sha256(text, name)
        if expected:
            return expected
    raise UpdateError(f"SHA256SUMS.txt 中没有{what}的校验值，已拒绝下载")


def download_firmware(release: dict, dest_dir: str | None = None) -> tuple[str, str]:
    """下载固件并强制校验 SHA256，返回 (hex 路径, 固件版本号)。"""
    hex_url = download_url(release, FW_HEX)
    if not hex_url:
        raise UpdateError("该 Release 没有 feeder_image.hex 资产")
    dest_dir = dest_dir or tempfile.mkdtemp(prefix="photon_fw_")
    data = _http_get(hex_url, timeout=DOWNLOAD_TIMEOUT)

    expected = _sha256_of_sums(release, (FW_HEX,), "固件")
    actual = hashlib.sha256(data).hexdigest()
    if actual.lower() != expected.lower():
        raise UpdateError("固件 SHA256 校验失败，文件已丢弃，请重新下载")

    path = os.path.join(dest_dir, FW_HEX)
    with open(path, "wb") as f:
        f.write(data)
    return path, fw_version_of(release)


# ---------------- 助手自更新 ----------------
def get_app_manifest(release: dict) -> dict:
    url = download_url(release, APP_MANIFEST)
    if not url:
        raise UpdateError("该 Release 没有 app_manifest.json（旧版本发布不含助手）")
    return json.loads(_http_get(url).decode("utf-8"))


def download_app(release: dict, dest_dir: str | None = None) -> str:
    url = download_url(release, APP_EXE)
    if not url:
        raise UpdateError("该 Release 没有 PhotonFeederAssistant.exe 资产")
    dest_dir = dest_dir or tempfile.mkdtemp(prefix="photon_app_")
    data = _http_get(url, timeout=DOWNLOAD_TIMEOUT)
    if len(data) < 1024 * 1024:            # 正常 EXE 约 10MB，防止把错误页当 EXE
        raise UpdateError("下载到的文件过小，疑似错误页，已取消更新")

    # 与固件同等对待：安装包会被替换并执行，必须校验哈希，缺失即拒绝
    expected = _sha256_of_sums(release, (APP_EXE, "Photon飞达管理助手.exe"), "助手安装包")
    actual = hashlib.sha256(data).hexdigest()
    if actual.lower() != expected.lower():
        raise UpdateError("助手安装包 SHA256 校验失败（可能被镜像篡改），已取消更新")

    path = os.path.join(dest_dir, APP_EXE)
    with open(path, "wb") as f:
        f.write(data)
    return path


def apply_app_update(new_exe: str) -> str:
    """生成并启动替换脚本：等本进程退出 → 覆盖 EXE → 重新启动助手。

    Windows 不能覆盖正在运行的 EXE，所以交给 cmd 批处理完成。
    返回 bat 路径；调用方随后应退出本进程。
    """
    if os.name != "nt":
        raise UpdateError("助手自更新目前只支持 Windows")
    if not getattr(sys, "frozen", False):
        raise UpdateError("源码运行不支持自更新，请用 git pull 更新后重新打包")
    target = os.path.abspath(sys.executable)
    bat = os.path.join(tempfile.gettempdir(), "photon_assistant_update.bat")
    lines = [
        "@echo off",
        f'set "SRC={new_exe}"',
        f'set "DST={target}"',
        "set /a N=0",
        ":retry",
        'move /y "%SRC%" "%DST%" >nul 2>&1',
        "if not errorlevel 1 goto done",
        "set /a N+=1",
        "if %N% GEQ 30 goto fail",
        "timeout /t 1 /nobreak >nul",
        "goto retry",
        ":done",
        'start "" "%DST%"',
        'del "%~f0"',
        "exit /b 0",
        ":fail",
        "echo Update failed: cannot replace %DST%",
        "pause",
    ]
    # cmd 批处理按系统 ANSI（中文 Windows 为 GBK）解析，路径里可能含中文
    with open(bat, "w", encoding="mbcs", newline="\r\n") as f:
        f.write("\n".join(lines))
    subprocess.Popen(
        ["cmd", "/c", bat],
        close_fds=True,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS,
    )
    return bat
