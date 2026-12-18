"""Measure the offline bundle against the naive way to carry an environment in.

    python -m fde_lab.airgap.evaluate

The naive way is what is often done under deadline: copy the build machine's site-packages to
the customer and put it on the path. Both are measured on this machine for the same things: what
they carry, whether they name the build machine, where our code is imported from, what a lookup
and a connection outside the customer's network do, and whether a changed file is noticed.

Everything here runs on one machine with synthetic data only. "Outside the network" is a
documentation address (192.0.2.1) and a name under `.invalid`, so a probe that is not refused
reaches nothing that answers.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import time
from pathlib import Path

from . import install as installer
from .bundle import build, build_paths

DEV_TOOLS = ("pip", "pytest", "_pytest", "ruff", "httpx")
PROBE_NAME = "egress-probe.invalid"

PROBE = r"""
import json, socket, sys
out = {}
try:
    import fde_lab
    out["fde_lab"] = fde_lab.__file__
except ImportError as exc:
    out["fde_lab"] = None
try:
    socket.getaddrinfo(sys.argv[1], 443)
    out["lookup"] = "resolved"
except OSError as exc:
    out["lookup"] = type(exc).__name__
try:
    socket.create_connection(("192.0.2.1", 9), timeout=1).close()
    out["connect"] = "connected"
except OSError as exc:
    out["connect"] = type(exc).__name__
print(json.dumps(out))
"""


def _files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file() and not p.is_symlink()]


def _naming_build_machine(root: Path) -> int:
    needles = [p.encode() for p in build_paths()]
    return sum(1 for p in _files(root) if any(n in p.read_bytes() for n in needles))


def _probe(argv: list[str]) -> dict:
    out = subprocess.run(
        argv + ["-c", PROBE, PROBE_NAME],
        capture_output=True,
        text=True,
        timeout=60,
        env={"PATH": "/usr/bin:/bin"},
        check=True,
    )
    return json.loads(out.stdout.strip().splitlines()[-1])


def naive(workdir: Path) -> dict:
    """Copy this environment's site-packages and run Python with it on the path."""
    source = Path(sysconfig.get_paths()["purelib"])
    copy = workdir / "naive-site-packages"
    shutil.copytree(source, copy, symlinks=True)
    files = _files(copy)
    # `-S` then `addsitedir`, so the copy's .pth files are processed as they would be.
    prelude = f"import site; site.addsitedir({str(copy)!r});"
    found = subprocess.run(
        [sys.executable, "-I", "-S", "-c", prelude + PROBE, PROBE_NAME],
        capture_output=True,
        text=True,
        timeout=60,
        env={"PATH": "/usr/bin:/bin"},
        check=True,
    )
    probe = json.loads(found.stdout.strip().splitlines()[-1])
    imported = probe["fde_lab"]
    return {
        "bytes": sum(p.stat().st_size for p in files),
        "files": len(files),
        "dev_tools": sorted(t for t in DEV_TOOLS if (copy / t).exists()),
        "naming_build_machine": _naming_build_machine(copy),
        "code_inside_copy": bool(imported) and Path(imported).resolve().is_relative_to(copy),
        "lookup": probe["lookup"],
        "connect": probe["connect"],
        "changed_file_noticed": False,  # nothing records what was copied, so nothing can check
    }


def bundled(workdir: Path) -> dict:
    t = time.monotonic()
    first = build(workdir / "a" / "fde-lab.tar.gz")
    build_s = time.monotonic() - t
    second = build(workdir / "b" / "fde-lab.tar.gz")
    bundle, digest = Path(first["bundle"]), first["sha256"]

    prefix = workdir / "prefix"
    t = time.monotonic()
    result = installer.install(bundle, digest, prefix)
    install_s = time.monotonic() - t
    t = time.monotonic()
    again = installer.install(bundle, digest, prefix)
    again_s = time.monotonic() - t
    release = prefix / "releases" / result["release"]
    python = str(release / "venv" / "bin" / "python")
    probe = _probe([python, "-I"])

    # Change one file of our code the way an attacker or a hurried hotfix would, and run again.
    target = release / "lib" / "fde_lab" / "deploy" / "checks.py"
    os.chmod(target.parent, 0o755)
    os.chmod(target, 0o644)
    target.write_text(target.read_text() + "\n# changed on the host\n")
    repaired = installer.install(bundle, digest, prefix)

    files = installer.verify_installed(release, digest, [])
    return {
        "bytes": first["bytes"],
        "unpacked_bytes": first["unpacked_bytes"],
        "files": first["files"],
        "distributions": first["distributions"],
        "dev_tools": sorted(t for t in DEV_TOOLS if (release / "lib" / t).exists()),
        "naming_build_machine": _naming_build_machine(release / "lib"),
        "code_inside_copy": Path(probe["fde_lab"]).resolve().is_relative_to(release.resolve()),
        "lookup": probe["lookup"],
        "connect": probe["connect"],
        "changed_file_noticed": repaired["result"] == "repaired"
        and "changed:lib/fde_lab/deploy/checks.py" in repaired["repaired"],
        "intact_after_repair": files == [],
        "same_bytes_twice": first["sha256"] == second["sha256"],
        "results": [result["result"], again["result"], repaired["result"]],
        "timings": {
            "build_s": round(build_s, 2),
            "install_s": round(install_s, 2),
            "unchanged_s": round(again_s, 3),
        },
    }


def startup(python: str, repeats: int = 5) -> float:
    """Median seconds to import the API, which is what every process start pays."""
    times = []
    for _ in range(repeats):
        t = time.monotonic()
        subprocess.run(
            [python, "-c", "import fde_lab.auth.__main__"], check=True, capture_output=True
        )
        times.append(time.monotonic() - t)
    return round(sorted(times)[len(times) // 2], 2)


def compare(workdir: Path) -> dict:
    out = {"naive": naive(workdir), "bundle": bundled(workdir)}
    release = next((workdir / "prefix" / "releases").iterdir())
    out["startup_s"] = {
        "bundle": startup(str(release / "venv" / "bin" / "python")),
        "build_environment": startup(sys.executable),
    }
    return out


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        result = compare(Path(tmp))
        for path in Path(tmp).rglob("*"):  # the release is read-only; let the cleanup remove it
            if path.is_dir() and not path.is_symlink():
                os.chmod(path, 0o755)
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
