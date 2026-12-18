"""Build the offline bundle, on a machine with the network: one archive the customer can carry in.

    python -m fde_lab.airgap bundle --out dist/fde-lab.tar.gz --config deploy/airgap.toml

The bundle holds our code, every third-party distribution the running system needs and nothing
it does not (no pip, no test or lint tools), the standalone installer, and example configuration.
Its digest is the trust anchor: the customer receives it out of band and nothing is installed
from an archive that does not match it.

The same inputs give the same bytes: members in a fixed order, fixed times, owners and modes, and
a gzip header without a time or a name. So a second build on the same machine proves nothing was
slipped in between the build and the release.

Simulated: there is no container image. A real offline bundle is often a set of images saved with
`docker save` plus a chart; this one is the Python environment those images would hold, without
Docker, which this lab cannot run on the build machine (see docs/airgap.md).
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path

from . import install as installer

PROJECT = "fde-lab"
EXTRAS = frozenset({"auth", "db"})
# Files a distribution's metadata lists that belong to the machine it was installed on.
DROPPED_METADATA = frozenset({"RECORD", "INSTALLER", "REQUESTED", "direct_url.json"})
FIXED_MTIME = 315_532_800  # 1980-01-01, the earliest time a zip or wheel can hold
CHECK_IMPORTS = [
    "fde_lab.airgap.egress",
    "fde_lab.auth.__main__",
    "fde_lab.deploy.__main__",
    "fde_lab.deploy.serve",
    "fde_lab.deploy.idp",
    "uvicorn",
    "fastapi",
    "jwt",
    "cryptography.hazmat.primitives.asymmetric.rsa",
    "psycopg",
    "psycopg_pool",
    "psycopg_binary",
]


class BuildRefused(RuntimeError):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def _canonical(name: str) -> str:
    return name.lower().replace("_", "-").replace(".", "-")


def closure(project: str = PROJECT, extras: frozenset[str] = EXTRAS) -> dict[str, set[str]]:
    """Every installed distribution the project needs at run time, with the extras asked of it.

    Read from the installed metadata, markers evaluated for this interpreter, so the bundle holds
    what this environment would import and nothing installed only for development.
    """
    from packaging.requirements import Requirement  # build side only; pytest brings it

    seen: dict[str, set[str]] = {}
    todo: list[tuple[str, set[str]]] = [(project, set(extras))]
    while todo:
        name, wanted = todo.pop()
        try:
            dist = metadata.distribution(name)
        except metadata.PackageNotFoundError as exc:
            raise BuildRefused("dependency_not_installed", name) from exc
        key = _canonical(dist.metadata["Name"])
        have = seen.get(key)
        if have is not None and wanted <= have:
            continue
        seen[key] = (have or set()) | wanted
        for line in dist.requires or []:
            req = Requirement(line)
            envs = [{"extra": e} for e in sorted(seen[key])] or [{"extra": ""}]
            if req.marker is None or any(req.marker.evaluate(env) for env in envs):
                todo.append((req.name, set(req.extras)))
    return seen


@dataclass(frozen=True)
class Member:
    path: str
    data: bytes
    mode: int


def _mode(source: Path) -> int:
    return 0o755 if source.stat().st_mode & 0o100 else 0o644


def _wanted(relative: str) -> bool:
    parts = relative.split("/")
    # Bytecode records the path it was compiled at; __pycache__ holds nothing else.
    if relative.endswith((".pyc", ".pyo")) or parts[-1] == ".DS_Store":
        return False
    if len(parts) >= 2 and parts[-2].endswith(".dist-info") and parts[-1] in DROPPED_METADATA:
        return False
    return True


def collect(configs: list[Path]) -> tuple[list[Member], list[dict]]:
    """The files of the bundle, without the manifest, and the distributions they came from."""
    import fde_lab

    members: dict[str, Member] = {}

    def add(path: str, source: Path) -> None:
        if path in members:
            raise BuildRefused("two_files_one_path", path)
        members[path] = Member(path, source.read_bytes(), _mode(source))

    add("install.py", Path(installer.__file__))
    package = Path(fde_lab.__file__).parent
    for source in sorted(package.rglob("*")):
        rel = source.relative_to(package.parent).as_posix()
        if source.is_file() and _wanted(rel):
            add(f"lib/{rel}", source)

    dists = []
    for name in sorted(closure()):
        if name == PROJECT:
            continue
        dist = metadata.distribution(name)
        dists.append({"name": name, "version": dist.version})
        for record in dist.files or []:
            rel = record.as_posix()
            # Scripts land outside site-packages (../../../bin/uvicorn) and name the build
            # machine's interpreter; the installed system is started with `python -m`.
            if rel.startswith("../") or rel.startswith("/") or not _wanted(rel):
                continue
            add(f"lib/{rel}", Path(dist.locate_file(record)))

    from ..deploy.config import ConfigError, load

    for config in configs:
        try:
            load(config, "r1")
        except ConfigError as exc:
            raise BuildRefused("config_refused", f"{config.name}: {exc.code}") from exc
        add(f"config/{config.name}", config)
    return sorted(members.values(), key=lambda m: m.path), dists


def build_paths() -> list[str]:
    """Paths that would tie the bundle to this machine: our checkout, the environment it is built
    from and the base interpreter. These are what bytecode, editable installs and install
    records carry, and on a person's machine each holds their home folder and so their name.

    The home folder alone is not a marker: on a CI runner it is `/home/runner`, which is where
    many third-party wheels are built too. With it as a marker, CI refused every bundle over
    pydantic-core 2.50.5's SBOM (see docs/airgap.md, finding 8).
    """
    import fde_lab

    checkout = Path(fde_lab.__file__).resolve().parents[2]
    paths = {str(checkout), sys.prefix, sys.base_prefix}
    return sorted(p for p in paths if len(p) > 4)


def leaks(members: list[Member]) -> list[str]:
    needles = [p.encode() for p in build_paths()]
    return [m.path for m in members if any(n in m.data for n in needles)]


def source_commit() -> dict:
    """The git commit the code came from, if this is a checkout, and whether it had changes."""
    import fde_lab

    root = Path(fde_lab.__file__).resolve().parents[2]
    try:
        commit = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True
        )
        dirty = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain", "--", "src"],
            capture_output=True,
            text=True,
        )
    except OSError:
        return {"commit": None, "dirty": None}
    if commit.returncode != 0:
        return {"commit": None, "dirty": None}
    return {"commit": commit.stdout.strip(), "dirty": bool(dirty.stdout.strip())}


def manifest_for(members: list[Member], dists: list[dict]) -> dict:
    import fde_lab

    return {
        "format": installer.FORMAT,
        "project": {"name": PROJECT, "version": fde_lab.__version__},
        "source": source_commit(),
        "target": installer.target(),
        "distributions": dists,
        "check_imports": CHECK_IMPORTS,
        "files": [
            {
                "path": m.path,
                "size": len(m.data),
                "sha256": hashlib.sha256(m.data).hexdigest(),
                "mode": m.mode,
            }
            for m in members
        ],
    }


def _info(path: str, size: int, mode: int) -> tarfile.TarInfo:
    info = tarfile.TarInfo(path)
    info.size = size
    info.mode = mode
    info.mtime = FIXED_MTIME
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    return info


def write_archive(out: Path, manifest: dict, members: list[Member]) -> str:
    """Write the archive whole or not at all, and return its sha256."""
    raw = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=9) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
            body = json.dumps(manifest, sort_keys=True, indent=1).encode()
            tar.addfile(_info(installer.MANIFEST, len(body), 0o644), io.BytesIO(body))
            for m in members:
                tar.addfile(_info(m.path, len(m.data), m.mode), io.BytesIO(m.data))
    data = raw.getvalue()
    digest = hashlib.sha256(data).hexdigest()
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f".{out.name}.{os.getpid()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, out)
    # The format `sha256sum -c` and `shasum -a 256 -c` read.
    out.with_name(out.name + ".sha256").write_text(f"{digest}  {out.name}\n")
    return digest


def build(out: Path, configs: list[Path] | None = None) -> dict:
    members, dists = collect(list(configs or []))
    found = leaks(members)
    if found:
        raise BuildRefused("build_path_in_bundle", ", ".join(found[:5]))
    manifest = manifest_for(members, dists)
    installer.check_manifest(manifest)  # what the installer would refuse, refused here first
    digest = write_archive(out, manifest, members)
    return {
        "result": "built",
        "bundle": str(out),
        "sha256": digest,
        "bytes": out.stat().st_size,
        "files": len(members),
        "unpacked_bytes": sum(len(m.data) for m in members),
        "distributions": len(dists),
        "target": manifest["target"],
        "source": manifest["source"],
    }
