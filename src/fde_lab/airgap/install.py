"""Install an offline bundle on a host with no network. Standard library only.

    python3 install.py <bundle.tar.gz> --sha256 <digest> --prefix <dir> [--allow <net|name>]...

This file runs before anything of ours is installed on the customer's host, so it imports nothing
outside the standard library, and its tests run it with `python -I -S` to prove that. It ships
inside the bundle and beside it. The operator checks the bundle's digest with the operating
system's own tool first (`shasum -a 256`, `sha256sum`) against the digest given out of band, then
runs this, which checks it again before opening the archive.

    <prefix>/
      releases/<id>/       one complete bundle each: lib/, venv/, config/, MANIFEST.json
      staging/             a bundle being installed; cleared at the start of every run
      current              symlink to the release in use, replaced atomically
      install.lock         held while an install runs

Exit codes: 0 installed, unchanged or repaired; 1 refused, and nothing in use changed. The last
line printed is JSON.
"""

from __future__ import annotations

import argparse
import fcntl
import gzip
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import sysconfig
import tarfile
import time
import venv
import zlib
from pathlib import Path, PurePosixPath

FORMAT = "fde-lab-bundle/1"
MANIFEST = "MANIFEST.json"
TOP_LEVEL = frozenset({"install.py", "lib", "config"})
MODES = frozenset({0o644, 0o755})
MAX_MANIFEST_BYTES = 8 * 1024 * 1024
MAX_FILES = 20_000
MAX_FILE_BYTES = 128 * 1024 * 1024
MAX_TOTAL_BYTES = 512 * 1024 * 1024
PTH_NAME = "fde_lab_bundle.pth"
POLICY_FILE = "egress.json"
# A documentation address (RFC 5737): nothing answers it, so even a broken guard sends nothing
# anywhere that matters. The check needs only to see the guard refuse it.
PROBE = ("192.0.2.1", 9)


class InstallRefused(RuntimeError):
    """`code` is fixed text. `detail` names files or versions, never file contents."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def _kill_point(point: str) -> None:
    """For the kill drill: die here, as a power cut or an operator's kill -9 would."""
    if os.environ.get("FDE_AIRGAP_KILL_AT") == point:
        os.kill(os.getpid(), signal.SIGKILL)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def safe_name(name: str) -> bool:
    """A member name that can only land inside the release folder."""
    if not name or "\\" in name or "\x00" in name:
        return False
    parts = PurePosixPath(name).parts
    if not parts or parts[0] not in TOP_LEVEL:  # also refuses an absolute path: parts[0] is "/"
        return False
    if name != "/".join(parts):  # catches "a//b", "a/./b" and a trailing slash
        return False
    return all(p not in ("", ".", "..") and len(p) <= 255 for p in parts)


def target() -> dict:
    """What a bundle must have been built for to run on this interpreter."""
    return {
        "implementation": sys.implementation.name,
        "python": f"{sys.version_info.major}.{sys.version_info.minor}",
        "platform": sysconfig.get_platform(),
    }


def check_manifest(manifest: object) -> dict[str, dict]:
    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
        raise InstallRefused("unknown_format")
    for key in ("target", "files", "check_imports"):
        if key not in manifest:
            raise InstallRefused("manifest_incomplete", key)
    here = target()
    built = manifest["target"]
    if not isinstance(built, dict):
        raise InstallRefused("manifest_incomplete", "target")
    for key in ("implementation", "python", "platform"):
        if built.get(key) != here[key]:
            raise InstallRefused(f"wrong_{key}", f"bundle {built.get(key)}, host {here[key]}")
    files = manifest["files"]
    if not isinstance(files, list) or not files or len(files) > MAX_FILES:
        raise InstallRefused("manifest_files_bad")
    out: dict[str, dict] = {}
    total = 0
    for entry in files:
        if not isinstance(entry, dict) or set(entry) != {"path", "size", "sha256", "mode"}:
            raise InstallRefused("manifest_files_bad")
        path, size, digest, mode = entry["path"], entry["size"], entry["sha256"], entry["mode"]
        if not isinstance(path, str) or not safe_name(path):
            raise InstallRefused("unsafe_path", repr(path)[:80])
        if path in out:
            raise InstallRefused("duplicate_path", path)
        if type(size) is not int or not 0 <= size <= MAX_FILE_BYTES:
            raise InstallRefused("file_too_large", path)
        if not isinstance(digest, str) or len(digest) != 64 or digest.strip("0123456789abcdef"):
            raise InstallRefused("manifest_files_bad", path)
        if mode not in MODES:
            raise InstallRefused("bad_mode", path)
        total += size
        out[path] = entry
    if total > MAX_TOTAL_BYTES:
        raise InstallRefused("bundle_too_large")
    if "install.py" not in out or not any(p.startswith("lib/fde_lab/") for p in out):
        raise InstallRefused("manifest_incomplete", "contents")
    imports = manifest["check_imports"]
    if not isinstance(imports, list) or not all(
        isinstance(m, str) and m.replace("_", "a").replace(".", "a").isalnum() for m in imports
    ):
        raise InstallRefused("manifest_incomplete", "check_imports")
    return out


