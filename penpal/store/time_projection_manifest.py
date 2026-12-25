"""Local owner preparation manifest. A generation is not authorization."""
from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path

from penpal.store import event_time as et
from penpal.store.db import database_authority_stamp

MAX_LANES = 32
MAX_BYTES = 16_384


def _authority():
    path, identity = database_authority_stamp()
    return [str(path), list(identity)]


def load_manifest(path: Path) -> dict:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > MAX_BYTES):
            raise ValueError("unsafe manifest")
        with os.fdopen(fd, "rb", closefd=False) as f:
            payload = json.loads(f.read(MAX_BYTES + 1))
    finally:
        os.close(fd)
    if (not isinstance(payload, dict) or payload.get("version") != et.NORMALIZER_VERSION
            or payload.get("authority") != _authority()):
        raise ValueError("invalid manifest authority")
    lanes = payload.get("lanes")
    if not isinstance(lanes, list) or not 0 < len(lanes) <= MAX_LANES:
        raise ValueError("invalid manifest lanes")
    result = {}
    for lane in lanes:
        if not isinstance(lane, list) or len(lane) != 3:
            raise ValueError("invalid manifest lane")
        source, bucket, generation = lane
        if not isinstance(source, str) or not isinstance(bucket, str):
            raise ValueError("invalid manifest scope")
        scope = et._scope_args(source, bucket)
        if (scope in result or not isinstance(generation, str)
                or not re.fullmatch(r"[0-9a-f]{32}", generation)):
            raise ValueError("invalid manifest generation")
        result[scope] = generation
    return result


def create_manifest(path: Path, lanes: dict) -> None:
    payload = json.dumps({"version": et.NORMALIZER_VERSION, "authority": _authority(),
                          "lanes": [[*scope, generation] for scope, generation in sorted(lanes.items())]})
    data = payload.encode()
    if len(data) > MAX_BYTES:
        raise ValueError("manifest too large")
    # Never overwrite an existing path or follow a symlink. A crash leaves
    # invalid/truncated JSON, which cannot serve; owner must prepare anew.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb", closefd=False) as f:
            f.write(data)
            f.flush()
            os.fsync(fd)
    finally:
        os.close(fd)
