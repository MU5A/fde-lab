"""The installer: it runs with the standard library alone, installs only what the digest and the
manifest vouch for, refuses everything else having written nothing, notices a changed release on
the next run, and survives being killed at any step."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from fde_lab.airgap import install as installer
from fde_lab.airgap.install import InstallRefused, install, judge

from .conftest import copy_prefix, entry, make_writable, regular, write_bundle

INSTALLER = Path(installer.__file__)


def run_installer(bundle, prefix, *args, env_extra=None, digest=None):
    """The installer as the operator runs it: a file, with nothing but the standard library."""
    env = {"PATH": "/usr/bin:/bin", **(env_extra or {})}
    return subprocess.run(
        [sys.executable, "-I", "-S", str(INSTALLER), str(bundle.path)]
        + ["--sha256", digest or bundle.sha256, "--prefix", str(prefix), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=300,
    )


def last_json(result) -> dict:
    return json.loads(result.stdout.strip().splitlines()[-1])


def nothing_installed(prefix: Path) -> bool:
    releases = prefix / "releases"
    staging = prefix / "staging"
    return (
        not (releases.exists() and any(releases.iterdir()))
        and not (staging.exists() and any(staging.iterdir()))
        and not (prefix / "current").is_symlink()
    )


def release_dir(prefix: Path) -> Path:
    return (prefix / "current").resolve()


def refused(bundle, prefix, code: str, allow=None) -> InstallRefused:
    with pytest.raises(InstallRefused) as err:
        install(bundle.path, bundle.sha256, prefix, allow)
    assert err.value.code == code, err.value
    return err.value


@pytest.fixture(scope="module")
def installed(bundle, tmp_path_factory):
    prefix = tmp_path_factory.mktemp("installed") / "prefix"
    result = run_installer(bundle, prefix, "--allow", "10.20.0.0/16", "--allow", "db.acme.internal")
    yield prefix, result
    make_writable(prefix)


class TestAFreshInstall:
    def test_it_installs_with_the_standard_library_alone(self, installed, bundle):
        prefix, result = installed
        assert result.returncode == 0, result.stderr
        out = last_json(result)
        assert out["result"] == "installed"
        assert out["release"] == bundle.sha256[:16]
        assert out["guard"] == {
            "active": True,
            "source": "policy_file",
            "allow": ["10.20.0.0/16", "db.acme.internal"],
        }

    def test_current_points_at_the_release(self, installed, bundle):
        prefix, _ = installed
        assert os.readlink(prefix / "current") == f"releases/{bundle.sha256[:16]}"

    def test_the_release_interpreter_runs_our_code_from_the_release_with_the_guard_on(
        self, installed
    ):
        prefix, _ = installed
        python = prefix / "current" / "venv" / "bin" / "python"
        code = (
            "import json, importlib.util, fde_lab; from fde_lab.airgap import egress;"
            "print(json.dumps({'file': fde_lab.__file__, 'guard': egress.status(),"
            "'pip': importlib.util.find_spec('pip') is not None}))"
        )
        out = json.loads(
            subprocess.run([str(python), "-c", code], capture_output=True, text=True).stdout
        )
        assert Path(out["file"]).resolve().is_relative_to(release_dir(prefix) / "lib")
        assert out["guard"]["active"] and out["guard"]["source"] == "policy_file"
        assert out["pip"] is False

    def test_without_site_there_is_no_code_to_run(self, installed):
        # The .pth line that puts the bundle on the path is the one that turns the guard on.
        prefix, _ = installed
        python = prefix / "current" / "venv" / "bin" / "python"
        result = subprocess.run(
            [str(python), "-S", "-c", "import fde_lab"], capture_output=True, text=True
        )
        assert result.returncode != 0 and "ModuleNotFoundError" in result.stderr

    def test_our_code_put_on_the_path_by_hand_without_the_guard_refuses_to_run(self, installed):
        prefix, _ = installed
        python = prefix / "current" / "venv" / "bin" / "python"
        lib = release_dir(prefix) / "lib"
        for module in ("fde_lab.deploy", "fde_lab.deploy.serve"):
            result = subprocess.run(
                [str(python), "-S", "-m", module, "status", "--config", "x"],
                capture_output=True,
                text=True,
                env={"PYTHONPATH": str(lib), "PATH": "/usr/bin:/bin"},
            )
            assert result.returncode != 0
            assert "egress_guard_inactive" in result.stderr

    def test_native_libraries_keep_their_execute_bit(self, installed, bundle):
        prefix, _ = installed
        release = release_dir(prefix)
        executables = [f["path"] for f in bundle.manifest()["files"] if f["mode"] == 0o755]
        assert executables  # the native libraries
        for path in executables:
            assert os.access(release / path, os.X_OK), path

    def test_lib_is_read_only_and_no_bytecode_is_written(self, installed):
        prefix, _ = installed
        lib = release_dir(prefix) / "lib"
        assert not os.access(lib / "fde_lab", os.W_OK)
        assert list(lib.rglob("*.pyc")) == []

    def test_the_venv_scripts_do_not_name_the_staging_folder(self, installed):
        prefix, _ = installed
        for script in (release_dir(prefix) / "venv" / "bin").iterdir():
            if script.is_file() and not script.is_symlink():
                assert b"staging" not in script.read_bytes()

    def test_running_it_again_changes_nothing(self, installed, bundle):
        prefix, _ = installed
        again = run_installer(
            bundle, prefix, "--allow", "10.20.0.0/16", "--allow", "db.acme.internal"
        )
        assert again.returncode == 0
        assert last_json(again)["result"] == "unchanged"


class TestTheDigest:
    def test_a_wrong_digest_is_refused_before_anything_is_written(self, bundle, prefix):
        result = run_installer(bundle, prefix, digest="0" * 64)
        assert result.returncode == 1
        assert last_json(result) == {"result": "refused", "code": "digest_mismatch", "detail": ""}
        assert not prefix.exists()

    def test_one_changed_byte_is_refused(self, bundle, prefix, tmp_path):
        data = bytearray(bundle.path.read_bytes())
        data[len(data) // 2] ^= 1
        changed = tmp_path / "changed.tar.gz"
        changed.write_bytes(bytes(data))
        with pytest.raises(InstallRefused) as err:
            install(changed, bundle.sha256, prefix)
        assert err.value.code == "digest_mismatch"
        assert not prefix.exists()

    @pytest.mark.parametrize("digest", ["", "abc", "g" * 64, "A" * 63])
    def test_a_malformed_digest_argument_is_refused(self, bundle, prefix, digest):
        with pytest.raises(InstallRefused) as err:
            install(bundle.path, digest, prefix)
        assert err.value.code == "bad_digest_argument"

    def test_an_unreadable_bundle_is_refused(self, prefix, tmp_path):
        with pytest.raises(InstallRefused) as err:
            install(tmp_path / "missing.tar.gz", "0" * 64, prefix)
        assert err.value.code == "bundle_unreadable"


def _add(manifest, members, name, data, mode=0o644, info=None):
    manifest["files"].append(entry(name, data, mode))
    return [*members, (info, data) if info is not None else regular(name, data, mode)]


def _link(name, target, kind=tarfile.SYMTYPE):
    info = tarfile.TarInfo(name)
    info.type, info.linkname = kind, target
    return info


class TestHostileBundles:
    """Each starts from the real bundle, changes one thing, and carries its own correct digest."""

    @pytest.mark.parametrize(
        "name",
        [
            "../evil.py",
            "lib/../../evil.py",
            "/tmp/evil.py",
            "lib//fde_lab/evil.py",
            "lib/./evil.py",
            "lib\\evil.py",
            "lib/evil\\..\\..\\x.py",
            "lib/evil\x00.py",
            "lib/" + "e" * 256 + ".py",
            "evil.py",
            "lib/evil.py/",
        ],
    )
    def test_a_path_that_could_leave_the_release_is_refused(self, hostile, prefix, name):
        bad = hostile(lambda m, rest: _add(m, rest, name, b"x = 1\n"))
        refused(bad, prefix, "unsafe_path")
        assert nothing_installed(prefix)
        assert not (prefix.parent / "evil.py").exists()

    @pytest.mark.parametrize(
        "info",
        [
            _link("lib/evil", "/etc/passwd"),
            _link("lib/evil", "lib/fde_lab/__init__.py", tarfile.LNKTYPE),
            _link("lib/evil", "", tarfile.DIRTYPE),
            _link("lib/evil", "", tarfile.FIFOTYPE),
        ],
        ids=["symlink", "hardlink", "directory", "fifo"],
    )
    def test_anything_but_a_regular_file_is_refused(self, hostile, prefix, info):
        bad = hostile(lambda m, rest: _add(m, rest, "lib/evil", b"", info=info))
        refused(bad, prefix, "not_a_regular_file")
        assert nothing_installed(prefix)

    def test_a_member_the_manifest_does_not_name_is_refused(self, hostile, prefix):
        bad = hostile(lambda m, rest: [*rest, regular("lib/sitecustomize.py", b"import os\n")])
        refused(bad, prefix, "not_in_manifest")
        assert nothing_installed(prefix)

    def test_a_member_twice_is_refused(self, hostile, prefix):
        bad = hostile(lambda m, rest: [*rest, rest[-1]])
        refused(bad, prefix, "duplicate_member")

    def test_a_path_twice_in_the_manifest_is_refused(self, hostile, prefix):
        def change(m, rest):
            m["files"].append(dict(m["files"][-1]))
            return rest

        refused(hostile(change), prefix, "duplicate_path")

    def test_a_changed_file_is_refused(self, hostile, prefix):
        def change(m, rest):
            info, data = next(x for x in rest if x[0].name == "lib/fde_lab/deploy/checks.py")
            swapped = data.replace(b"def smoke", b"def smok_")
            return [(i, swapped if i.name == info.name else d) for i, d in rest]

        refused(hostile(change), prefix, "file_digest_mismatch")
        assert nothing_installed(prefix)

    def test_a_file_of_another_size_is_refused(self, hostile, prefix):
        def change(m, rest):
            return [(i, d + b"\n" if i.name == "install.py" else d) for i, d in rest]

        refused(hostile(change), prefix, "size_mismatch")

    def test_a_missing_file_is_refused(self, hostile, prefix):
        refused(hostile(lambda m, rest: rest[:-1]), prefix, "missing_files")
        assert nothing_installed(prefix)

    def test_a_file_where_a_folder_must_be_is_refused(self, hostile, prefix):
        def change(m, rest):
            rest = _add(m, rest, "lib/zz", b"a file\n")
            return _add(m, rest, "lib/zz/inside.py", b"x = 1\n")

        refused(hostile(change), prefix, "unsafe_path")

    @pytest.mark.parametrize("mode", [0o4755, 0o777, 0o600])
    def test_a_mode_other_than_644_or_755_is_refused(self, hostile, prefix, mode):
        refused(
            hostile(lambda m, rest: _add(m, rest, "lib/zz.py", b"x\n", mode)), prefix, "bad_mode"
        )

    def test_the_manifest_must_come_first(self, bundle, prefix, tmp_path):
        members = bundle.members()
        bad = write_bundle(tmp_path / "late.tar.gz", [*members[1:], members[0]])
        refused(bad, prefix, "manifest_not_first")

    def test_a_manifest_that_is_not_json_is_refused(self, bundle, prefix, tmp_path):
        members = bundle.members()
        head = regular(installer.MANIFEST, b"{not json")
        refused(
            write_bundle(tmp_path / "x.tar.gz", [head, *members[1:]]), prefix, "manifest_not_json"
        )

    @pytest.mark.parametrize(
        ("key", "value", "code"),
        [
            ("python", "3.99", "wrong_python"),
            ("platform", "linux-s390x", "wrong_platform"),
            ("implementation", "pypy", "wrong_implementation"),
        ],
    )
    def test_a_bundle_built_for_another_host_is_refused(self, hostile, prefix, key, value, code):
        def change(m, rest):
            m["target"][key] = value
            return rest

        err = refused(hostile(change), prefix, code)
        assert value in err.detail

    @pytest.mark.parametrize(
        ("edit", "code"),
        [
            (lambda m: m.update(format="fde-lab-bundle/0"), "unknown_format"),
            (lambda m: m.pop("files"), "manifest_incomplete"),
            (lambda m: m.pop("target"), "manifest_incomplete"),
            (lambda m: m.update(target="x"), "manifest_incomplete"),
            (lambda m: m.update(check_imports=["os; import evil"]), "manifest_incomplete"),
            (lambda m: m.update(files=[]), "manifest_files_bad"),
            (lambda m: m["files"][0].update(extra=1), "manifest_files_bad"),
            (lambda m: m["files"][0].update(sha256="z" * 64), "manifest_files_bad"),
            (lambda m: m["files"][0].update(size=True), "file_too_large"),
            (lambda m: m["files"][0].update(size=-1), "file_too_large"),
            (lambda m: m["files"][0].update(size=installer.MAX_FILE_BYTES + 1), "file_too_large"),
            (
                lambda m: m.update(files=[f for f in m["files"] if f["path"] != "install.py"]),
                "manifest_incomplete",
            ),
        ],
    )
    def test_a_manifest_that_is_wrong_is_refused(self, hostile, prefix, edit, code):
        def change(m, rest):
            edit(m)
            return rest

        refused(hostile(change), prefix, code)
        assert nothing_installed(prefix)

    def test_a_bundle_that_claims_too_much_in_total_is_refused(self, hostile, prefix):
        def change(m, rest):
            for f in m["files"][:5]:
                f["size"] = installer.MAX_FILE_BYTES
            return rest

        refused(hostile(change), prefix, "bundle_too_large")

    def test_too_many_files_are_refused(self, hostile, prefix, monkeypatch):
        monkeypatch.setattr(installer, "MAX_FILES", 100)
        refused(hostile(lambda m, rest: rest), prefix, "manifest_files_bad")

    def test_a_manifest_too_large_to_read_is_refused(self, hostile, prefix, monkeypatch):
        monkeypatch.setattr(installer, "MAX_MANIFEST_BYTES", 1000)
        refused(hostile(lambda m, rest: rest), prefix, "manifest_too_large")

    def test_an_archive_that_is_not_gzip_is_refused(self, prefix, tmp_path):
        import hashlib

        path = tmp_path / "plain.tar.gz"
        path.write_bytes(b"this is not an archive" * 100)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        with pytest.raises(InstallRefused) as err:
            install(path, digest, prefix)
        assert err.value.code == "bundle_unreadable"
        assert nothing_installed(prefix)


class TestSafeName:
    """The name check on its own. In an install a second check (the folder, resolved) and the
    operating system's name limit would refuse most of these too, so only this shows the first
    line holds by itself."""

    @pytest.mark.parametrize(
        "name",
        [
            "lib/../x.py",
            "lib/a/../../x.py",
            "lib/" + "e" * 256,
            "/lib/x.py",
            "lib\\x.py",
            "lib/x\x00.py",
            "",
            "x.py",
        ],
    )
    def test_names_that_could_leave_the_release_are_refused(self, name):
        assert installer.safe_name(name) is False

    @pytest.mark.parametrize(
        "name", ["install.py", "lib/fde_lab/__init__.py", "lib/" + "e" * 255, "config/a.toml"]
    )
    def test_plain_names_are_accepted(self, name):
        assert installer.safe_name(name) is True


class TestStaging:
    """`extract` writes only below the staging folder, even if something put a link there."""

    def test_a_folder_that_links_out_is_refused(self, bundle, tmp_path):
        staging, outside = tmp_path / "staging", tmp_path / "outside"
        staging.mkdir()
        outside.mkdir()
        (staging / "lib").symlink_to(outside)
        with pytest.raises(InstallRefused) as err:
            installer.extract(bundle.path, staging)
        assert err.value.code == "unsafe_path"
        assert list(outside.iterdir()) == []

    def test_a_file_that_links_out_is_not_written_through(self, bundle, tmp_path):
        staging, outside = tmp_path / "staging", tmp_path / "outside.py"
        staging.mkdir()
        outside.write_text("untouched\n")
        (staging / "install.py").symlink_to(outside)
        with pytest.raises(InstallRefused) as err:
            installer.extract(bundle.path, staging)
        assert err.value.code == "unsafe_path"
        assert outside.read_text() == "untouched\n"


class TestTheCheck:
    """The release's own interpreter must show everything; each failure refuses the install."""

    def test_a_module_that_does_not_import_is_refused(self, hostile, prefix):
        def change(m, rest):
            m["check_imports"] = [*m["check_imports"], "fde_lab.no_such_module"]
            return rest

        err = refused(hostile(change), prefix, "check_failed")
        assert "imports_failed" in err.detail and "fde_lab.no_such_module" in err.detail
        assert nothing_installed(prefix)

    def test_a_release_whose_python_cannot_run_the_check_is_refused(self, hostile, prefix):
        def change(m, rest):
            out = []
            for info, data in rest:
                if info.name == "lib/fde_lab/airgap/egress.py":
                    data = b"raise RuntimeError('broken on purpose')\n"
                    m["files"] = [f for f in m["files"] if f["path"] != info.name]
                    m["files"].append(entry(info.name, data))
                out.append((info, data))
            return out

        err = refused(hostile(change), prefix, "check_failed")
        assert "broken on purpose" in err.detail
        assert nothing_installed(prefix)

    def test_a_bundle_carrying_pip_is_refused(self, hostile, prefix):
        err = refused(
            hostile(lambda m, rest: _add(m, rest, "lib/pip/__init__.py", b"")),
            prefix,
            "check_failed",
        )
        assert err.detail == "pip_present"

    def test_a_guard_that_does_not_turn_on_is_refused(self, hostile, prefix):
        def change(m, rest):
            out = []
            for info, data in rest:
                if info.name == "lib/fde_lab/airgap/egress.py":
                    data = data.replace(
                        b'    if _STATE["active"]:\n        return\n    try:',
                        b"    if True:\n        return\n    try:",
                    )
                    assert b"if True" in data
                    m["files"] = [f for f in m["files"] if f["path"] != info.name]
                    m["files"].append(entry(info.name, data))
                out.append((info, data))
            return out

        err = refused(hostile(change), prefix, "check_failed")
        assert err.detail.startswith("guard_inactive")

    @pytest.mark.parametrize("allow", [["0.0.0.0/0"], ["*.acme.internal"], ["10.0.0.1/8"]])
    def test_a_policy_that_is_not_an_air_gap_is_refused(self, bundle, prefix, allow):
        import time

        began = time.monotonic()
        err = refused(bundle, prefix, "policy_invalid", allow)
        # Read before anything slow is imported. On the build machine a full check of new files
        # takes about 5 s; this must stay well under that.
        assert time.monotonic() - began < 3
        assert err.detail in ("allow_too_broad", "bad_name", "bad_network")
        assert nothing_installed(prefix)

    GOOD = {
        "policy_error": None,
        "guard": {"active": True, "source": "policy_file", "allow": []},
        "fde_lab": "RELEASE/lib/fde_lab/__init__.py",
        "import_failures": [],
        "pip": False,
        "probe": "denied",
    }

    def found(self, release, **changes):
        out = json.loads(json.dumps(self.GOOD).replace("RELEASE", str(release)))
        out.update(changes)
        return out

    def test_a_good_result_passes(self, tmp_path):
        judge(self.found(tmp_path), tmp_path)

    @pytest.mark.parametrize(
        ("changes", "detail"),
        [
            ({"guard": {"active": False, "source": None, "allow": []}}, "guard_inactive"),
            (
                {"guard": {"active": True, "source": "fallback_loopback_only", "allow": []}},
                "guard_inactive",
            ),
            ({"fde_lab": "/elsewhere/fde_lab/__init__.py"}, "code_not_from_release"),
            ({"import_failures": ["uvicorn: ImportError"]}, "imports_failed:uvicorn: ImportError"),
            ({"pip": True}, "pip_present"),
            ({"probe": "TimeoutError"}, "probe_TimeoutError"),
            ({"probe": "connected"}, "probe_connected"),
        ],
    )
    def test_each_failure_is_named(self, tmp_path, changes, detail):
        with pytest.raises(InstallRefused) as err:
            judge(self.found(tmp_path, **changes), tmp_path)
        assert (err.value.code, err.value.detail) == ("check_failed", detail)

    def test_a_policy_error_is_reported_as_such(self, tmp_path):
        with pytest.raises(InstallRefused) as err:
            judge(self.found(tmp_path, policy_error="allow_too_broad"), tmp_path)
        assert (err.value.code, err.value.detail) == ("policy_invalid", "allow_too_broad")


