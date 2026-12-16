"""storage：SQLite、不可变结果目录、受控路径与设置。"""

from __future__ import annotations

from .db import SCHEMA_VERSION, Database, backup_database, connect, init_db, transaction
from .ids import new_id, new_opaque_id, utc_now, utc_stamp
from .jsonio import NonFiniteError, dumps, dumps_pretty, loads_strict, read_json, to_jsonable
from .layers import (
    bundle_root,
    decode_path,
    discover_case_dir,
    encode_path,
    register_case_layers,
    resolve_layer,
)
from .paths import DataPaths, PathViolation, is_safe_id, is_safe_name, safe_join
from .repository import Repository
from .settings import Settings

__all__ = [
    "DataPaths",
    "Database",
    "NonFiniteError",
    "PathViolation",
    "Repository",
    "SCHEMA_VERSION",
    "Settings",
    "backup_database",
    "bundle_root",
    "connect",
    "decode_path",
    "encode_path",
    "discover_case_dir",
    "dumps",
    "dumps_pretty",
    "init_db",
    "is_safe_id",
    "is_safe_name",
    "loads_strict",
    "new_id",
    "new_opaque_id",
    "read_json",
    "register_case_layers",
    "resolve_layer",
    "safe_join",
    "to_jsonable",
    "transaction",
    "utc_now",
    "utc_stamp",
]
