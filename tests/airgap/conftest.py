"""Fixtures for the air-gap tests: real bundles built once, and a way to make hostile ones.

A hostile bundle starts from the real one and changes one thing, then gets its own correct
digest. That is the case the digest cannot catch: someone with the bundle and the digest channel
both, or an operator who takes the digest from the file they were handed. The installer's own
checks are what remain.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import tarfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from fde_lab.airgap import install as installer
from fde_lab.airgap.bundle import build

REPO = Path(__file__).resolve().parents[2]


_MEMBERS: dict[Path, list] = {}


@dataclass(frozen=True)
class Bundle:
    path: Path
    sha256: str

    def members(self) -> list[tuple[tarfile.TarInfo, bytes]]:
        if self.path not in _MEMBERS:
            out = []
            with tarfile.open(self.path, "r:gz") as tar:
                for info in tar:
                    handle = tar.extractfile(info)
                    out.append((info, handle.read() if handle else b""))
            _MEMBERS[self.path] = out
        return list(_MEMBERS[self.path])

    def manifest(self) -> dict:
        return json.loads(self.members()[0][1])


@pytest.fixture(scope="session")
def bundle(tmp_path_factory) -> Bundle:
    out = tmp_path_factory.mktemp("bundle-a") / "fde-lab.tar.gz"
    result = build(out, [REPO / "deploy" / "airgap.toml"])
    return Bundle(out, result["sha256"])


@pytest.fixture(scope="session")
def other_bundle(tmp_path_factory) -> Bundle:
    """Same code, no example configuration: a different bundle, as a new version would be."""
    out = tmp_path_factory.mktemp("bundle-b") / "fde-lab.tar.gz"
    result = build(out)
    return Bundle(out, result["sha256"])


def write_bundle(path: Path, members: list[tuple[tarfile.TarInfo, bytes]]) -> Bundle:
    raw = io.BytesIO()
    # Level 1: these archives only need to be valid, and level 9 made each hostile test 4 s.
    with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=1) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
            for info, data in members:
                info = _copy(info)
                if info.isreg():
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
                else:
                    tar.addfile(info)
    path.write_bytes(raw.getvalue())
    return Bundle(path, hashlib.sha256(raw.getvalue()).hexdigest())


def _copy(info: tarfile.TarInfo) -> tarfile.TarInfo:
    new = tarfile.TarInfo(info.name)
    for attr in ("size", "mode", "mtime", "type", "linkname", "uid", "gid", "uname", "gname"):
        setattr(new, attr, getattr(info, attr))
    return new


def entry(path: str, data: bytes, mode: int = 0o644) -> dict:
    return {
        "path": path,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "mode": mode,
    }


def regular(name: str, data: bytes, mode: int = 0o644) -> tuple[tarfile.TarInfo, bytes]:
    info = tarfile.TarInfo(name)
    info.size, info.mode = len(data), mode
    return info, data


Change = Callable[[dict, list[tuple[tarfile.TarInfo, bytes]]], list]


@pytest.fixture
def hostile(bundle, tmp_path) -> Callable[[Change], Bundle]:
    """`hostile(change)`: change(manifest, members) edits the manifest in place and returns the
    members to write after it. The manifest is written first, as the builder does."""

    def make(change: Change) -> Bundle:
        members = bundle.members()
        manifest = json.loads(members[0][1])
        rest = change(manifest, members[1:])
        head = regular(installer.MANIFEST, json.dumps(manifest).encode())
        return write_bundle(tmp_path / "hostile.tar.gz", [head, *rest])

    return make


def make_writable(root: Path) -> None:
    for dirpath, _dirs, _files in os.walk(root):
        os.chmod(dirpath, 0o755)


@pytest.fixture
def prefix(tmp_path):
    path = tmp_path / "prefix"
    yield path
    if path.exists():
        make_writable(path)  # the release's lib is read-only; let pytest remove it


def _template(bundle: Bundle, root: Path, allow: list[str]) -> Path:
    prefix = root / "prefix"
    installer.install(bundle.path, bundle.sha256, prefix, allow)
    return prefix


@pytest.fixture(scope="session")
def installed_template(bundle, tmp_path_factory):
    """One real install, made once. A release is relocatable (relative links, a relative .pth),
    so tests that need an installed release get a copy instead of paying for an install each."""
    prefix = _template(bundle, tmp_path_factory.mktemp("template-a"), ["10.20.0.0/16"])
    yield prefix
    make_writable(prefix)


@pytest.fixture(scope="session")
def other_template(other_bundle, tmp_path_factory):
    prefix = _template(other_bundle, tmp_path_factory.mktemp("template-b"), [])
    yield prefix
    make_writable(prefix)


def copy_prefix(template: Path, prefix: Path) -> Path:
    import shutil

    shutil.copytree(template, prefix, symlinks=True)
    return prefix