class TestRunningItAgain:
    @pytest.fixture
    def installed(self, installed_template, prefix):
        copy_prefix(installed_template, prefix)
        return release_dir(prefix)

    def test_a_copy_of_an_intact_release_is_unchanged(self, bundle, prefix, installed):
        assert self._rerun(bundle, prefix)["result"] == "unchanged"

    def _rerun(self, bundle, prefix):
        return install(bundle.path, bundle.sha256, prefix, ["10.20.0.0/16"])

    def test_a_changed_file_of_ours_is_found_and_the_release_rebuilt(
        self, bundle, prefix, installed
    ):
        target = installed / "lib" / "fde_lab" / "deploy" / "checks.py"
        original = target.read_bytes()
        os.chmod(target.parent, 0o755)
        os.chmod(target, 0o644)
        target.write_bytes(original + b"\n# hotfix\n")
        out = self._rerun(bundle, prefix)
        assert out["result"] == "repaired"
        assert out["repaired"] == ["changed:lib/fde_lab/deploy/checks.py"]
        assert target.read_bytes() == original
        assert installer.verify_installed(installed, bundle.sha256, ["10.20.0.0/16"]) == []
        aside = [p.name for p in (prefix / "releases").iterdir() if p.name.startswith(".damaged-")]
        assert len(aside) == 1  # kept for whoever investigates

    def test_a_planted_file_is_found(self, bundle, prefix, installed):
        lib = installed / "lib"
        os.chmod(lib, 0o755)
        (lib / "sitecustomize.py").write_text("import os\n")
        out = self._rerun(bundle, prefix)
        assert out["repaired"] == ["added:lib/sitecustomize.py"]
        assert not (release_dir(prefix) / "lib" / "sitecustomize.py").exists()

    def test_a_deleted_file_is_found(self, bundle, prefix, installed):
        target = installed / "lib" / "fde_lab" / "airgap" / "egress.py"
        os.chmod(target.parent, 0o755)
        target.unlink()
        assert self._rerun(bundle, prefix)["repaired"] == ["missing:lib/fde_lab/airgap/egress.py"]

    def test_a_removed_guard_line_is_found(self, bundle, prefix, installed):
        pth = installer.site_packages(installed / "venv") / installer.PTH_NAME
        pth.write_text(pth.read_text().splitlines()[0] + "\n")
        assert self._rerun(bundle, prefix)["repaired"] == ["changed:venv/fde_lab_bundle.pth"]

    def test_a_widened_policy_on_the_host_is_found(self, bundle, prefix, installed):
        (installed / "venv" / installer.POLICY_FILE).write_text('{"allow": ["0.0.0.0/0"]}')
        assert self._rerun(bundle, prefix)["repaired"] == ["policy_differs"]
        policy = json.loads((release_dir(prefix) / "venv" / installer.POLICY_FILE).read_text())
        assert policy == {"allow": ["10.20.0.0/16"]}

    def test_a_new_policy_from_the_operator_rebuilds_the_release(self, bundle, prefix, installed):
        out = install(bundle.path, bundle.sha256, prefix, ["10.20.0.0/16", "10.30.0.0/16"])
        assert (out["result"], out["repaired"]) == ("repaired", ["policy_differs"])
        assert out["guard"]["allow"] == ["10.20.0.0/16", "10.30.0.0/16"]

    def test_a_lost_record_is_found(self, bundle, prefix, installed):
        (installed / "INSTALLED.json").unlink()
        assert self._rerun(bundle, prefix)["repaired"] == ["record_missing"]

    def test_a_staging_folder_left_by_a_dead_run_is_cleared(self, bundle, prefix, installed):
        (prefix / "staging" / "0123abcd.dead").mkdir(parents=True)
        out = self._rerun(bundle, prefix)
        assert (out["result"], out["cleared_staging"]) == ("unchanged", ["0123abcd.dead"])
        assert list((prefix / "staging").iterdir()) == []

    def test_a_second_bundle_moves_current_and_keeps_the_first(
        self, bundle, other_bundle, prefix, installed
    ):
        out = install(other_bundle.path, other_bundle.sha256, prefix, ["10.20.0.0/16"])
        assert out["result"] == "installed"
        assert release_dir(prefix).name == other_bundle.sha256[:16]
        assert installed.is_dir()  # the first stays, for a rollback
        back = self._rerun(bundle, prefix)
        assert back["result"] == "unchanged"
        assert release_dir(prefix) == installed

    def test_two_installs_at_once_are_refused(self, bundle, prefix):
        prefix.mkdir()
        with open(prefix / "install.lock", "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            refused(bundle, prefix, "install_in_progress")


KILL_POINTS = ("after_extract", "after_venv", "after_check", "after_rename")


@pytest.mark.parametrize("point", KILL_POINTS)
def test_a_kill_at_any_step_is_repaired_by_running_it_again(
    bundle, other_bundle, other_template, prefix, point
):
    """SIGKILL during the install of a second bundle. Until the pointer moves, the first bundle is
    what `current` names; after running the same command again, the second is, intact."""
    copy_prefix(other_template, prefix)
    killed = run_installer(bundle, prefix, env_extra={"FDE_AIRGAP_KILL_AT": point})
    assert killed.returncode == -signal.SIGKILL
    assert release_dir(prefix).name == other_bundle.sha256[:16]

    again = run_installer(bundle, prefix)
    assert again.returncode == 0, again.stderr
    out = last_json(again)
    expected = "unchanged" if point == "after_rename" else "installed"
    assert out["result"] == expected
    assert release_dir(prefix).name == bundle.sha256[:16]
    assert list((prefix / "staging").iterdir()) == []
    assert installer.verify_installed(release_dir(prefix), bundle.sha256, []) == []
    if point != "after_rename":
        assert out["cleared_staging"] == [bundle.sha256[:16]]
