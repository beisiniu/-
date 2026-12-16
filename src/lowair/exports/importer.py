"""导出包重新加载（只做受控校验与读取，不执行任何内容）。

- 没有上传接口；本模块供本地核对、离线复算入口与测试使用。
- 逐条校验 ZIP 成员名，任何路径穿越/绝对路径/符号链接/超限成员整体拒绝。
- D10：除 ``REQUIRED_MEMBERS`` 外，逐条核验 manifest ``members``：每个成员必须存在、
  字节数与 sha256 完全一致；ZIP 中存在未登记成员（除 manifest.json）一律拒绝；
  manifest 缺 members 或格式非法直接 ``ZipGuardError``。
- 兼容 v1 包（无 ``manifest_version``）：仍要求并核验 members；``package_type``
  视为 ``report_package`` 且明确不可作为复算包。
- 只读取 JSON，绝不加载 pickle、绝不执行包内脚本。
"""

from __future__ import annotations

import hashlib
import json
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lowair.storage import jsonio

from .zipguard import ZipGuardError, extract_zip, inspect_zip, read_member, safe_member_name

REQUIRED_MEMBERS = ("manifest.json", "summary.html")
MAX_MANIFEST_BYTES = 8 * 1024 * 1024
PACKAGE_TYPES = ("recomputation_package", "report_package")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_HASH_CHUNK = 1 << 20


@dataclass(frozen=True)
class ExportPackage:
    path: Path
    manifest: dict[str, Any]
    members: list[str]

    @property
    def export_id(self) -> str:
        return str(self.manifest.get("export_id", ""))

    @property
    def run_ids(self) -> list[str]:
        value = self.manifest.get("run_ids")
        return [str(item) for item in value] if isinstance(value, list) else []

    @property
    def manifest_version(self) -> str:
        value = self.manifest.get("manifest_version")
        return str(value) if value is not None else "1"

    @property
    def package_type(self) -> str:
        """v1 包一律按结果报告包处理。"""
        if self.manifest_version != "2":
            return "report_package"
        value = self.manifest.get("package_type")
        return str(value) if value in PACKAGE_TYPES else "report_package"

    @property
    def recompute_capable(self) -> bool:
        return (
            self.manifest_version == "2"
            and self.package_type == "recomputation_package"
            and bool(self.manifest.get("recompute_capable"))
        )

    @property
    def missing_for_recompute(self) -> list[str]:
        value = self.manifest.get("missing_for_recompute")
        return [str(item) for item in value] if isinstance(value, list) else []

    @property
    def report_only_runs(self) -> list[str]:
        value = self.manifest.get("report_only_runs")
        return [str(item) for item in value] if isinstance(value, list) else []

    @property
    def scenario_snapshots(self) -> dict[str, Any]:
        if self.manifest_version != "2":
            return {}
        value = self.manifest.get("scenario_snapshots")
        return dict(value) if isinstance(value, dict) else {}


def _verified_member_entries(manifest: dict[str, Any]) -> list[tuple[str, int, str]]:
    """解析并格式校验 manifest.members；任何非法格式都拒绝。"""
    raw_members = manifest.get("members")
    if not isinstance(raw_members, list) or not raw_members:
        raise ZipGuardError("manifest.json is missing a valid 'members' list")
    entries: list[tuple[str, int, str]] = []
    seen: set[str] = set()
    for index, entry in enumerate(raw_members):
        if not isinstance(entry, dict):
            raise ZipGuardError(f"manifest members[{index}] must be an object")
        name = entry.get("name")
        size = entry.get("bytes")
        digest = entry.get("sha256")
        if not isinstance(name, str) or not name:
            raise ZipGuardError(f"manifest members[{index}] has no valid name")
        try:
            safe_name = safe_member_name(name)
        except ZipGuardError as exc:
            raise ZipGuardError(
                f"manifest members[{index}] has unsafe name: {name!r}"
            ) from exc
        if safe_name == "manifest.json":
            raise ZipGuardError("manifest.json must not be listed in manifest members")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise ZipGuardError(f"manifest members[{index}] has invalid bytes: {size!r}")
        if not isinstance(digest, str) or not _SHA256_RE.match(digest.lower()):
            raise ZipGuardError(
                f"manifest members[{index}] has invalid sha256: {str(digest)[:24]!r}"
            )
        if safe_name in seen:
            raise ZipGuardError(f"duplicate manifest member: {safe_name!r}")
        seen.add(safe_name)
        entries.append((safe_name, size, digest.lower()))
    declared_count = manifest.get("member_count")
    if declared_count is not None:
        if (
            not isinstance(declared_count, int)
            or isinstance(declared_count, bool)
            or declared_count != len(entries)
        ):
            raise ZipGuardError(
                f"manifest member_count={declared_count!r} does not match members list length {len(entries)}"
            )
    return entries


