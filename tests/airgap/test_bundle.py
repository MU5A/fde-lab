"""The bundle: what it carries, what it leaves out, that it names nothing of the build machine,
and that the same inputs give the same bytes."""

from __future__ import annotations

import ast
import hashlib
import json
import sys
from pathlib import Path

import pytest

from fde_lab.airgap import bundle as bundler
from fde_lab.airgap import install as installer
from fde_lab.airgap.bundle import BuildRefused, Member, build, closure, leaks

from .conftest import REPO

# The run-time closure of fde-lab[auth,db] on this lab's pins. A new dependency changes this on
# purpose, and the test says so.
RUNTIME = {
    "annotated-doc",
    "annotated-types",
    "anyio",
    "cffi",
    "click",
    "cryptography",
    "fastapi",
    "h11",
    "idna",
    "opentelemetry-api",
    "psycopg",
    "psycopg-binary",
    "psycopg-pool",
    "pycparser",
    "pydantic",
    "pydantic-core",
    "pyjwt",
    "starlette",
    "typing-extensions",
    "typing-inspection",
    "uvicorn",
}


def test_the_closure_is_exactly_what_runs(bundle):
    assert set(closure()) - {"fde-lab"} == RUNTIME
    assert {d["name"] for d in bundle.manifest()["distributions"]} == RUNTIME


def test_development_tools_are_left_out(bundle):
    top = {m[0].name.split("/")[1] for m in bundle.members() if m[0].name.startswith("lib/")}
    for tool in ("pip", "pytest", "_pytest", "ruff", "httpx", "setuptools", "packaging"):
        assert tool not in top
    assert "fde_lab" in top and "fastapi" in top


def test_the_manifest_comes_first_and_describes_every_member(bundle):
    members = bundle.members()
    assert members[0][0].name == installer.MANIFEST
    manifest = json.loads(members[0][1])
    files = {f["path"]: f for f in manifest["files"]}
    assert [m[0].name for m in members[1:]] == sorted(files)
    for info, data in members[1:]:
        entry = files[info.name]
        assert (entry["size"], entry["sha256"]) == (len(data), hashlib.sha256(data).hexdigest())
        assert info.mode == entry["mode"] and entry["mode"] in (0o644, 0o755)
        assert info.isreg()


def test_members_carry_no_time_owner_or_build_artefacts(bundle):
    for info, _data in bundle.members():
        assert (info.mtime, info.uid, info.gid, info.uname, info.gname) == (
            bundler.FIXED_MTIME,
            0,
            0,
            "",
            "",
        )
        name = info.name
        assert "__pycache__" not in name and not name.endswith(".pyc")
        assert not name.endswith(("/RECORD", "/INSTALLER", "/REQUESTED", "/direct_url.json"))


def test_the_same_inputs_give_the_same_bytes(bundle, tmp_path):
    again = build(tmp_path / "again.tar.gz", [REPO / "deploy" / "airgap.toml"])
    assert again["sha256"] == bundle.sha256
    assert (tmp_path / "again.tar.gz").read_bytes() == bundle.path.read_bytes()


def test_the_digest_file_is_what_sha256sum_reads(bundle):
    line = bundle.path.with_name(bundle.path.name + ".sha256").read_text()
    assert line == f"{bundle.sha256}  {bundle.path.name}\n"
    assert hashlib.sha256(bundle.path.read_bytes()).hexdigest() == bundle.sha256


def test_nothing_in_the_bundle_names_the_build_machine(bundle):
    needles = [p.encode() for p in bundler.build_paths()]
    assert str(REPO) in bundler.build_paths() and sys.prefix in bundler.build_paths()
    assert [m[0].name for m in bundle.members() if any(n in m[1] for n in needles)] == []


def test_a_file_naming_the_build_machine_is_found():
    checkout = str(REPO).encode()
    members = [
        Member("lib/a.py", b"x = 1\n", 0o644),
        Member("lib/b.pth", checkout + b"/src\n", 0o644),
        Member("lib/c.pyc", b"\x00" + sys.base_prefix.encode() + b"/lib", 0o644),
    ]
    assert leaks(members) == ["lib/b.pth", "lib/c.pyc"]


def test_another_machines_build_folder_is_not_a_leak():
    # What a wheel built on someone else's CI runner carries, e.g. in its SBOM.
    members = [Member("lib/x.json", b"path+file:///home/runner/work/other/other", 0o644)]
    assert leaks(members) == []


def test_the_build_refuses_a_bundle_that_would_name_the_build_machine(monkeypatch, tmp_path):
    real = bundler.collect

    def planted(configs):
        members, dists = real(configs)
        return members + [Member("lib/zz.pth", sys.prefix.encode(), 0o644)], dists

    monkeypatch.setattr(bundler, "collect", planted)
    with pytest.raises(BuildRefused) as err:
        build(tmp_path / "x.tar.gz")
    assert err.value.code == "build_path_in_bundle"
    assert not (tmp_path / "x.tar.gz").exists()


def test_the_build_refuses_a_manifest_the_installer_would_refuse(monkeypatch, tmp_path):
    real = bundler.collect

    def odd_mode(configs):
        members, dists = real(configs)
        return members + [Member("lib/zz.py", b"x = 1\n", 0o600)], dists

    monkeypatch.setattr(bundler, "collect", odd_mode)
    with pytest.raises(installer.InstallRefused) as err:
        build(tmp_path / "x.tar.gz")
    assert err.value.code == "bad_mode"
    assert not (tmp_path / "x.tar.gz").exists()


def test_the_installer_in_the_bundle_is_the_one_in_the_source(bundle):
    [data] = [d for i, d in bundle.members() if i.name == "install.py"]
    assert data == Path(installer.__file__).read_bytes()


def test_the_installer_imports_only_the_standard_library():
    tree = ast.parse(Path(installer.__file__).read_text())
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "a relative import would need the package"
            names.add(node.module.split(".")[0])
    assert names <= set(sys.stdlib_module_names) | {"__future__"}


def test_the_example_configuration_is_shipped_and_checked(bundle):
    names = [i.name for i, _d in bundle.members()]
    assert "config/airgap.toml" in names


def test_a_configuration_with_a_secret_is_refused(tmp_path):
    config = tmp_path / "bad.toml"
    config.write_text(
        'state_dir = "/var/lib/x"\nissuer = "http://idp.acme.internal/realms/acme"\n'
        'db_password = "hunter2"\n'
    )
    with pytest.raises(BuildRefused) as err:
        build(tmp_path / "x.tar.gz", [config])
    assert (err.value.code, err.value.detail) == ("config_refused", "bad.toml: secret_in_config")


def test_two_files_for_one_path_are_refused(tmp_path):
    config = REPO / "deploy" / "airgap.toml"
    with pytest.raises(BuildRefused) as err:
        build(tmp_path / "x.tar.gz", [config, config])
    assert err.value.code == "two_files_one_path"


def test_a_missing_dependency_is_refused():
    with pytest.raises(BuildRefused) as err:
        closure("fde-lab-no-such-project", frozenset())
    assert err.value.code == "dependency_not_installed"


def test_the_manifest_records_the_target_and_the_source(bundle):
    manifest = bundle.manifest()
    assert manifest["target"] == installer.target()
    assert manifest["format"] == installer.FORMAT
    assert set(manifest["source"]) == {"commit", "dirty"}
    assert manifest["check_imports"] == bundler.CHECK_IMPORTS
