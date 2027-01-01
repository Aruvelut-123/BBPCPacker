#!/usr/bin/env python3
"""定时检查 versions.json 中各组件是否有新版本。

发现有新版本的组件时：
1. 下载旧版本与新版本文件（压缩包会解压），逐一比较其中的文本文件并生成 unified diff；
   二进制文件、新增文件、删除文件只记录路径与变更状态
2. 仅修改 versions.json 中该组件的 ``version`` 与 ``files`` 文件名键
3. 自动提交并推送到新分支，再用 gh 创建 PR
   PR 标题：``<组件名> 从 <旧版本> 更新到 <新版本>``
   PR 正文：更新日志（若有）+ 文件差异（若有）
4. 另外检查仓库 submodule 是否有更新，有则直接提交并推送到 main

用法：
    python3 check_updates.py                 # 检查全部组件，自动推分支并创建 PR
    python3 check_updates.py --dry-run       # 只检查并打印报告，不操作 git / PR
    python3 check_updates.py --only "Carnival Pack" --dry-run
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
import urllib.error
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import build as packer


ROOT = Path(__file__).resolve().parent
DEFAULT_VERSIONS_FILE = ROOT / "versions.json"

MAX_TEXT_FILE_BYTES = 2 * 1024 * 1024
MAX_CHANGELOG_CHARS = 12000
MAX_DIFF_PER_FILE_CHARS = 8000
MAX_TOTAL_DIFF_CHARS = 38000
MAX_PATHS_PER_SECTION = 300
MAX_BODY_CHARS = 62000


# ---------------------------------------------------------------------------
# 版本号处理
# ---------------------------------------------------------------------------

def strip_v(version: str) -> str:
    return str(version).strip().lstrip("vV")


def parse_version(version: str) -> tuple[int, ...]:
    """把版本号拆成整数元组用于比较，忽略前缀 v 和结尾多余的 0。"""
    numbers = [int(part) for part in re.split(r"[^0-9]+", strip_v(version)) if part]
    while len(numbers) > 1 and numbers[-1] == 0:
        numbers.pop()
    return tuple(numbers)


def is_newer(candidate: str, current: str) -> bool:
    candidate_tuple = parse_version(candidate)
    if not candidate_tuple:
        return False
    return candidate_tuple > parse_version(current)


def make_slug(text: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", str(text).strip()).strip("-._").lower()
    if not slug:
        slug = "component-" + hashlib.md5(str(text).encode("utf-8")).hexdigest()[:6]
    return slug[:48]


def _items_object_spans(text: str, start: int) -> list[tuple[int, int]]:
    """扫描 items 数组内每个顶层 JSON 对象的字符区间 (start, end)。"""
    spans: list[tuple[int, int]] = []
    index = start
    length = len(text)
    in_string = False
    escaped = False
    square_depth = 0
    curly_depth = 0
    object_start: int | None = None
    while index < length:
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        else:
            if char == '"':
                in_string = True
            elif char == "[":
                square_depth += 1
            elif char == "]":
                if square_depth == 0:
                    break
                square_depth -= 1
            elif char == "{":
                if square_depth == 0 and curly_depth == 0:
                    object_start = index
                if object_start is not None:
                    curly_depth += 1
            elif char == "}":
                if object_start is not None:
                    curly_depth -= 1
                    if curly_depth == 0:
                        spans.append((object_start, index + 1))
                        object_start = None
        index += 1
    return spans


def update_component_in_text(
    text: str,
    index: int,
    new_version: str,
    renamed_files: dict[str, str] | None = None,
) -> str:
    """仅更新指定组件对象的 version 与 files 中的文件名键，保留其余格式。"""
    items_match = re.search(r'"items"\s*:\s*\[', text)
    if not items_match:
        raise ValueError("versions.json 中找不到 items 数组")
    spans = _items_object_spans(text, items_match.end())
    if not 0 <= index < len(spans):
        raise ValueError(f"versions.json 中找不到第 {index} 个组件")
    start, end = spans[index]
    block = text[start:end]
    pattern = re.compile(r'("version"\s*:\s*)"(?:[^"\\]|\\.)*"')
    encoded = json.dumps(new_version, ensure_ascii=False)
    new_block, count = pattern.subn(lambda m: m.group(1) + encoded, block, count=1)
    if count != 1:
        raise ValueError(f"versions.json 第 {index} 个组件缺少 version 字段")

    for old_key, new_key in (renamed_files or {}).items():
        if old_key == new_key:
            continue
        old_encoded = json.dumps(old_key, ensure_ascii=False)
        new_encoded = json.dumps(new_key, ensure_ascii=False)
        key_pattern = re.compile(re.escape(old_encoded) + r'(\s*:)')
        new_block, key_count = key_pattern.subn(
            lambda m, encoded_key=new_encoded: encoded_key + m.group(1),
            new_block,
            count=1,
        )
        if key_count != 1:
            raise ValueError(
                f"versions.json 第 {index} 个组件中找不到文件键 {old_key!r}"
            )
    return text[:start] + new_block + text[end:]


# ---------------------------------------------------------------------------
# GitHub / GameBanana 最新版本查询
# ---------------------------------------------------------------------------

def github_headers(token: str | None) -> dict[str, str]:
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def fetch_github_releases(repo: str, token: str | None) -> list[dict[str, Any]]:
    releases = packer.fetch_json(
        f"https://api.github.com/repos/{repo}/releases?per_page=100",
        headers=github_headers(token),
    )
    if not isinstance(releases, list):
        raise ValueError(f"GitHub 仓库 {repo} 的 releases 返回格式异常")
    return [release for release in releases if isinstance(release, dict)]


def pick_latest_github_release(
    releases: list[dict[str, Any]],
) -> tuple[str | None, dict[str, Any] | None]:
    best: tuple[tuple[tuple[int, ...], int], str, dict[str, Any]] | None = None
    for order, release in enumerate(releases):
        if release.get("draft") or release.get("prerelease"):
            continue
        tag = str(release.get("tag_name", "")).strip()
        if not tag:
            continue
        version_tuple = parse_version(tag)
        if not version_tuple:
            continue
        key = (version_tuple, -order)
        if best is None or key > best[0]:
            best = (key, tag, release)
    if best is None:
        return None, None
    return best[1], best[2]


def find_github_release(
    repo: str,
    tag: str,
    releases: list[dict[str, Any]],
    token: str | None,
) -> dict[str, Any] | None:
    wanted = tag.strip()
    variants: list[str] = []
    for variant in (wanted, strip_v(wanted), "v" + strip_v(wanted), "V" + strip_v(wanted)):
        if variant and variant not in variants:
            variants.append(variant)
    for variant in variants:
        for release in releases:
            if str(release.get("tag_name", "")) == variant:
                return release
    for variant in variants:
        try:
            data = packer.fetch_json(
                f"https://api.github.com/repos/{repo}/releases/tags/"
                f"{urllib.parse.quote(variant, safe='')}",
                headers=github_headers(token),
            )
            if isinstance(data, dict):
                return data
        except urllib.error.HTTPError as err:
            if err.code == 404:
                continue
            raise
    return None


def _github_assets_by_name(release: dict[str, Any]) -> tuple[dict[str, dict], dict[str, dict]]:
    assets = [
        asset
        for asset in release.get("assets", [])
        if isinstance(asset, dict) and asset.get("name")
    ]
    exact = {asset["name"]: asset for asset in assets}
    lower = {asset["name"].lower(): asset for asset in assets}
    return exact, lower


def find_github_asset_by_name(release: dict[str, Any] | None, name: str) -> dict[str, Any] | None:
    if not release:
        return None
    exact, lower = _github_assets_by_name(release)
    return exact.get(name) or lower.get(name.lower())


def match_github_asset(
    req_name: str,
    old_tag: str,
    new_tag: str,
    new_release: dict[str, Any],
) -> dict[str, Any] | None:
    exact, lower = _github_assets_by_name(new_release)
    if req_name in exact:
        return exact[req_name]
    if req_name.lower() in lower:
        return lower[req_name.lower()]

    old_variants = sorted({old_tag, strip_v(old_tag)}, key=len, reverse=True)
    new_variants = sorted({new_tag, strip_v(new_tag)}, key=len, reverse=True)
    for old_variant in old_variants:
        if not old_variant or old_variant not in req_name:
            continue
        for new_variant in new_variants:
            substituted = req_name.replace(old_variant, new_variant)
            if substituted.lower() in lower:
                return lower[substituted.lower()]
    return None


def fetch_gamebanana_files(gb_id: int) -> list[dict[str, Any]]:
    data = packer.fetch_json(
        f"https://gamebanana.com/apiv6/Mod/{int(gb_id)}?_csvProperties=_aFiles"
    )
    files = data.get("_aFiles", []) if isinstance(data, dict) else []
    if not isinstance(files, list):
        raise ValueError(f"GameBanana Mod {gb_id} 的 _aFiles 返回格式异常")
    return [entry for entry in files if isinstance(entry, dict)]


def fetch_gamebanana_updates(gb_id: int, *, max_pages: int = 5) -> list[dict[str, Any]]:
    """通过 apiv11 获取 Mod 的真实 Update 更新记录（新的在前）。"""
    records: list[dict[str, Any]] = []
    for page in range(1, max_pages + 1):
        try:
            data = packer.fetch_json(
                f"https://gamebanana.com/apiv11/Mod/{int(gb_id)}/Updates"
                f"?_nPage={page}&_nPerpage=50"
            )
        except urllib.error.HTTPError as err:
            if err.code == 404:
                break
            raise
        if not isinstance(data, dict):
            break
        page_records = data.get("_aRecords", [])
        if not isinstance(page_records, list) or not page_records:
            break
        records.extend(entry for entry in page_records if isinstance(entry, dict))
        metadata = data.get("_aMetadata", {})
        if isinstance(metadata, dict):
            if metadata.get("_bIsComplete"):
                break
            total = metadata.get("_nRecordCount")
            if isinstance(total, int) and len(records) >= total:
                break
    return records


def select_gamebanana_updates(
    records: list[dict[str, Any]], old_version: str, new_version: str
) -> list[dict[str, Any]]:
    old_tuple = parse_version(old_version)
    new_tuple = parse_version(new_version)
    matched: list[dict[str, Any]] = []
    visible: list[dict[str, Any]] = []
    for record in records:
        if record.get("_bIsTrashed") or record.get("_bIsPrivate"):
            continue
        visible.append(record)
        raw_version = str(record.get("_sVersion", "")).strip()
        version_tuple = parse_version(raw_version) if raw_version else ()
        if not version_tuple:
            continue
        if version_tuple == new_tuple or old_tuple < version_tuple <= new_tuple:
            matched.append(record)
    if matched:
        return matched
    # 更新记录没写版本号时，退回最新一条可见记录
    if visible:
        latest = visible[0]
        if not str(latest.get("_sVersion", "")).strip():
            return [latest]
    return []


_CATEGORY_EMOJI = {
    "bugfix": "🐛",
    "addition": "✨",
    "improvement": "⬆️",
    "tweak": "🔧",
    "removal": "🗑️",
    "adjustment": "⚙️",
}


def html_to_markdown_text(raw: str) -> str:
    if not raw:
        return ""
    text = str(raw)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)<li[^>]*>", "- ", text)
    text = re.sub(r"(?i)</li\s*>", "\n", text)
    text = re.sub(r"(?i)</p\s*>", "\n\n", text)
    text = re.sub(r"(?i)<p[^>]*>", "", text)
    text = re.sub(r"(?i)</(div|h[1-6]|ul|ol|blockquote)\s*>", "\n\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text).replace("\xa0", " ")
    lines = [line.strip() for line in text.splitlines()]
    result: list[str] = []
    for line in lines:
        if line == "" and result and result[-1] == "":
            continue
        result.append(line)
    return "\n".join(result).strip()


def format_gamebanana_update(record: dict[str, Any]) -> str:
    lines: list[str] = []
    title = str(record.get("_sName") or "").strip()
    version = str(record.get("_sVersion") or "").strip()
    heading_parts: list[str] = []
    if version:
        heading_parts.append(f"`{version}`")
    if title:
        heading_parts.append(title)
    if heading_parts:
        lines.append("### " + " — ".join(heading_parts))
        lines.append("")

    meta_parts: list[str] = []
    timestamp = record.get("_tsDateAdded")
    if isinstance(timestamp, (int, float)) and timestamp > 0:
        try:
            date_text = datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%Y-%m-%d")
            meta_parts.append(f"发布日期：{date_text}")
        except (OverflowError, OSError, ValueError):
            pass
    profile_url = str(record.get("_sProfileUrl") or "").strip()
    if profile_url:
        meta_parts.append(f"[查看原更新]({profile_url})")
    if meta_parts:
        lines.append(" · ".join(meta_parts))
        lines.append("")

    body_text = html_to_markdown_text(str(record.get("_sText") or ""))
    if body_text:
        lines.append(body_text)
        lines.append("")

    changelog = record.get("_aChangeLog")
    if isinstance(changelog, list) and changelog:
        grouped: dict[str, list[str]] = {}
        for entry in changelog:
            if not isinstance(entry, dict):
                continue
            text = str(entry.get("text") or "").strip()
            if not text:
                continue
            category = str(entry.get("cat") or "").strip() or "其他"
            grouped.setdefault(category, []).append(text)
        for category, items in grouped.items():
            emoji = _CATEGORY_EMOJI.get(category.lower(), "📌")
            lines.append(f"**{emoji} {category}**")
            lines.append("")
            for item in items:
                item_lines = item.splitlines() or [item]
                lines.append(f"- {item_lines[0]}")
                for continuation in item_lines[1:]:
                    lines.append(f"  {continuation}")
            lines.append("")

    return "\n".join(lines).strip()


def pick_latest_gb_file(
    files: list[dict[str, Any]],
) -> tuple[str | None, dict[str, Any] | None]:
    def sort_key(entry: dict[str, Any]) -> tuple[int, int]:
        try:
            timestamp = int(entry.get("_tsDateAdded") or 0)
        except (TypeError, ValueError):
            timestamp = 0
        try:
            row_id = int(entry.get("_idRow") or 0)
        except (TypeError, ValueError):
            row_id = 0
        return timestamp, row_id

    for entry in sorted(files, key=sort_key, reverse=True):
        raw = str(entry.get("_sVersion", "")).strip()
        if raw and strip_v(raw):
            return strip_v(raw), entry
    return None, None


def pick_gb_file_for_version(
    files: list[dict[str, Any]],
    req_name: str,
    version: str,
    *,
    prefer_timestamp: bool = False,
) -> dict[str, Any] | None:
    wanted_version = strip_v(version).lower()
    same_version = [
        entry
        for entry in files
        if strip_v(str(entry.get("_sVersion", ""))).lower() == wanted_version
    ]
    if not same_version:
        return None

    wanted_names = [req_name.lower()]
    if req_name.lower().endswith(".zipp"):
        wanted_names.append(req_name[:-1].lower())
    for name in wanted_names:
        for entry in same_version:
            if str(entry.get("_sFile", "")).lower() == name:
                return entry

    if len(same_version) == 1:
        return same_version[0]

    if prefer_timestamp:
        def timestamp_key(entry: dict[str, Any]) -> tuple[int, int]:
            try:
                timestamp = int(entry.get("_tsDateAdded") or 0)
            except (TypeError, ValueError):
                timestamp = 0
            try:
                row_id = int(entry.get("_idRow") or 0)
            except (TypeError, ValueError):
                row_id = 0
            return timestamp, row_id

        return max(same_version, key=timestamp_key)

    known_names = [str(entry.get("_sFile", "")) for entry in files if entry.get("_sFile")]
    best_entry = None
    best_score = -1.0
    for entry in same_version:
        entry_name = str(entry.get("_sFile", ""))
        score = difflib.SequenceMatcher(None, entry_name.lower(), req_name.lower()).ratio()
        for known in known_names:
            if known != entry_name:
                score = max(
                    score,
                    difflib.SequenceMatcher(None, entry_name.lower(), known.lower()).ratio(),
                )
        if score > best_score:
            best_score = score
            best_entry = entry
    return best_entry


# ---------------------------------------------------------------------------
# 文件差异比较
# ---------------------------------------------------------------------------

class DiffCollector:
    def __init__(self) -> None:
        self.added: list[str] = []
        self.removed: list[str] = []
        self.binary_changed: list[str] = []
        self.text_diffs: list[dict[str, str]] = []

    def has_changes(self) -> bool:
        return bool(self.added or self.removed or self.binary_changed or self.text_diffs)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(256 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def files_equal(left: Path, right: Path) -> bool:
    if left.stat().st_size != right.stat().st_size:
        return False
    return sha256_file(left) == sha256_file(right)


def decode_text(data: bytes) -> str | None:
    """尝试把字节解码为文本，二进制数据返回 None。"""
    if not data:
        return ""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            return None
    if b"\x00" in data[:8192]:
        return None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    sample = data[:4096]
    printable = sum(
        1
        for byte in sample
        if byte in (9, 10, 12, 13) or 32 <= byte < 127 or byte >= 128
    )
    if sample and printable / len(sample) < 0.90:
        return None
    for encoding in ("gb18030", "big5"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return None


def build_unified_diff(old_text: str, new_text: str, label: str) -> str:
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    diff_lines = difflib.unified_diff(
        old_lines,
        new_lines,
        fromfile=f"a/{label}",
        tofile=f"b/{label}",
        lineterm="",
        n=3,
    )
    return "\n".join(diff_lines)


def compare_file_pair(old_path: Path, new_path: Path, label: str, collector: DiffCollector) -> None:
    if files_equal(old_path, new_path):
        return
    if old_path.stat().st_size > MAX_TEXT_FILE_BYTES or new_path.stat().st_size > MAX_TEXT_FILE_BYTES:
        collector.binary_changed.append(label)
        return
    old_text = decode_text(old_path.read_bytes())
    new_text = decode_text(new_path.read_bytes())
    if old_text is None or new_text is None:
        collector.binary_changed.append(label)
        return
    diff = build_unified_diff(old_text, new_text, label)
    if not diff:
        collector.binary_changed.append(label)
        return
    collector.text_diffs.append({"path": label, "diff": diff})


def snapshot_files(root: Path) -> dict[str, Path]:
    result: dict[str, Path] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            result[path.relative_to(root).as_posix()] = path
    return result


def compare_trees(
    old_root: Path,
    new_root: Path,
    asset_label: str,
    collector: DiffCollector,
) -> None:
    old_files = snapshot_files(old_root)
    new_files = snapshot_files(new_root)
    old_names = set(old_files)
    new_names = set(new_files)

    for rel in sorted(new_names - old_names):
        collector.added.append(f"{asset_label}/{rel}" if asset_label else rel)
    for rel in sorted(old_names - new_names):
        collector.removed.append(f"{asset_label}/{rel}" if asset_label else rel)
    for rel in sorted(old_names & new_names):
        label = f"{asset_label}/{rel}" if asset_label else rel
        compare_file_pair(old_files[rel], new_files[rel], label, collector)


def safe_filename(name: str) -> str:
    return re.sub(r"[\\/]+", "_", name).strip() or "file"


def compare_asset_pair(
    *,
    old_url: str,
    old_size: int | None,
    old_name: str,
    new_url: str,
    new_size: int | None,
    new_name: str,
    is_zipped: bool,
    layers: int,
    work_dir: Path,
    collector: DiffCollector,
    warnings: list[str],
    zip_tree_label: str = "",
) -> None:
    work_dir.mkdir(parents=True, exist_ok=True)
    old_safe = safe_filename(old_name)
    new_safe = safe_filename(new_name)
    old_path = work_dir / f"old__{old_safe}"
    new_path = work_dir / f"new__{new_safe}"

    try:
        packer.download_file(old_url, old_path, expected_size=old_size, force=False)
        packer.download_file(new_url, new_path, expected_size=new_size, force=False)
    except Exception as err:  # noqa: BLE001
        warnings.append(f"下载 `{old_name}` / `{new_name}` 失败，跳过文件比较: {err}")
        return

    if is_zipped:
        old_extract = work_dir / "old_extracted"
        new_extract = work_dir / "new_extracted"
        try:
            packer.extract_archive(old_path, old_extract, layers)
            packer.extract_archive(new_path, new_extract, layers)
        except Exception as err:  # noqa: BLE001
            warnings.append(f"解压 `{new_name}` 失败，跳过文件比较: {err}")
            return
        # 压缩包自身的文件名差异已在 versions.json 的 files 键中更新，这里只比较内部文件
        compare_trees(old_extract, new_extract, zip_tree_label, collector)
    else:
        asset_label = old_name if old_name == new_name else f"{old_name} → {new_name}"
        compare_file_pair(old_path, new_path, asset_label, collector)


# ---------------------------------------------------------------------------
# 组件比较与 PR 正文渲染
# ---------------------------------------------------------------------------

def compare_component(
    item: dict[str, Any],
    old_version: str,
    new_version: str,
    *,
    github_token: str | None,
    work_root: Path,
    github_releases: list[dict[str, Any]] | None = None,
    gb_files: list[dict[str, Any]] | None = None,
) -> tuple[str, DiffCollector, list[str], dict[str, str]]:
    files_map = item.get("files") or {}
    if not isinstance(files_map, dict):
        raise ValueError("组件缺少有效的 files 映射")
    is_zipped = bool(item.get("is_zipped", False))
    layers = int(item.get("layers", 0))

    collector = DiffCollector()
    warnings: list[str] = []
    changelog = ""
    renamed_files: dict[str, str] = {}
    zipped_assets_count = sum(
        1 for entry in files_map.values() if isinstance(entry, list) and entry
    )

    if "repo" in item:
        repo = str(item["repo"])
        releases = github_releases if github_releases is not None else fetch_github_releases(repo, github_token)
        old_release = find_github_release(repo, old_version, releases, github_token)
        new_release = find_github_release(repo, new_version, releases, github_token)
        if new_release is None:
            raise RuntimeError(f"找不到新版本 release: {repo}@{new_version}")
        changelog = str(new_release.get("body") or "").strip()
        if old_release is None:
            warnings.append(f"未找到旧版本 release `{old_version}`，可能无法比较文件差异")

        for index, (req_name, _dest_list) in enumerate(files_map.items()):
            old_asset = find_github_asset_by_name(old_release, req_name)
            new_asset = match_github_asset(req_name, old_version, new_version, new_release)
            if new_asset is not None:
                new_asset_name = str(new_asset["name"])
                if new_asset_name != req_name:
                    renamed_files[req_name] = new_asset_name
            if old_asset is None:
                warnings.append(f"旧版本 release 中未找到 `{req_name}`，跳过比较")
                continue
            if new_asset is None:
                warnings.append(f"新版本 release 中未找到 `{req_name}` 对应的文件，跳过比较")
                continue
            compare_asset_pair(
                old_url=str(old_asset["browser_download_url"]),
                old_size=old_asset.get("size"),
                old_name=str(old_asset["name"]),
                new_url=str(new_asset["browser_download_url"]),
                new_size=new_asset.get("size"),
                new_name=str(new_asset["name"]),
                is_zipped=is_zipped,
                layers=layers,
                work_dir=work_root / f"file-{index}",
                collector=collector,
                warnings=warnings,
                zip_tree_label=(
                    str(new_asset["name"]) if is_zipped and zipped_assets_count > 1 else ""
                ),
            )
    elif "gb_id" in item:
        gb_id = int(item["gb_id"])
        files = gb_files if gb_files is not None else fetch_gamebanana_files(gb_id)
        new_entries = [
            entry
            for entry in files
            if strip_v(str(entry.get("_sVersion", ""))).lower()
            == strip_v(new_version).lower()
        ]
        descriptions: list[str] = []
        for entry in new_entries:
            description = str(entry.get("_sDescription") or "").strip()
            if description and description not in descriptions:
                descriptions.append(description)
        try:
            update_records = fetch_gamebanana_updates(gb_id)
        except Exception as err:  # noqa: BLE001
            update_records = []
            warnings.append(f"获取 GameBanana 更新日志失败，已回退到文件说明: {err}")
        selected_updates = select_gamebanana_updates(
            update_records, old_version, new_version
        )
        formatted_updates: list[str] = []
        for record in selected_updates:
            formatted = format_gamebanana_update(record)
            if formatted and formatted not in formatted_updates:
                formatted_updates.append(formatted)
        changelog = (
            "\n\n---\n\n".join(formatted_updates)
            if formatted_updates
            else "\n\n".join(descriptions)
        )

        for index, (req_name, _dest_list) in enumerate(files_map.items()):
            old_entry = pick_gb_file_for_version(files, req_name, old_version)
            new_entry = pick_gb_file_for_version(files, req_name, new_version)
            if new_entry is not None:
                new_file_name = str(new_entry["_sFile"])
                if new_file_name != req_name:
                    renamed_files[req_name] = new_file_name
            if old_entry is None:
                warnings.append(
                    f"GameBanana 上未找到旧版本 `{old_version}` 对应文件 `{req_name}`，跳过比较"
                )
                continue
            if new_entry is None:
                warnings.append(
                    f"GameBanana 上未找到新版本 `{new_version}` 对应文件 `{req_name}`，跳过比较"
                )
                continue
            old_size = old_entry.get("_nFilesize")
            new_size = new_entry.get("_nFilesize")
            compare_asset_pair(
                old_url=str(old_entry["_sDownloadUrl"]),
                old_size=int(old_size) if isinstance(old_size, int) and old_size > 0 else None,
                old_name=str(old_entry["_sFile"]),
                new_url=str(new_entry["_sDownloadUrl"]),
                new_size=int(new_size) if isinstance(new_size, int) and new_size > 0 else None,
                new_name=str(new_entry["_sFile"]),
                is_zipped=is_zipped,
                layers=layers,
                work_dir=work_root / f"file-{index}",
                collector=collector,
                warnings=warnings,
                zip_tree_label=(
                    str(new_entry["_sFile"]) if is_zipped and zipped_assets_count > 1 else ""
                ),
            )
    else:
        raise ValueError(f"{item.get('name', '未命名组件')} 既没有 repo 也没有 gb_id")

    return changelog, collector, warnings, renamed_files


def truncate_text(text: str, limit: int, notice: str) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + notice


def render_pr_body(
    name: str,
    old_version: str,
    new_version: str,
    source_line: str,
    changelog: str,
    collector: DiffCollector,
    warnings: list[str],
) -> str:
    parts: list[str] = []
    parts.append(f"## 📦 {name} 更新")
    parts.append("")
    parts.append(f"- **当前版本**: `{old_version}`")
    parts.append(f"- **最新版本**: `{new_version}`")
    if source_line:
        parts.append(f"- **来源**: {source_line}")
    parts.append("")

    if changelog.strip():
        log_text = truncate_text(
            changelog.strip(),
            MAX_CHANGELOG_CHARS,
            "\n\n> （更新日志过长，已截断）",
        )
        parts.append("<details>")
        parts.append("<summary>📝 更新日志</summary>")
        parts.append("")
        parts.append(log_text)
        parts.append("")
        parts.append("</details>")
        parts.append("")

    if collector.has_changes():
        diff_parts: list[str] = []

        def add_path_section(title: str, paths: list[str]) -> None:
            if not paths:
                return
            diff_parts.append(f"### {title}（{len(paths)}）")
            diff_parts.append("")
            for path in paths[:MAX_PATHS_PER_SECTION]:
                diff_parts.append(f"- `{path}`")
            if len(paths) > MAX_PATHS_PER_SECTION:
                diff_parts.append(f"- ... 其余 {len(paths) - MAX_PATHS_PER_SECTION} 个文件已省略")
            diff_parts.append("")

        add_path_section("🆕 新增文件", collector.added)
        add_path_section("🗑️ 删除文件", collector.removed)
        add_path_section("⚙️ 修改的文件（二进制/非文本，仅列路径）", collector.binary_changed)

        if collector.text_diffs:
            diff_parts.append(f"### 🔍 文本文件差异（{len(collector.text_diffs)}）")
            diff_parts.append("")
            budget = MAX_TOTAL_DIFF_CHARS
            for entry in collector.text_diffs:
                path = entry["path"]
                full_diff = entry["diff"]
                diff = truncate_text(
                    full_diff,
                    MAX_DIFF_PER_FILE_CHARS,
                    f"\n... (差异过长，已截断，原长 {len(full_diff)} 字符)",
                )
                if budget <= 0:
                    diff_parts.append(f"- `{path}`（因正文长度限制未展开差异）")
                    continue
                if len(diff) > budget:
                    diff = truncate_text(diff, budget, "\n... (因正文长度限制已截断)")
                    budget = 0
                else:
                    budget -= len(diff)
                fence = "````"
                while fence in diff:
                    fence += "`"
                diff_parts.append(f"#### `{path}`")
                diff_parts.append("")
                diff_parts.append(f"{fence}diff")
                diff_parts.append(diff)
                diff_parts.append(fence)
                diff_parts.append("")

        parts.append("<details>")
        parts.append(
            f"<summary>🗂️ 文件差异（🆕 {len(collector.added)} · "
            f"🗑️ {len(collector.removed)} · ⚙️ {len(collector.binary_changed)} · "
            f"🔍 {len(collector.text_diffs)}）</summary>"
        )
        parts.append("")
        parts.extend(diff_parts)
        parts.append("</details>")
        parts.append("")

    if warnings:
        parts.append("> ⚠️ 差异比对提示：")
        for warning in warnings:
            parts.append(f"> - {warning}")
        parts.append("")

    body = "\n".join(parts).rstrip() + "\n"
    if len(body) > MAX_BODY_CHARS:
        body = body[:MAX_BODY_CHARS].rstrip() + "\n\n> （PR 正文过长，已截断）\n"
    return body


# ---------------------------------------------------------------------------
# Git / GitHub PR 操作
# ---------------------------------------------------------------------------

def run_git(args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", *args],
        cwd=ROOT,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
    )
    if check and result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"git {' '.join(args)} 失败: {detail}")
    return result


def current_branch() -> str:
    result = run_git(["rev-parse", "--abbrev-ref", "HEAD"], check=False)
    name = result.stdout.strip()
    if result.returncode != 0 or not name or name == "HEAD":
        return "main"
    return name


def ensure_on_branch(branch: str, *, force: bool = False) -> None:
    if current_branch() == branch:
        return
    args = ["checkout"]
    if force:
        args.append("-f")
    args.append(branch)
    run_git(args)


def remote_branch_exists(branch: str) -> bool:
    result = run_git(["ls-remote", "--heads", "origin", branch], check=False)
    if result.returncode != 0:
        raise RuntimeError(f"检查远端分支 {branch} 失败: {result.stderr.strip()}")
    return bool(result.stdout.strip())


def publish_update(
    index: int,
    item: dict[str, Any],
    versions_file: Path,
    new_version: str,
    title: str,
    body: str,
    work_root: Path,
    base_branch: str,
    *,
    skip_pr: bool,
    renamed_files: dict[str, str] | None = None,
) -> None:
    name = str(item.get("name", f"item-{index}"))
    branch = f"update/{make_slug(name)}-{make_slug(new_version)}"

    if remote_branch_exists(branch):
        print(f"  远端分支 {branch} 已存在，跳过（可能已有待处理的 PR）")
        return

    ensure_on_branch(base_branch)
    run_git(["checkout", "-B", branch, base_branch])

    body_file = work_root / "pr_body.md"
    body_file.write_text(body, encoding="utf-8", newline="\n")

    pushed = False
    try:
        renamed_files = renamed_files or {}
        original_text = versions_file.read_bytes().decode("utf-8")
        data = json.loads(original_text)
        components = data.get("items")
        if not isinstance(components, list):
            raise ValueError("versions.json 缺少 items 数组")
        component = components[index]
        if not isinstance(component, dict):
            raise ValueError(f"versions.json items[{index}] 不是对象")
        files = component.get("files")
        if renamed_files:
            if not isinstance(files, dict):
                raise ValueError(f"versions.json 组件 {index} 缺少 files 对象")
            for old_key in renamed_files:
                if old_key not in files:
                    raise ValueError(
                        f"versions.json 组件 {index} 的 files 中找不到旧文件名 {old_key!r}"
                    )
        updated_text = update_component_in_text(
            original_text, index, new_version, renamed_files
        )
        updated_data = json.loads(updated_text)
        component["version"] = new_version
        if isinstance(files, dict):
            new_files: dict[str, Any] = {}
            for old_key, value in files.items():
                new_key = renamed_files.get(old_key, old_key)
                if new_key in new_files:
                    raise ValueError(f"文件名更新后出现重复键: {new_key!r}")
                new_files[new_key] = value
            component["files"] = new_files
        if updated_data != data:
            raise ValueError("versions.json 更新结果校验失败")
        versions_file.write_bytes(updated_text.encode("utf-8"))
        try:
            git_path = versions_file.resolve().relative_to(ROOT.resolve()).as_posix()
        except ValueError:
            git_path = str(versions_file)
        run_git(["add", git_path])
        run_git(["commit", "-m", f"Update {name} to {new_version}"])
        run_git(["push", "-u", "origin", branch])
        pushed = True
        print(f"  已推送分支: {branch}")

        if skip_pr:
            print("  已指定 --skip-pr，跳过创建 PR")
        else:
            gh = shutil.which("gh")
            if not gh:
                raise RuntimeError("找不到 gh 命令，无法创建 PR；请安装 GitHub CLI 或使用 --skip-pr")

            gh_env = os.environ.copy()
            if not gh_env.get("GH_TOKEN") and gh_env.get("GITHUB_TOKEN"):
                gh_env["GH_TOKEN"] = gh_env["GITHUB_TOKEN"]

            result = subprocess.run(
                [
                    gh,
                    "pr",
                    "create",
                    "--base",
                    base_branch,
                    "--head",
                    branch,
                    "--title",
                    title,
                    "--body-file",
                    str(body_file),
                ],
                cwd=ROOT,
                env=gh_env,
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
            )
            if result.returncode != 0:
                detail = result.stderr.strip() or result.stdout.strip()
                raise RuntimeError(f"gh pr create 失败: {detail}")
            print(f"  已创建 PR: {result.stdout.strip()}")
    except Exception:
        # 出错时切回主分支并清理本次产生的分支，方便下次重试
        try:
            ensure_on_branch(base_branch, force=True)
            if pushed:
                run_git(["push", "origin", "--delete", branch], check=False)
            run_git(["branch", "-D", branch], check=False)
        except Exception:
            pass
        raise
    else:
        try:
            ensure_on_branch(base_branch)
        except Exception:
            pass


def list_submodules() -> list[tuple[str, str]]:
    """返回 .gitmodules 中声明的 (name, path) 列表。"""
    if not (ROOT / ".gitmodules").is_file():
        return []
    result = run_git(
        ["config", "--file", ".gitmodules", "--get-regexp", r"^submodule\..*\.path$"],
        check=False,
    )
    if result.returncode != 0:
        return []
    submodules: list[tuple[str, str]] = []
    for line in result.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        key, path = parts
        if key.startswith("submodule.") and key.endswith(".path"):
            name = key[len("submodule."):-len(".path")]
            submodules.append((name, path.strip()))
    return submodules


def update_submodules() -> None:
    """检查并自动更新 submodule，有变化时直接提交并推送到 main。"""
    print("\n=== 检查 submodule 更新 ===")
    submodules = list_submodules()
    if not submodules:
        print("  仓库中没有配置 submodule，跳过")
        return
    branch_name = current_branch()
    if branch_name != "main":
        print(f"  当前分支为 {branch_name}，非 main，跳过 submodule 自动更新")
        return

    updated: list[tuple[str, str, str]] = []
    for _name, path in submodules:
        old_result = run_git(["rev-parse", f"HEAD:{path}"], check=False)
        old_sha = old_result.stdout.strip() if old_result.returncode == 0 else ""
        # 使用 submodule 远端默认分支的最新提交（可用 .gitmodules 里的 branch 覆盖）
        update_result = run_git(
            ["submodule", "update", "--remote", "--", path], check=False
        )
        if update_result.returncode != 0:
            detail = update_result.stderr.strip() or update_result.stdout.strip()
            raise RuntimeError(f"更新 submodule {path} 失败: {detail}")
        new_result = run_git(["-C", path, "rev-parse", "HEAD"], check=False)
        new_sha = new_result.stdout.strip() if new_result.returncode == 0 else ""
        if not new_sha:
            raise RuntimeError(f"无法读取 submodule {path} 的当前提交")
        if new_sha != old_sha:
            run_git(["add", "--", path])
            updated.append((path, old_sha, new_sha))
            print(f"  {path}: {old_sha[:7] if old_sha else '?'} -> {new_sha[:7]}")

    if not updated:
        print("  所有 submodule 已是最新")
        return

    paths_text = ", ".join(path for path, _, _ in updated)
    commit_message = f"chore: update submodules ({paths_text})"
    run_git(["commit", "-m", commit_message])
    run_git(["push", "origin", "main"])
    print(f"  已直接提交并推送到 main: {commit_message}")


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="检查 versions.json 组件更新并自动创建 PR")
    parser.add_argument(
        "--versions-file",
        type=Path,
        default=DEFAULT_VERSIONS_FILE,
        help="versions.json 路径（默认仓库根目录 versions.json）",
    )
    parser.add_argument(
        "--only",
        default=None,
        help="只检查指定组件名称、repo 或 gb_id（调试用）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只检查并输出 PR 报告，不修改 git、不推送、不创建 PR",
    )
    parser.add_argument(
        "--skip-pr",
        action="store_true",
        help="推送分支与提交，但不执行 gh pr create（调试用）",
    )
    parser.add_argument(
        "--skip-submodules",
        action="store_true",
        help="跳过 submodule 更新检查与自动推送 main",
    )
    parser.add_argument(
        "--report-dir",
        type=Path,
        default=None,
        help="可选：把生成的 PR 正文 markdown 保存到该目录",
    )
    parser.add_argument(
        "--github-token",
        default=os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"),
        help="GitHub Token（也可用 GITHUB_TOKEN / GH_TOKEN 环境变量）",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    versions_file = args.versions_file.resolve()
    manifest = json.loads(versions_file.read_text(encoding="utf-8"))
    items = manifest.get("items")
    if not isinstance(items, list):
        print("versions.json 缺少 items 数组", file=sys.stderr)
        return 1

    token = args.github_token
    base_branch = current_branch()
    failures: list[str] = []
    updated_count = 0

    if args.skip_submodules or args.dry_run or args.only:
        reason = "--dry-run" if args.dry_run else ("--only" if args.only else "--skip-submodules")
        print(f"\n=== 检查 submodule 更新 ===\n  已指定 {reason}，跳过")
    else:
        try:
            update_submodules()
        except Exception as err:  # noqa: BLE001
            traceback.print_exc()
            failures.append(f"submodule 自动更新: {err}")
            print(f"  [失败] submodule 自动更新: {err}")

    with tempfile.TemporaryDirectory(prefix="bbpc-check-") as tmp_name:
        work_root = Path(tmp_name)
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            name = str(item.get("name", f"item-{index}"))
            if args.only and args.only not in (name, str(item.get("repo", "")), str(item.get("gb_id", ""))):
                continue
            current_version = str(item.get("version", "")).strip()
            print(f"\n=== 检查组件: {name} (当前版本: {current_version}) ===")
            try:
                releases: list[dict[str, Any]] | None = None
                gb_files: list[dict[str, Any]] | None = None

                if "repo" in item:
                    repo = str(item["repo"])
                    releases = fetch_github_releases(repo, token)
                    latest_version, _ = pick_latest_github_release(releases)
                    if latest_version is None:
                        raise ValueError(f"GitHub 仓库 {repo} 没有可用的正式 Release")
                    source_line = f"GitHub `{repo}`"
                elif "gb_id" in item:
                    gb_id = int(item["gb_id"])
                    gb_files = fetch_gamebanana_files(gb_id)
                    latest_version, _ = pick_latest_gb_file(gb_files)
                    if latest_version is None:
                        raise ValueError(f"GameBanana Mod {gb_id} 没有可用的版本文件")
                    source_line = f"GameBanana `#{gb_id}`"
                else:
                    print("  跳过: 没有 repo 或 gb_id")
                    continue

                print(f"  最新版本: {latest_version}")
                if not is_newer(latest_version, current_version):
                    print("  已是最新，跳过")
                    continue

                print(f"  发现新版本: {current_version} -> {latest_version}")
                updated_count += 1

                component_dir = work_root / f"component-{index}"
                component_dir.mkdir(parents=True, exist_ok=True)
                changelog, collector, warnings, renamed_files = compare_component(
                    item,
                    current_version,
                    latest_version,
                    github_token=token,
                    work_root=component_dir,
                    github_releases=releases,
                    gb_files=gb_files,
                )
                body = render_pr_body(
                    name,
                    current_version,
                    latest_version,
                    source_line,
                    changelog,
                    collector,
                    warnings,
                )
                title = f"{name} 从 {current_version} 更新到 {latest_version}"

                if args.report_dir:
                    args.report_dir.mkdir(parents=True, exist_ok=True)
                    report_path = (
                        args.report_dir
                        / f"{make_slug(name)}-{make_slug(latest_version)}.md"
                    )
                    report_path.write_text(body, encoding="utf-8", newline="\n")
                    print(f"  已保存 PR 正文: {report_path}")

                if args.dry_run:
                    print("----- PR 标题 -----")
                    print(title)
                    print("----- PR 正文 -----")
                    print(body)
                    print("-------------------")
                    continue

                publish_update(
                    index,
                    item,
                    versions_file,
                    latest_version,
                    title,
                    body,
                    component_dir,
                    base_branch,
                    skip_pr=args.skip_pr,
                    renamed_files=renamed_files,
                )
            except Exception as err:  # noqa: BLE001
                traceback.print_exc()
                failures.append(f"{name}: {err}")
                print(f"  [失败] {name}: {err}")

    print(f"\n检查完成：发现 {updated_count} 个可更新组件")
    if failures:
        print("以下组件处理失败：")
        for failure in failures:
            print(f"  - {failure}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
