"""SqliteSaver.from_conn_string là context manager — không dùng làm checkpointer trực tiếp cho compile()."""

from __future__ import annotations

import importlib
import sqlite3
from pathlib import Path
from typing import Any

import msgpack
from langgraph.checkpoint.serde import jsonplus as _jp
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver

# V93-SEC-3 (GHSA-wwqv-p2pp-99h5 / CVE-2025-64439): langgraph-checkpoint 2.0.21 can write a
# checkpoint in "json" mode, and on load it imports and CALLS whatever a constructor-shaped dict
# names. Revive only the stdlib / langgraph types JsonPlusSerializer itself writes, with the method
# it writes; anything else stays plain data. Removable once langgraph-checkpoint >= 3 (SEC-3 matrix).
_SAFE_CONSTRUCTORS = {
    ("datetime", "datetime"): {"fromisoformat"},
    ("datetime", "date"): {None},
    ("datetime", "time"): {None},
    ("datetime", "timedelta"): {None},
    ("datetime", "timezone"): {None},
    ("zoneinfo", "ZoneInfo"): {None},
    ("uuid", "UUID"): {None},
    ("decimal", "Decimal"): {None},
    ("builtins", "set"): {None},
    ("builtins", "frozenset"): {None},
    ("collections", "deque"): {None},
    ("langgraph.types", "Send"): {None}, ("langgraph.types", "Interrupt"): {None},
    ("langgraph.constants", "Send"): {None},
}


class HardenedJsonPlusSerializer(JsonPlusSerializer):
    def _reviver(self, value: dict[str, Any]) -> Any:
        # lc=1 goes to langchain_core's Reviver: "secret" reads os.environ, "not_implemented"
        # raises. A checkpoint never legitimately holds either; keep them as plain data.
        if value.get("lc") == 1 and value.get("type") in ("secret", "not_implemented"):
            return value
        if value.get("lc") == 2 and value.get("type") == "constructor":
            ident = value.get("id")
            if not isinstance(ident, list) or len(ident) < 2 or not all(isinstance(p, str) for p in ident):
                return value
            allowed = _SAFE_CONSTRUCTORS.get((".".join(ident[:-1]), ident[-1]))
            method = value.get("method")
            if allowed is None or not (method is None or isinstance(method, str)) or method not in allowed:
                return value
            # Revive the allowlisted type here, not in the library: checkpoint 4.x ignores
            # `method` (a 2.x datetime row became None) and only revives its own safe list
            # (a 2.x Interrupt row stayed a dict). Same result on 2.x and 4.x (SEC-3 upgrade).
            return _revive_allowed(ident, method, value)
        return super()._reviver(value)

    def loads_typed(self, data: tuple[str, bytes]) -> Any:
        if data[0] == "msgpack":
            return msgpack.unpackb(data[1], ext_hook=_guarded_ext_hook, strict_map_key=False)
        return super().loads_typed(data)


def _revive_allowed(ident: list, method: Any, value: dict[str, Any]) -> Any:
    try:
        cls = getattr(importlib.import_module(".".join(ident[:-1])), ident[-1])
        args, kwargs = value.get("args") or (), value.get("kwargs") or {}
        if method == "fromisoformat":
            return cls.fromisoformat(*args)
        return cls(*args, **kwargs)
    except Exception:
        return value  # keep the data rather than drop it


# msgpack mode (Codex #243 P2): the stock `_msgpack_ext_hook` imports and calls whatever module /
# name an extension payload names. Only a raw checkpoint write can plant one (post-compromise,
# CVE-2026-28277 class), but refuse it here too, with an exact allowlist: the stdlib value types
# the encoder writes, langgraph Send / Interrupt and langchain_core Document. A scan of 15,250
# local checkpoint rows found only Document and Interrupt. The only method call is datetime's
# fromisoformat. Anything else (or a failing payload) loads as None.
_EXT_ALLOWED = {
    ("datetime", "datetime"), ("datetime", "date"), ("datetime", "time"), ("datetime", "timedelta"),
    ("datetime", "timezone"), ("zoneinfo", "ZoneInfo"), ("uuid", "UUID"), ("decimal", "Decimal"),
    ("builtins", "set"), ("builtins", "frozenset"), ("collections", "deque"), ("re", "compile"),
    ("pathlib", "Path"), ("pathlib", "PosixPath"), ("pathlib", "WindowsPath"),
    ("pathlib", "PurePosixPath"), ("pathlib", "PureWindowsPath"),
    ("ipaddress", "IPv4Address"), ("ipaddress", "IPv4Interface"), ("ipaddress", "IPv4Network"),
    ("ipaddress", "IPv6Address"), ("ipaddress", "IPv6Interface"), ("ipaddress", "IPv6Network"),
    ("langgraph.types", "Send"), ("langgraph.constants", "Send"), ("langgraph.types", "Interrupt"),
    ("langchain_core.documents.base", "Document"),
}


def _ext_target(module: Any, name: Any) -> Any:
    if not (isinstance(module, str) and isinstance(name, str)) or (module, name) not in _EXT_ALLOWED:
        return None
    try:
        return getattr(importlib.import_module(module), name)
    except Exception:
        return None


def _guarded_ext_hook(code: int, data: bytes) -> Any:
    try:
        tup = msgpack.unpackb(data, ext_hook=_guarded_ext_hook, strict_map_key=False)
        target = _ext_target(tup[0], tup[1])
    except Exception:
        return None
    if target is None:
        return None
    try:
        if code == _jp.EXT_CONSTRUCTOR_SINGLE_ARG:
            return target(tup[2])
        if code == _jp.EXT_CONSTRUCTOR_POS_ARGS:
            return target(*tup[2])
        if code == _jp.EXT_CONSTRUCTOR_KW_ARGS:
            return target(**tup[2])
        if code == _jp.EXT_METHOD_SINGLE_ARG:
            if tup[0] == "datetime" and tup[3] == "fromisoformat":
                return target.fromisoformat(tup[2])
            return None
        if code in (_jp.EXT_PYDANTIC_V1, _jp.EXT_PYDANTIC_V2):
            try:
                return target(**tup[2])
            except Exception:
                build = target.construct if code == _jp.EXT_PYDANTIC_V1 else target.model_construct
                return build(**tup[2])
    except Exception:
        return None
    return None


def sqlite_saver_from_path(db_path: Path) -> SqliteSaver:
    conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=5.0)
    # busy_timeout: tolerate cross-process/-container writers on the shared DB.
    conn.execute("PRAGMA busy_timeout=5000")
    return SqliteSaver(conn, serde=HardenedJsonPlusSerializer())