def extract(bundle: Path, staging: Path) -> tuple[dict, dict[str, dict]]:
    """Extract exactly the files the manifest names, each checked by size and digest.

    `tarfile`'s own `extractall` is not used: a member can be a link, a device, or a name with
    `..` in it, and without an extraction filter, the default before Python 3.14, it writes them.
    Here only regular files are written, one by one, after their names are checked.
    """
    seen: set[str] = set()
    with tarfile.open(bundle, "r:gz") as tar:
        first = tar.next()
        if first is None or first.name != MANIFEST or not first.isreg():
            raise InstallRefused("manifest_not_first")
        if first.size > MAX_MANIFEST_BYTES:
            raise InstallRefused("manifest_too_large")
        handle = tar.extractfile(first)
        assert handle is not None
        try:
            manifest = json.loads(handle.read())
        except ValueError as exc:
            raise InstallRefused("manifest_not_json") from exc
        files = check_manifest(manifest)
        while (member := tar.next()) is not None:
            name = member.name
            if not member.isreg():
                raise InstallRefused("not_a_regular_file", repr(name)[:80])
            if name not in files:
                raise InstallRefused("not_in_manifest", repr(name)[:80])
            if name in seen:
                raise InstallRefused("duplicate_member", name)
            seen.add(name)
            entry = files[name]
            if member.size != entry["size"]:
                raise InstallRefused("size_mismatch", name)
            dest = staging / name
            try:
                os.makedirs(dest.parent, exist_ok=True)
                # Only regular files are ever written, so no folder here can be a link; checked
                # anyway, because the cost of being wrong is a file outside the release.
                if not dest.parent.resolve().is_relative_to(staging.resolve()):
                    raise InstallRefused("unsafe_path", name)
                fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except OSError as exc:  # a file where a folder must be, or the reverse
                raise InstallRefused("unsafe_path", name) from exc
            source = tar.extractfile(member)
            assert source is not None
            digest = hashlib.sha256()
            with os.fdopen(fd, "wb") as out:
                while block := source.read(1 << 20):
                    digest.update(block)
                    out.write(block)
            if digest.hexdigest() != entry["sha256"]:
                raise InstallRefused("file_digest_mismatch", name)
            os.chmod(dest, entry["mode"])
        missing = sorted(set(files) - seen)
        if missing:
            raise InstallRefused("missing_files", ", ".join(missing[:3]))
    return manifest, files


def site_packages(venv_dir: Path) -> Path:
    return (
        venv_dir
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / ("site-packages")
    )


def make_venv(release: Path, allow: list[str]) -> None:
    """A virtual environment with no pip, whose one `.pth` puts the bundle's lib on the path and
    turns the egress guard on before anything else runs."""
    venv_dir = release / "venv"
    venv.EnvBuilder(with_pip=False, symlinks=True, clear=False).create(venv_dir)
    for script in (venv_dir / "bin").glob("activate*"):
        script.unlink()  # they would name the staging folder
    site = site_packages(venv_dir)
    lib = os.path.relpath(release / "lib", site)
    (site / PTH_NAME).write_text(
        f"{lib}\nimport sys, fde_lab.airgap.egress as _g; _g.enforce_installed(sys.prefix)\n"
    )
    (venv_dir / POLICY_FILE).write_text(json.dumps({"allow": allow}, sort_keys=True))


