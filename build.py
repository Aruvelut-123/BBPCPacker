#!/usr/bin/env python3
"""BB+ Mod Linux 构建脚本（适用于 WSL 与 GitHub Actions）。

功能流程：
1. 读取 versions.json，从 GitHub / GameBanana 下载资源到 tmp/ 并解压到对应目录
2. 合并 TranslationFiles/MOD 与 TranslationFiles/pack 中的汉化文件
3. 以 versions.json 和 pack_version 为基准更新 pack/items.json 版本号
4. 自动替换语言文件中的版本号及 readme.txt 中的版本号与更新日志
5. 打包产出 [MINI].zip、[FULL].zip、[MOD].zip
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Iterable


ROOT = Path(__file__).resolve().parent
PACK_DIR = ROOT / "pack"
MOD_DIR = ROOT / "MOD"
TRANSLATION_DIR = ROOT / "TranslationFiles"

INSTALLER_CANDIDATES = {
    "windows": ("main.exe", "main-windows-x86.exe"),
    "linux": ("main.AppImage", "main.bin"),
    "darwin": ("main.app", "macos.zip"),
}
PACK_BASE_FILES = (
    "header.png",
    "left.png",
    "items.json",
    "LICENSE",
    "readme.txt",
    "icon.ico",
)
MINI_COMPONENTS = (
    "BBDevAPI",
    "BBPC",
    "WINBepInEx64",
    "WINBepInEx86",
    "LINUXBepInEx64",
    "LINUXBepInEx86",
    "MACBepInEx",
)
LANGUAGE_FILES = (
    MOD_DIR / "BALDI_Data/StreamingAssets/Modded/com.baymaxawa.bbpc/Language/English/BBPC_Subtitles.json",
    MOD_DIR / "BALDI_Data/StreamingAssets/Modded/com.baymaxawa.bbpc/Language/SChinese/BBPC_Subtitles.json",
    MOD_DIR / "BALDI_Data/StreamingAssets/Modded/com.baymaxawa.bbpc/Language/TChinese/BBPC_Subtitles.json",
    PACK_DIR / "BBPC/BALDI_Data/StreamingAssets/Modded/com.baymaxawa.bbpc/Language/English/BBPC_Subtitles.json",
    PACK_DIR / "BBPC/BALDI_Data/StreamingAssets/Modded/com.baymaxawa.bbpc/Language/SChinese/BBPC_Subtitles.json",
    PACK_DIR / "BBPC/BALDI_Data/StreamingAssets/Modded/com.baymaxawa.bbpc/Language/TChinese/BBPC_Subtitles.json",
)


def log_section(title: str) -> None:
    print(f"\n=== {title} ===")


def display_path(path: Path) -> str:
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def validate_version(value: str, label: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError(f"{label}不能为空")
    if not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z._+\-]*", value):
        raise ValueError(f"{label}包含非法字符: {value!r}")
    return value


def strip_v(version: str) -> str:
    return version.lstrip("vV").strip()


def normalize_rel_path(raw_path: str) -> Path:
    cleaned = raw_path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    if not cleaned:
        raise ValueError(f"路径不能为空: {raw_path!r}")
    candidate = Path(cleaned)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError(f"不安全的相对路径: {raw_path!r}")
    return candidate


def resolve_under_root(raw_path: str) -> Path:
    resolved = (ROOT / normalize_rel_path(raw_path)).resolve()
    resolved.relative_to(ROOT.resolve())
    return resolved


def require_paths(paths: Iterable[Path], label: str) -> list[Path]:
    resolved = list(paths)
    missing = [display_path(p) for p in resolved if not p.exists()]
    if missing:
        raise FileNotFoundError(f"缺少{label}: {', '.join(missing)}")
    return resolved


def read_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"JSON 顶层必须是对象: {path}")
    return data


def write_json(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, indent=4, ensure_ascii=False)
            f.write("\n")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def fetch_json(
    url: str, headers: dict[str, str] | None = None, retries: int = 3
) -> Any:
    req_headers = {"User-Agent": "BBPCPacker/1.0"}
    if headers:
        req_headers.update(headers)
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=req_headers)
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            if err.code in (401, 403, 404):
                raise
            last_error = err
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as err:
            last_error = err
        if attempt < retries:
            print(f"  [重试 {attempt}/{retries - 1}] 请求失败: {url} ({last_error})")
    assert last_error is not None
    raise last_error


def download_file(
    url: str,
    dest: Path,
    expected_size: int | None = None,
    force: bool = False,
    retries: int = 3,
) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if (
        not force
        and dest.is_file()
        and dest.stat().st_size > 0
        and (expected_size is None or dest.stat().st_size == expected_size)
    ):
        print(f"  [缓存] {dest.name}")
        return dest

    part = dest.with_name(dest.name + ".part")
    curl_bin = shutil.which("curl")
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        part.unlink(missing_ok=True)
        try:
            if curl_bin:
                subprocess.run(
                    [
                        curl_bin,
                        "-fsSL",
                        "--connect-timeout",
                        "30",
                        "--speed-time",
                        "30",
                        "--speed-limit",
                        "1024",
                        "-A",
                        "BBPCPacker/1.0",
                        "-o",
                        str(part),
                        url,
                    ],
                    check=True,
                )
            else:
                req = urllib.request.Request(url, headers={"User-Agent": "BBPCPacker/1.0"})
                with urllib.request.urlopen(req, timeout=120) as resp, part.open("wb") as out:
                    shutil.copyfileobj(resp, out, length=128 * 1024)
            size = part.stat().st_size
            if size == 0:
                raise IOError(f"下载文件为空: {dest.name}")
            if expected_size is not None and size != expected_size:
                raise IOError(f"下载大小不匹配 {dest.name}: 期望 {expected_size}, 实际 {size}")
            part.replace(dest)
            print(f"  [下载] {dest.name} ({size / 1024 / 1024:.2f} MiB)")
            return dest
        except Exception as err:
            part.unlink(missing_ok=True)
            last_error = err
            if attempt < retries:
                print(f"  [重试 {attempt}/{retries - 1}] 下载 {dest.name} 失败: {err}")
    assert last_error is not None
    raise last_error


def _probe_url_exists(url: str) -> bool:
    for method, extra_headers in (("HEAD", {}), ("GET", {"Range": "bytes=0-0"})):
        for attempt in range(3):
            req = urllib.request.Request(
                url,
                method=method,
                headers={"User-Agent": "BBPCPacker/1.0", **extra_headers},
            )
            try:
                with urllib.request.urlopen(req, timeout=20):
                    return True
            except urllib.error.HTTPError as err:
                if err.code in (403, 405) and method == "HEAD":
                    break
                if err.code == 404:
                    return False
                raise
            except (urllib.error.URLError, TimeoutError):
                if attempt == 2:
                    raise
    return False


def _github_direct_urls(
    repo: str, tags: list[str], req_names: list[str]
) -> dict[str, tuple[str, int | None, str]]:
    """Probe direct release asset URLs when GitHub REST API is rate-limited."""
    first = urllib.parse.quote(req_names[0])
    chosen_tag = next(
        (
            tag
            for tag in tags
            if _probe_url_exists(
                f"https://github.com/{repo}/releases/download/"
                f"{urllib.parse.quote(tag)}/{first}"
            )
        ),
        None,
    )
    if not chosen_tag:
        raise ValueError(f"无法定位 {repo} 的 Release 直链 ({', '.join(tags)})")
    return {
        name: (
            f"https://github.com/{repo}/releases/download/"
            f"{urllib.parse.quote(chosen_tag)}/{urllib.parse.quote(name)}",
            None,
            name,
        )
        for name in req_names
    }


def resolve_github_assets(
    item: dict[str, Any], github_token: str | None
) -> dict[str, tuple[str, int | None, str]]:
    repo = item["repo"]
    wanted = str(item["version"]).strip()
    stripped = strip_v(wanted)
    tags = [wanted, stripped if stripped != wanted else f"v{stripped}"]
    headers = {"Accept": "application/vnd.github+json"}
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"

    release_data: dict[str, Any] | None = None
    try:
        for tag in tags:
            try:
                release_data = fetch_json(
                    f"https://api.github.com/repos/{repo}/releases/tags/{tag}",
                    headers=headers,
                )
                break
            except urllib.error.HTTPError as err:
                if err.code != 404:
                    raise
        if release_data is None:
            for rel in fetch_json(
                f"https://api.github.com/repos/{repo}/releases?per_page=30",
                headers=headers,
            ):
                t = str(rel.get("tag_name", ""))
                if t == wanted or strip_v(t).lower() == stripped.lower():
                    release_data = rel
                    break
    except urllib.error.HTTPError as err:
        if err.code in (403, 429):
            print(f"  [提示] GitHub API 限流 ({err.code})，改用 Release 直链下载")
            return _github_direct_urls(repo, tags, list(item["files"].keys()))
        raise

    if release_data is None:
        raise ValueError(f"GitHub 仓库 {repo} 中找不到版本 {wanted!r}")

    assets = {
        a["name"]: a
        for a in release_data.get("assets", [])
        if isinstance(a, dict) and "name" in a
    }
    by_lower = {k.lower(): v for k, v in assets.items()}
    result: dict[str, tuple[str, int | None, str]] = {}
    for req_name in item["files"]:
        asset = assets.get(req_name) or by_lower.get(req_name.lower())
        if asset is None:
            raise FileNotFoundError(f"GitHub Release {repo}@{wanted} 缺少 {req_name!r}")
        result[req_name] = (
            asset["browser_download_url"],
            asset.get("size"),
            asset["name"],
        )
    return result


def resolve_gamebanana_assets(
    item: dict[str, Any],
) -> dict[str, tuple[str, int | None, str]]:
    gb_id = int(item["gb_id"])
    wanted = strip_v(str(item["version"]))
    files = fetch_json(
        f"https://gamebanana.com/apiv6/Mod/{gb_id}?_csvProperties=_aFiles"
    ).get("_aFiles", [])
    if not isinstance(files, list) or not files:
        raise ValueError(f"GameBanana Mod {gb_id} 没有可用文件")

    def _version_matches(entry: dict[str, Any]) -> bool:
        actual = strip_v(str(entry.get("_sVersion", "")))
        return actual.lower() == wanted.lower()

    def _same_name(name: str) -> list[dict[str, Any]]:
        return [
            f
            for f in files
            if str(f.get("_sFile", "")).lower() == name.lower()
        ]

    req_names = list(item["files"].keys())
    result: dict[str, tuple[str, int | None, str]] = {}
    for req_name in req_names:
        candidates = _same_name(req_name)
        if req_name.lower().endswith(".zipp"):
            candidates += _same_name(req_name[:-1])
        match = next((f for f in candidates if _version_matches(f)), None)
        if match is None and candidates:
            actual_versions = ", ".join(
                sorted({strip_v(str(f.get("_sVersion", ""))) or "(空)" for f in candidates})
            )
            raise ValueError(
                f"GameBanana Mod {gb_id} 文件 {req_name!r} 版本不匹配: "
                f"versions.json 要求 {wanted!r}，GameBanana 上为 {actual_versions!r}"
            )
        if match is None and len(req_names) == 1:
            match = next(
                (
                    f
                    for f in files
                    if _version_matches(f)
                ),
                None,
            )
        if match is None:
            available = ", ".join(
                f"{f.get('_sFile')}({f.get('_sVersion')})" for f in files[:6]
            )
            raise FileNotFoundError(
                f"GameBanana Mod {gb_id} 找不到版本 {wanted!r} 的文件 {req_name!r} "
                f"(最近文件: {available})"
            )

        size_raw = match.get("_nFilesize")
        size = int(size_raw) if isinstance(size_raw, int) and size_raw > 0 else None
        result[req_name] = (match["_sDownloadUrl"], size, match["_sFile"])
    return result


def _strip_layers_write(
    rel_posix: str, layers: int, dest_dir: Path, write_fn
) -> bool:
    parts = [p for p in rel_posix.replace("\\", "/").split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise ValueError(f"压缩包内存在非法路径: {rel_posix!r}")
    if len(parts) <= layers:
        return False
    target = (dest_dir / Path(*parts[layers:])).resolve()
    target.relative_to(dest_dir.resolve())
    target.parent.mkdir(parents=True, exist_ok=True)
    write_fn(target)
    return True


def extract_archive(archive_path: Path, dest_dir: Path, layers: int) -> int:
    dest_dir.mkdir(parents=True, exist_ok=True)
    with archive_path.open("rb") as f:
        magic = f.read(8)
    is_zip = magic.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"))
    is_7z = magic.startswith(b"7z\xbc\xaf\x27\x1c") or (
        not is_zip and archive_path.suffix.lower() == ".7z"
    )

    if not is_7z:
        count = 0
        with zipfile.ZipFile(archive_path, "r") as zf:
            for info in zf.infolist():
                if info.is_dir() or ((info.external_attr >> 16) & 0o170000) == 0o120000:
                    continue

                def _write_zip(target: Path, member: zipfile.ZipInfo = info) -> None:
                    with zf.open(member, "r") as src, target.open("wb") as dst:
                        shutil.copyfileobj(src, dst)
                    mode = (member.external_attr >> 16) & 0o777
                    if mode & 0o111:
                        os.chmod(target, mode | 0o644)

                if _strip_layers_write(info.filename, layers, dest_dir, _write_zip):
                    count += 1
        return count

    seven_zip = shutil.which("7z") or shutil.which("7zz")
    with tempfile.TemporaryDirectory(prefix="bbpc-7z-") as unpack_tmp:
        unpack_dir = Path(unpack_tmp)
        if seven_zip:
            subprocess.run(
                [seven_zip, "x", "-y", f"-o{unpack_dir}", str(archive_path)],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        else:
            import py7zr  # type: ignore[import-not-found]

            with py7zr.SevenZipFile(archive_path, mode="r") as archive:
                archive.extractall(path=unpack_dir)

        count = 0
        for file_path in sorted(unpack_dir.rglob("*")):
            if not file_path.is_file() or file_path.is_symlink():
                continue
            rel = file_path.relative_to(unpack_dir).as_posix()
            if _strip_layers_write(
                rel, layers, dest_dir, lambda t, s=file_path: shutil.copy2(s, t)
            ):
                count += 1
        return count


def fetch_and_stage_manifest(
    versions_file: Path,
    tmp_dir: Path,
    github_token: str | None,
    force_download: bool,
) -> dict[str, Any]:
    log_section("根据 versions.json 下载并部署文件")
    manifest = read_json(versions_file)
    items = manifest.get("items")
    if not isinstance(items, list):
        raise ValueError(f"{versions_file} 缺少 items 数组")

    tmp_dir.mkdir(parents=True, exist_ok=True)
    for item in items:
        name = str(item.get("name", "未命名组件"))
        version = str(item.get("version", ""))
        is_zipped = bool(item.get("is_zipped", False))
        layers = int(item.get("layers", 0))
        files_map = item.get("files", {})
        print(f"> {name} ({version})")

        if "repo" in item:
            resolved = resolve_github_assets(item, github_token)
        elif "gb_id" in item:
            resolved = resolve_gamebanana_assets(item)
        else:
            raise ValueError(f"{name} 既没有 repo 也没有 gb_id")

        for req_name, dest_list in files_map.items():
            url, size, actual_name = resolved[req_name]
            downloaded = download_file(
                url, tmp_dir / actual_name, expected_size=size, force=force_download
            )
            for raw_dest in dest_list:
                target = resolve_under_root(str(raw_dest))
                if is_zipped:
                    count = extract_archive(downloaded, target, layers)
                    if count == 0:
                        raise ValueError(f"{actual_name} 解压到 {display_path(target)} 后为空")
                    print(f"  [解压] {actual_name} (layers={layers}) -> {display_path(target)} ({count} 文件)")
                else:
                    if str(raw_dest).endswith(("/", "\\")):
                        target = target / actual_name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(downloaded, target)
                    if target.suffix.lower() in (".bin", ".appimage", ".sh"):
                        os.chmod(target, 0o755)
                    print(f"  [放置] {actual_name} -> {display_path(target)}")
    return manifest


def merge_translation_files() -> None:
    log_section("合并 TranslationFiles 汉化文件")
    if not TRANSLATION_DIR.is_dir():
        raise FileNotFoundError(f"找不到 TranslationFiles 目录: {TRANSLATION_DIR}")

    total = 0
    for sub in ("MOD", "pack"):
        src_root = TRANSLATION_DIR / sub
        if not src_root.is_dir():
            continue
        dst_root = ROOT / sub
        count = 0
        for src_file in sorted(src_root.rglob("*")):
            if not src_file.is_file():
                continue
            dst_file = dst_root / src_file.relative_to(src_root)
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, dst_file)
            count += 1
        total += count
        print(f"  {display_path(src_root)} -> {display_path(dst_root)} ({count} 文件)")
    if total == 0:
        raise RuntimeError("TranslationFiles 为空，请确认子模块已拉取")


def update_items_from_versions(
    items_path: Path, metadata_path: Path, versions_file: Path, pack_version: str
) -> None:
    """Update pack/items.json versions using versions.json and pack_version as baseline."""
    log_section("以 versions.json 为基准更新 pack/items.json")
    manifest = read_json(versions_file)
    dir_versions: dict[str, str] = {}
    for item in manifest.get("items", []):
        ver = strip_v(str(item.get("version", "")))
        if not ver:
            continue
        for dest_list in item.get("files", {}).values():
            for raw_dest in dest_list:
                parts = normalize_rel_path(str(raw_dest)).parts
                if len(parts) >= 2 and parts[0] == "pack" and not parts[1].endswith((".exe", ".bin", ".zip")):
                    dir_versions[parts[1]] = ver

    items_data = read_json(items_path)
    metadata = read_json(metadata_path)
    components = items_data.get("components", items_data.get("items"))
    if not isinstance(components, list):
        raise ValueError(f"组件配置缺少 components 数组: {items_path}")

    core_index = metadata.get("core_component_index", metadata.get("main_item"))
    changed = 0
    for idx, comp in enumerate(components):
        if not isinstance(comp, dict):
            continue
        cid = str(comp.get("component_id", comp.get("id", idx)))
        new_ver: str | None = None
        if idx == core_index:
            new_ver = pack_version
        else:
            candidates: list[str] = []
            vs = comp.get("version_source")
            if isinstance(vs, str) and vs:
                candidates.append(vs)
            for key in (
                "common_files",
                "windows_x64_files",
                "windows_x86_files",
                "linux_x64_files",
                "linux_x86_files",
                "macos_files",
            ):
                val = comp.get(key)
                if isinstance(val, list):
                    candidates.extend(str(x) for x in val)
            for ref in candidates:
                parts = normalize_rel_path(ref).parts
                if len(parts) >= 2 and parts[0] == "pack":
                    dir_name = parts[1][:-4] if parts[1].endswith(".zip") else parts[1]
                    if dir_name in dir_versions:
                        new_ver = dir_versions[dir_name]
                        break
        if new_ver is None:
            continue
        before = comp.get("version")
        if before != new_ver:
            comp["version"] = new_ver
            changed += 1
            print(f"  {cid}: {before or '未设置'} -> {new_ver}")
        else:
            print(f"  {cid}: {new_ver} (无变化)")

    if changed:
        write_json(items_path, items_data)


def update_local_content(version: str, update_log: str | None) -> None:
    log_section("更新语言文件与 readme")
    values = (
        f"BB+ Chinese Mod V{version}",
        f"汉化模组 V{version}",
        f"漢化模組 V{version}",
        f"BB+ Chinese Mod V{version}",
        f"汉化模组 V{version}",
        f"漢化模組 V{version}",
    )
    for path, val in zip(require_paths(LANGUAGE_FILES, "语言文件"), values):
        data = read_json(path)
        for item in data.get("items", []):
            if isinstance(item, dict) and item.get("key") == "BBPC_Menu_ModInfo":
                item["value"] = val
                write_json(path, data)
                break
        else:
            raise KeyError(f"语言文件中找不到 BBPC_Menu_ModInfo: {path}")

    log_text = update_log.strip() if update_log and update_log.strip() else f"- 更新至 v{version}"
    for readme in (PACK_DIR / "readme.txt", MOD_DIR / "readme.txt"):
        content = readme.read_text(encoding="utf-8")
        content = content.replace("{VERSION}", version)
        content, count = re.subn(
            r"(?m)^(当前版本:\s*).*$",
            lambda m: m.group(1) + version,
            content,
            count=1,
        )
        if count != 1:
            raise ValueError(f"找不到版本行: {readme}")
        if "{UPDATE_LOG}" in content:
            content = content.replace("{UPDATE_LOG}", log_text)
        else:
            content, log_count = re.subn(
                r"(?ms)(^更新内容:\s*\n).*?(?=\n注：|\n使用方法:|\Z)",
                lambda m: m.group(1) + log_text + "\n",
                content,
                count=1,
            )
            if log_count == 0 and update_log:
                raise ValueError(f"找不到更新内容区块: {readme}")
        readme.write_text(content, encoding="utf-8", newline="\n")
        print(f"  已更新 {display_path(readme)}")


def zip_directory(
    output_path: Path, directory: Path, *, include_root: bool = False
) -> int:
    files = sorted(
        (p for p in directory.rglob("*") if p.is_file()),
        key=lambda p: p.relative_to(directory).as_posix().casefold(),
    )
    if not files:
        raise ValueError(f"不能压缩空目录: {directory}")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = output_path.with_name(output_path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    base = directory.parent if include_root else directory
    try:
        with zipfile.ZipFile(
            tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9, allowZip64=True
        ) as zf:
            for p in files:
                zf.write(p, p.relative_to(base).as_posix())
        tmp.replace(output_path)
    finally:
        tmp.unlink(missing_ok=True)
    print(f"  [压缩] {output_path.name} ({len(files)} 文件)")
    return len(files)


def find_installers() -> list[tuple[str, Path]]:
    installers = [
        (sys_name, ROOT / name)
        for sys_name, names in INSTALLER_CANDIDATES.items()
        for name in names
        if (ROOT / name).exists()
    ]
    if not installers:
        raise FileNotFoundError("找不到任何安装器文件 (main.exe / main.bin / macos.zip)")
    return installers


def stage_uninstallers(
    systems: Iterable[str], items_metadata: dict[str, Any], stage: Path
) -> None:
    configs = items_metadata.get("uninstaller")
    if not isinstance(configs, dict):
        raise ValueError("pack/items.json 缺少 uninstaller 配置")
    for sys_name in sorted(set(systems)):
        cfg = configs.get(sys_name)
        if not isinstance(cfg, dict):
            raise ValueError(f"pack/items.json 缺少 uninstaller.{sys_name}")
        declared = cfg.get("source_file", cfg.get("file"))
        executable = cfg.get("installed_executable", cfg.get("executable"))
        rel_target = normalize_rel_path(str(declared))
        candidates = [ROOT / rel_target, ROOT / rel_target.name]
        if rel_target.suffix.lower() == ".zip":
            app_name = rel_target.with_suffix(".app").name
            candidates.extend((ROOT / app_name, PACK_DIR / app_name))
        src = next((p for p in candidates if p.exists()), None)
        if src is None:
            raise FileNotFoundError(f"找不到 {sys_name} 卸载器: {declared}")

        norm_exec = str(executable).replace("\\", "/").lstrip("/")
        if src.is_dir():
            if not (src.parent / norm_exec).is_file():
                raise FileNotFoundError(f"卸载器缺少可执行文件: {norm_exec}")
        elif rel_target.suffix.lower() == ".zip":
            with zipfile.ZipFile(src) as zf:
                names = {n.replace("\\", "/").lstrip("/") for n in zf.namelist()}
            if norm_exec not in names:
                raise FileNotFoundError(f"卸载器 ZIP 缺少可执行文件: {norm_exec}")

        dst = stage / rel_target
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            zip_directory(dst, src, include_root=True)
        else:
            shutil.copy2(src, dst)


def build_packages(
    game_version: str, pack_version: str, output_dir: Path
) -> list[Path]:
    log_section("开始打包发布压缩包")
    installers = find_installers()
    base_files = require_paths((PACK_DIR / name for name in PACK_BASE_FILES), "基础资源")
    require_paths((ROOT / "metadata.json", MOD_DIR), "构建输入")
    items_metadata = read_json(PACK_DIR / "items.json")

    mini_dirs = require_paths((PACK_DIR / n for n in MINI_COMPONENTS), "MINI 组件")
    mini_set = set(MINI_COMPONENTS)
    full_dirs = sorted(
        (p for p in PACK_DIR.iterdir() if p.is_dir() and p.name not in mini_set),
        key=lambda p: p.name.casefold(),
    )

    prefix = f"BB+ {game_version} v{pack_version}"
    outputs = [
        output_dir / f"{prefix} [MINI].zip",
        output_dir / f"{prefix} [FULL].zip",
        output_dir / f"{prefix} [MOD].zip",
    ]

    with tempfile.TemporaryDirectory(prefix=".bbplus-build-", dir=ROOT) as tmp_name:
        stage = Path(tmp_name) / "stage"
        stage_pack = stage / "pack"
        stage_pack.mkdir(parents=True)

        for _, inst_path in installers:
            shutil.copy2(inst_path, stage / inst_path.name)
        for base in base_files:
            shutil.copy2(base, stage_pack / base.name)
        stage_uninstallers((s for s, _ in installers), items_metadata, stage)

        metadata = read_json(ROOT / "metadata.json")
        metadata["version"] = pack_version
        write_json(stage / "metadata.json", metadata)

        for comp in mini_dirs:
            zip_directory(stage_pack / f"{comp.name}.zip", comp)
        zip_directory(outputs[0], stage)

        for comp in full_dirs:
            zip_directory(stage_pack / f"{comp.name}.zip", comp)
        zip_directory(outputs[1], stage)

        zip_directory(outputs[2], MOD_DIR)

    return outputs


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="BB+ Mod Linux 构建脚本")
    parser.add_argument("--game-version", default=os.environ.get("GAME_VERSION"))
    parser.add_argument("--pack-version", default=os.environ.get("PACK_VERSION"))
    parser.add_argument("--update-log", default=os.environ.get("UPDATE_LOG"))
    parser.add_argument("--update-log-file", type=Path)
    parser.add_argument("--versions-file", type=Path, default=ROOT / "versions.json")
    parser.add_argument("--tmp-dir", type=Path, default=ROOT / "tmp")
    parser.add_argument("--output-dir", type=Path, default=ROOT)
    parser.add_argument(
        "--github-token",
        default=os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"),
    )
    parser.add_argument("--force-download", action="store_true")
    parser.add_argument("--skip-download", action="store_true")
    parser.add_argument("--skip-translations", action="store_true")
    parser.add_argument("--skip-content-update", action="store_true")
    parser.add_argument("--clean-tmp", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    game_version = validate_version(
        args.game_version or input("请输入目标游戏版本: "), "游戏版本"
    )
    pack_version = validate_version(
        args.pack_version or input("请输入汉化包版本: "), "汉化包版本"
    )
    update_log = (
        args.update_log_file.read_text(encoding="utf-8")
        if args.update_log_file
        else args.update_log
    )

    tmp_dir = args.tmp_dir.resolve()
    versions_file = args.versions_file.resolve()
    output_dir = args.output_dir.resolve()

    if not args.skip_download:
        fetch_and_stage_manifest(
            versions_file, tmp_dir, args.github_token, args.force_download
        )
    if not args.skip_translations:
        merge_translation_files()

    update_items_from_versions(
        PACK_DIR / "items.json", ROOT / "metadata.json", versions_file, pack_version
    )
    if not args.skip_content_update:
        update_local_content(pack_version, update_log)

    outputs = build_packages(game_version, pack_version, output_dir)
    if args.clean_tmp and tmp_dir.exists():
        shutil.rmtree(tmp_dir)

    log_section("构建完成")
    for out in outputs:
        print(f"  - {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