def _verify_archive_members(path: Path, archive_names: list[str], entries: list[tuple[str, int, str]]) -> None:
    listed = {name for name, _size, _digest in entries}
    archive_set = set(archive_names)
    missing_from_archive = [name for name, _size, _digest in entries if name not in archive_set]
    if missing_from_archive:
        raise ZipGuardError(
            "archive is missing manifest member(s): " + ", ".join(missing_from_archive[:5])
        )
    unregistered = sorted(archive_set - listed - {"manifest.json"})
    if unregistered:
        raise ZipGuardError(
            "archive contains unregistered member(s): " + ", ".join(unregistered[:5])
        )
    try:
        with zipfile.ZipFile(path, "r") as archive:
            for name, expected_size, expected_digest in entries:
                hasher = hashlib.sha256()
                actual_size = 0
                with archive.open(name, "r") as handle:
                    while True:
                        chunk = handle.read(_HASH_CHUNK)
                        if not chunk:
                            break
                        actual_size += len(chunk)
                        if actual_size > expected_size:
                            raise ZipGuardError(
                                f"member size mismatch for {name!r}: manifest={expected_size} actual>{expected_size}"
                            )
                        hasher.update(chunk)
                if actual_size != expected_size:
                    raise ZipGuardError(
                        f"member size mismatch for {name!r}: manifest={expected_size} actual={actual_size}"
                    )
                actual_digest = hasher.hexdigest()
                if actual_digest != expected_digest:
                    raise ZipGuardError(
                        f"member sha256 mismatch for {name!r}: manifest={expected_digest[:16]}... actual={actual_digest[:16]}..."
                    )
    except ZipGuardError:
        raise
    except zipfile.BadZipFile as exc:
        raise ZipGuardError(f"archive is not a readable ZIP: {exc}") from exc


def inspect_export(path: Path) -> ExportPackage:
    path = Path(path)
    if not path.is_file():
        raise ZipGuardError(f"export package not found: {path.name}")
    members = inspect_zip(path)
    missing = [name for name in REQUIRED_MEMBERS if name not in members]
    if missing:
        raise ZipGuardError(f"export package missing required members: {missing}")
    raw = read_member(path, "manifest.json")
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ZipGuardError("manifest.json too large")
    try:
        manifest = jsonio.loads_strict(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ZipGuardError(f"manifest.json is not valid JSON: {exc}") from exc
    if not isinstance(manifest, dict):
        raise ZipGuardError("manifest.json must be an object")

    version = manifest.get("manifest_version")
    if version is not None and str(version) not in ("1", "2"):
        raise ZipGuardError(f"unsupported manifest_version: {version!r}")
    if version == "2":
        package_type = manifest.get("package_type")
        if package_type is not None and package_type not in PACKAGE_TYPES:
            raise ZipGuardError(f"invalid package_type in manifest.json: {package_type!r}")
        if "recompute_capable" in manifest and not isinstance(manifest["recompute_capable"], bool):
            raise ZipGuardError("manifest recompute_capable must be a boolean")
        if "missing_for_recompute" in manifest and not isinstance(
            manifest["missing_for_recompute"], list
        ):
            raise ZipGuardError("manifest missing_for_recompute must be a list")
        if "scenario_snapshots" in manifest and not isinstance(
            manifest["scenario_snapshots"], dict
        ):
            raise ZipGuardError("manifest scenario_snapshots must be an object")

    entries = _verified_member_entries(manifest)
    _verify_archive_members(path, members, entries)
    return ExportPackage(path=path, manifest=manifest, members=members)


def extract_export(path: Path, dest_dir: Path) -> list[Path]:
    """安全解压到目标目录（目标文件已存在则拒绝；先做完整清单核验）。"""
    inspect_export(path)
    return extract_zip(Path(path), Path(dest_dir))


def read_json_member(path: Path, name: str) -> Any:
    raw = read_member(Path(path), name)
    return json.loads(raw.decode("utf-8"))


__all__ = [
    "ExportPackage",
    "MAX_MANIFEST_BYTES",
    "PACKAGE_TYPES",
    "REQUIRED_MEMBERS",
    "extract_export",
    "inspect_export",
    "read_json_member",
]
