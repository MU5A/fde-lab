"""The configuration is checked strictly: a typo, a secret or a bad value stops the deploy."""

from __future__ import annotations

from pathlib import Path

import pytest

from fde_lab.deploy.config import ConfigError, DeployConfig, check_release, load, parse

ROOT = Path(__file__).resolve().parents[2]
BASE = {"state_dir": "/tmp/fde-state", "issuer": "http://127.0.0.1:8180/realms/acme"}
DB = {"host": "localhost", "port": 5432, "dbname": "fdelab", "admin_url_env": "DEPLOY_ADMIN_DSN"}


def refused(raw: dict, release: str = "r1") -> ConfigError:
    with pytest.raises(ConfigError) as caught:
        parse(raw, release, Path("/tmp"))
    return caught.value


def test_the_committed_configs_parse():
    local = load(ROOT / "deploy" / "local.toml", "r1")
    ci = load(ROOT / "deploy" / "ci.toml", "r1")
    assert local.database is None and local.port == 8000
    assert ci.database is not None and ci.database.admin_url_env == "DEPLOY_ADMIN_DSN"
    assert local.state_dir == (ROOT / ".deploy" / "local").resolve()


def test_defaults():
    cfg = parse(BASE, "r1", Path("/tmp"))
    assert (cfg.host, cfg.port, cfg.candidate_port, cfg.audience) == (
        "127.0.0.1",
        8000,
        8001,
        "fde-lab-api",
    )
    assert cfg.keys_url == BASE["issuer"] + "/protocol/openid-connect/certs"
    assert cfg.tokens_url == BASE["issuer"] + "/protocol/openid-connect/token"


@pytest.mark.parametrize("key", ["prot", "Port", "issuer_url", "worker_interval"])
def test_an_unknown_key_is_refused_not_ignored(key):
    error = refused({**BASE, key: 9000})
    assert (error.code, error.key) == ("unknown_key", key)


def test_an_unknown_database_key_is_refused():
    assert refused({**BASE, "database": {**DB, "hostname": "x"}}).key == "database.hostname"


@pytest.mark.parametrize("missing", ["state_dir", "issuer"])
def test_required_keys(missing):
    raw = {k: v for k, v in BASE.items() if k != missing}
    assert refused(raw).code == "missing_key"


@pytest.mark.parametrize("missing", sorted(DB))
def test_required_database_keys(missing):
    db = {k: v for k, v in DB.items() if k != missing}
    assert refused({**BASE, "database": db}).code == "missing_key"


@pytest.mark.parametrize(
    "raw",
    [
        {**BASE, "db_password": "hunter2"},
        {**BASE, "client_secret": "x"},
        {**BASE, "api_token": "x"},
        {**BASE, "admin_dsn": "postgresql://localhost/fdelab"},
        {**BASE, "issuer": "http://admin:hunter2@127.0.0.1:8180/realms/acme"},
        {**BASE, "database": {**DB, "password": "x"}},
        {**BASE, "database": {**DB, "host": "x", "url": "postgresql://u:p@db/fdelab"}},
    ],
)
def test_a_secret_in_the_file_is_refused(raw):
    error = refused(raw)
    assert error.code == "secret_in_config"
    assert "hunter2" not in str(error)


def test_keys_that_only_sound_secret_are_allowed():
    cfg = parse(
        {**BASE, "token_url": "http://127.0.0.1:8180/t", "database": DB}, "r1", Path("/tmp")
    )
    assert cfg.tokens_url == "http://127.0.0.1:8180/t"


@pytest.mark.parametrize(
    "key,value",
    [
        ("port", "8000"),
        ("port", True),
        ("port", 80.0),
        ("approvals", 1),
        ("approvals", "yes"),
        ("seed", "42"),
        ("seed", False),
        ("state_dir", 7),
        ("worker_interval_seconds", "2"),
        ("worker_interval_seconds", True),
    ],
)
def test_wrong_types_are_refused(key, value):
    assert refused({**BASE, key: value}).code == "wrong_type"


@pytest.mark.parametrize("port", [0, 80, 1023, 65536, -1])
def test_ports_out_of_range(port):
    assert refused({**BASE, "port": port}).code == "bad_port"


def test_ports_must_differ():
    assert refused({**BASE, "port": 9000, "candidate_port": 9000}).code == "ports_must_differ"
    assert refused({**BASE, "candidate_port": 8000}).code == "ports_must_differ"


@pytest.mark.parametrize(
    "issuer",
    [
        "http://127.0.0.1:8180/realms/acme/",
        "127.0.0.1:8180/realms/acme",
        "ftp://idp/realms/acme",
        "http://idp /realms/acme",
    ],
)
def test_bad_issuers(issuer):
    assert refused({**BASE, "issuer": issuer}).code == "bad_url"


@pytest.mark.parametrize("value", [0, -1, 601])
def test_intervals_out_of_range(value):
    assert refused({**BASE, "ready_timeout_seconds": value}).code == "out_of_range"


@pytest.mark.parametrize("name", ["deploy_admin", "1ADMIN", "ADMIN-DSN", "A B", ""])
def test_the_admin_env_name_must_be_an_env_name(name):
    error = refused({**BASE, "database": {**DB, "admin_url_env": name}})
    assert error.code == "bad_env_name"


@pytest.mark.parametrize(
    "release",
    ["../evil", "r1/../../x", "", "R1", "-r", ".hidden", "a" * 65, "r 1", "r1\n", None, 7],
)
def test_release_ids_that_could_escape_a_folder_are_refused(release):
    with pytest.raises(ConfigError):
        check_release(release)
    with pytest.raises(ConfigError):
        parse(BASE, release, Path("/tmp"))


@pytest.mark.parametrize("release", ["r1", "2026.12.13", "v1.0-rc_2", "a" * 64])
def test_plain_release_ids_are_accepted(release):
    assert parse(BASE, release, Path("/tmp")).release == release


def test_relative_state_dir_is_taken_from_the_config_file(tmp_path):
    path = tmp_path / "conf" / "d.toml"
    path.parent.mkdir()
    path.write_text('state_dir = "../st"\nissuer = "http://127.0.0.1:1/realms/acme"\n')
    assert load(path, "r1").state_dir == (tmp_path / "st").resolve()


def test_missing_and_malformed_files(tmp_path):
    with pytest.raises(ConfigError) as missing:
        load(tmp_path / "nope.toml", "r1")
    assert missing.value.code == "config_not_found"
    bad = tmp_path / "bad.toml"
    bad.write_text("port = = 1")
    with pytest.raises(ConfigError) as malformed:
        load(bad, "r1")
    assert malformed.value.code == "config_not_toml"


def test_spec_round_trips_and_the_digest_follows_every_field():
    cfg = parse({**BASE, "database": DB}, "r1", Path("/tmp"))
    assert DeployConfig.from_spec(cfg.spec()) == cfg
    assert DeployConfig.from_spec(cfg.spec()).digest() == cfg.digest()
    others = [
        parse({**BASE, "database": DB, "audience": "x"}, "r1", Path("/tmp")),
        parse({**BASE, "database": DB, "port": 9000}, "r1", Path("/tmp")),
        parse({**BASE, "database": {**DB, "dbname": "other"}}, "r1", Path("/tmp")),
        cfg.with_release("r2"),
    ]
    assert len({cfg.digest(), *(o.digest() for o in others)}) == 5


def test_with_release_checks_the_id():
    cfg = parse(BASE, "r1", Path("/tmp"))
    with pytest.raises(ConfigError):
        cfg.with_release("../x")