CHECK = r"""
import importlib, importlib.util, json, socket, sys
out = {"prefix": sys.prefix}
from fde_lab.airgap import egress
out["guard"] = egress.status()
# The policy first, before anything slow is imported: a bad --allow is refused at once.
try:
    egress.Policy.parse(json.load(open(sys.prefix + "/egress.json")))
    out["policy_error"] = None
except egress.PolicyError as exc:
    out["policy_error"] = exc.code
    print(json.dumps(out))
    raise SystemExit(0)
import fde_lab
out["fde_lab"] = fde_lab.__file__
failed = []
for name in json.loads(sys.argv[1]):
    try:
        importlib.import_module(name)
    except Exception as exc:
        failed.append(f"{name}: {type(exc).__name__}")
out["import_failures"] = failed
out["pip"] = importlib.util.find_spec("pip") is not None
try:
    socket.create_connection((sys.argv[2], int(sys.argv[3])), timeout=1).close()
    out["probe"] = "connected"
except egress.EgressDenied:
    out["probe"] = "denied"
except OSError as exc:
    out["probe"] = type(exc).__name__
print(json.dumps(out))
"""


def check(release: Path, imports: list[str]) -> dict:
    """Run the release's own interpreter, isolated from the operator's environment, and require:
    the guard on from the policy file, our code from this release, every import, no pip, and a
    connection outside the policy refused."""
    python = release / "venv" / "bin" / "python"
    env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
    result = subprocess.run(
        [str(python), "-I", "-c", CHECK, json.dumps(imports), PROBE[0], str(PROBE[1])],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    if result.returncode != 0:
        tail = result.stderr.strip().splitlines()[-1:] or ["no output"]
        raise InstallRefused("check_failed", tail[0][:200])
    found = json.loads(result.stdout.strip().splitlines()[-1])
    judge(found, release)
    return found


def judge(found: dict, release: Path) -> None:
    """Refuse unless the release's interpreter showed everything an installed release needs."""
    if found["policy_error"] is not None:
        raise InstallRefused("policy_invalid", found["policy_error"])
    problems = []
    if not found["guard"]["active"] or found["guard"]["source"] != "policy_file":
        problems.append("guard_inactive")
    lib = (release / "lib").resolve()
    if lib not in Path(found["fde_lab"]).resolve().parents:
        problems.append("code_not_from_release")
    if found["import_failures"]:
        problems.append("imports_failed:" + ";".join(found["import_failures"][:3]))
    if found["pip"]:
        problems.append("pip_present")
    if found["probe"] != "denied":
        problems.append(f"probe_{found['probe']}")
    if problems:
        raise InstallRefused("check_failed", ",".join(problems))


def read_only(root: Path) -> None:
    """Make lib/ read-only, so Python writes no bytecode into it and any file found there later
    that the manifest does not name was put there by someone."""
    for dirpath, _dirs, _files in os.walk(root, topdown=False):
        os.chmod(dirpath, 0o555)
    for path in root.rglob("*"):
        if path.is_file():
            os.chmod(path, 0o555 if path.stat().st_mode & 0o100 else 0o444)


def writable_tree(root: Path) -> None:
    for dirpath, _dirs, _files in os.walk(root):
        os.chmod(dirpath, 0o755)


def remove_tree(root: Path) -> None:
    if root.is_symlink() or root.is_file():
        root.unlink()
        return
    if root.exists():
        writable_tree(root)
        shutil.rmtree(root)


def verify_installed(release: Path, digest: str, allow: list[str]) -> list[str]:
    """What differs between an installed release and its bundle. Empty means intact."""
    problems = []
    try:
        record = json.loads((release / "INSTALLED.json").read_text())
        manifest = json.loads((release / MANIFEST).read_text())
    except (OSError, ValueError):
        return ["record_missing"]
    if record.get("sha256") != digest:
        return ["record_mismatch"]
    files = {e["path"]: e for e in manifest["files"]}
    for path, entry in sorted(files.items()):
        on_disk = release / path
        if not on_disk.is_file() or on_disk.is_symlink():
            problems.append(f"missing:{path}")
        elif sha256_file(on_disk) != entry["sha256"]:
            problems.append(f"changed:{path}")
    for path in sorted((release / "lib").rglob("*")):
        rel = path.relative_to(release).as_posix()
        if (path.is_file() or path.is_symlink()) and rel not in files:
            problems.append(f"added:{rel}")
    pth = site_packages(release / "venv") / PTH_NAME
    expected_pth = (
        f"{os.path.relpath(release / 'lib', pth.parent)}\n"
        "import sys, fde_lab.airgap.egress as _g; _g.enforce_installed(sys.prefix)\n"
    )
    if not pth.is_file() or pth.read_text() != expected_pth:
        problems.append("changed:venv/" + PTH_NAME)
    try:
        policy = json.loads((release / "venv" / POLICY_FILE).read_text())
    except (OSError, ValueError):
        policy = None
    if policy != {"allow": allow}:
        problems.append("policy_differs")
    return problems


def point_current(prefix: Path, release_id: str) -> None:
    link = prefix / "current"
    tmp = prefix / f".current.{os.getpid()}"
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    os.symlink(Path("releases") / release_id, tmp)
    os.replace(tmp, link)


def install(bundle: Path, sha256: str, prefix: Path, allow: list[str] | None = None) -> dict:
    allow = sorted(set(allow or []))
    if len(sha256) != 64 or sha256.strip("0123456789abcdef"):
        raise InstallRefused("bad_digest_argument")
    started = time.monotonic()
    # The digest first, before the archive is opened: nothing in a bundle that does not match is
    # read, let alone run.
    try:
        actual = sha256_file(bundle)
    except OSError as exc:
        raise InstallRefused("bundle_unreadable", type(exc).__name__) from exc
    if actual != sha256:
        raise InstallRefused("digest_mismatch")
    prefix.mkdir(parents=True, exist_ok=True)
    prefix = prefix.resolve()
    lock = open(prefix / "install.lock", "a")  # noqa: SIM115 held for the whole install
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        lock.close()
        raise InstallRefused("install_in_progress") from exc
    try:
        return _install_locked(bundle, sha256, prefix, allow, started)
    finally:
        lock.close()


def _install_locked(bundle: Path, sha256: str, prefix: Path, allow: list[str], started) -> dict:
    release_id = sha256[:16]
    releases = prefix / "releases"
    release = releases / release_id
    staging_root = prefix / "staging"
    # Anything in staging is from a run that died; it was never in use.
    cleared = sorted(p.name for p in staging_root.iterdir()) if staging_root.exists() else []
    remove_tree(staging_root)
    staging_root.mkdir(parents=True)
    releases.mkdir(exist_ok=True)

    result = "installed"
    repaired: list[str] = []
    if release.exists():
        problems = verify_installed(release, sha256, allow)
        if not problems:
            point_current(prefix, release_id)
            return {
                "result": "unchanged",
                "release": release_id,
                "python": str(release / "venv" / "bin" / "python"),
                "cleared_staging": cleared,
                "seconds": round(time.monotonic() - started, 3),
            }
        result, repaired = "repaired", problems

    staging = staging_root / release_id
    staging.mkdir()
    try:
        try:
            manifest, _files = extract(bundle, staging)
        except (tarfile.TarError, EOFError, zlib.error, gzip.BadGzipFile) as exc:
            raise InstallRefused("bundle_unreadable", type(exc).__name__) from exc
        _kill_point("after_extract")
        make_venv(staging, allow)
        _kill_point("after_venv")
        read_only(staging / "lib")
        found = check(staging, manifest["check_imports"])
        _kill_point("after_check")
        (staging / MANIFEST).write_text(json.dumps(manifest, sort_keys=True))
        (staging / "INSTALLED.json").write_text(
            json.dumps({"sha256": sha256, "target": target(), "allow": allow}, sort_keys=True)
        )
    except BaseException:
        remove_tree(staging)
        raise
    if release.exists():
        # Keep the damaged copy for whoever investigates; it is never used again.
        aside = releases / f".damaged-{release_id}-{int(time.time())}"
        os.replace(release, aside)
    os.replace(staging, release)
    _kill_point("after_rename")
    point_current(prefix, release_id)
    return {
        "result": result,
        "release": release_id,
        "python": str(release / "venv" / "bin" / "python"),
        "guard": found["guard"],
        "repaired": repaired[:20],
        "cleared_staging": cleared,
        "seconds": round(time.monotonic() - started, 3),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="install.py")
    parser.add_argument("bundle", type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--prefix", required=True, type=Path)
    parser.add_argument("--allow", action="append", default=[])
    args = parser.parse_args(argv)
    try:
        outcome = install(args.bundle, args.sha256.lower(), args.prefix, args.allow)
    except InstallRefused as exc:
        print(f"install refused: {exc.code}: {exc.detail}", file=sys.stderr)
        print(json.dumps({"result": "refused", "code": exc.code, "detail": exc.detail}))
        return 1
    print(json.dumps(outcome, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
