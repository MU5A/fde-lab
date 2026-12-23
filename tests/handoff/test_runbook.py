"""The runbook answers every signal and every error code, and every command in it is a real one."""

from __future__ import annotations

import ast
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

import fde_lab
from fde_lab.approval.store import ApprovalStore
from fde_lab.datagen.generate import make_users
from fde_lab.handoff.__main__ import main
from fde_lab.handoff.runbook import PATH, entries, find, parse
from fde_lab.observe.health import health
from fde_lab.observe.telemetry import Telemetry

SRC = Path(fde_lab.__file__).parent
RAISED = {"DeployError", "CheckFailed", "StateError", "DatabaseRefused"}


def raised(path: str, *functions: str) -> set[str]:
    """The fixed codes a file raises, or only the ones raised in the functions named."""
    tree = ast.parse((SRC / path).read_text())
    roots = [
        n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name in functions
    ] or [tree]
    assert not functions or len(roots) == len(functions)
    return {
        node.args[0].value
        for root in roots
        for node in ast.walk(root)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", "") in RAISED
        and node.args
        and isinstance(node.args[0], ast.Constant)
    }


def rollback_codes() -> set[str]:
    tree = ast.parse((SRC / "deploy/deploy.py").read_text())
    [function] = [
        n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_bring_back"
    ]
    returns = [n.value for n in ast.walk(function) if isinstance(n, ast.Return)]
    return {r.elts[1].value for r in returns}


def deploy_codes() -> set[str]:
    idp = raised("deploy/checks.py", "identity_provider") | {
        f"{what}_{how}"
        for what in ("issuer", "keys")
        for how in ("unreachable", "blocked_by_egress_policy")
    }
    candidate = raised("deploy/checks.py", "wait_ready", "token_for", "smoke")
    schema = set(re.findall(r'"(schema_\w+)"', (SRC / "deploy/pg.py").read_text()))
    return (
        raised("deploy/deploy.py")
        | raised("deploy/state.py")
        | raised("deploy/pg.py")
        | rollback_codes()
        | schema
        | {f"preflight_{c}" for c in idp}
        | {f"candidate_{c}" for c in candidate}
        | {"config_refused"}
    )


@pytest.fixture(scope="module")
def signals(tmp_path_factory) -> set[str]:
    root = tmp_path_factory.mktemp("health")
    report = health(
        ApprovalStore(root / "a.db"),
        Telemetry(root / "t.db"),
        datetime.now(UTC),
        worker_interval=1.0,
        api_answers=True,
    )
    blocks = [report["platform"], *report["tenants"]]
    return {s["name"] for b in blocks for s in b["signals"]}


OTHER = {
    "api_null",
    "worker_null",
    "records_unreadable",
    "health_unavailable",
    "identity_provider_unavailable",
}


class TestCoverage:
    def test_the_collector_finds_the_codes_it_should(self):
        """A collector that finds nothing would make the next test pass for any runbook."""
        assert {
            "rolled_back",
            "rollback_failed",
            "worker_failed",
            "release_changed",
            "deploy_in_progress",
            "preflight_port_in_use",
            "preflight_issuer_mismatch",
            "candidate_process_exited",
            "database_unreachable",
            "schema_unrecognised",
        } <= deploy_codes()

    def test_every_code_the_deploy_can_print_has_an_entry(self):
        assert sorted(c for c in deploy_codes() if find(c) is None) == []

    def test_every_health_signal_has_an_entry(self, signals):
        assert len(signals) == 15
        assert sorted(s for s in signals if find(s) is None) == []

    def test_no_entry_answers_a_code_that_does_not_exist(self, signals):
        known = deploy_codes() | signals | OTHER
        assert sorted(c for e in entries() for c in e.codes if c not in known) == []

    def test_the_other_codes_are_in_the_source(self):
        app = (SRC / "auth/app.py").read_text()
        assert '"health_unavailable"' in app and '"identity_provider_unavailable"' in app
        assert '"records_unreadable"' in (SRC / "observe/__main__.py").read_text()


class TestText:
    def test_every_command_is_one_of_ours_or_a_plain_file_command(self):
        lines = [ln for e in entries() for ln in e.commands.splitlines()]
        allowed = re.compile(
            r"python -m fde_lab\.(deploy (up|status|down)|observe health|handoff runbook)\b"
            r"|(tail|mkdir -p|mv|cp -p) "
        )
        assert len(lines) > 15
        assert [ln for ln in lines if not allowed.match(ln)] == []

    def test_nothing_deletes(self):
        assert not re.search(r"(?m)^\s*(rm|truncate|sqlite3)\b", PATH.read_text())

    def test_every_bash_block_belongs_to_an_entry_or_the_first_section(self):
        text = PATH.read_text()
        first = text.split("## Incidents")[0]
        blocks = re.findall(r"(?ms)^```bash\n(.*?)\n```$", text)
        assert sum(len(b.splitlines()) for b in blocks) == sum(
            len(e.commands.splitlines()) for e in entries()
        ) + len(re.findall(r"(?ms)^```bash\n(.*?)\n```$", first)[0].splitlines())

    def test_entries_name_only_entries_that_exist(self):
        rows = re.findall(r"(?m)^\| (?:telemetry|claims-ledger|approvals) \| (\S+) \|$", _t())
        assert rows == ["telemetry-damaged", "claims-unreachable", "approvals-damaged"]
        named = re.findall(r"(?:see|use) `([a-z-]+)`", _t())
        assert named and all(find(n) is not None for n in [*rows, *named])

    def test_the_groups_are_the_ones_the_bridge_maps(self):
        section = find("user-access").text
        named = set()
        for cell in re.findall(r"(?m)^\| (`acme[^|]+) \|", section):
            first, *more = re.findall(r"`([^`]+)`", cell)
            named |= {first} | {first.rsplit("-", 1)[0] + m for m in more}
        assert named == {g for u in make_users(42) for g in u["groups"]}


def _t() -> str:
    return PATH.read_text()


class TestParsing:
    def test_a_code_with_two_entries_is_refused(self):
        text = "### a-b: A\n\nShows as: `x`\n\n### c-d: C\n\nShows as: `x`\n"
        with pytest.raises(ValueError, match="x"):
            parse(text)

    def test_all_commands_of_an_entry_are_kept_in_order(self):
        text = "### a: A\n\n```bash\none\ntwo\n```\n\nmore\n\n```bash\nthree\n```\n\n## End\n"
        [entry] = parse(text + "\n```bash\nnot mine\n```\n")
        assert entry.commands == "one\ntwo\nthree"
        assert "not mine" not in entry.text


class TestCommandLine:
    def test_a_code_prints_its_entry(self, capsys):
        assert main(["runbook", "worker_failed"]) == 0
        assert capsys.readouterr().out.startswith("### claims-unreachable:")

    def test_without_a_code_every_entry_is_listed(self, capsys):
        assert main(["runbook"]) == 0
        assert len(capsys.readouterr().out.splitlines()) == len(entries())

    def test_an_unknown_code_is_not_a_success(self, capsys):
        assert main(["runbook", "nope"]) == 1
        assert "no entry" in capsys.readouterr().err
