"""The deployment's configuration: one TOML file, checked strictly before anything runs.

A typo is the commonest way a deployment goes wrong without anyone noticing. `prot = 9000` would
otherwise leave the port at its default and the deploy would succeed on the wrong one. So an
unknown key is an error, every value is type-checked, and a secret in the file is refused: the
file is meant to be committed, and secrets live in the state directory with owner-only access.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
import tomllib
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

RELEASE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
SECRET_WORDS = ("password", "secret", "token", "credential", "dsn")
# Keys whose names contain one of those words but which hold no secret.
NOT_SECRET_KEYS = {"token_url", "admin_url_env"}
# A URL carrying `user:password@` is a secret wherever it appears.
USERINFO = re.compile(r"://[^/@\s]*:[^/@\s]*@")

TOP_KEYS = {
    "state_dir",
    "host",
    "port",
    "candidate_port",
    "issuer",
    "audience",
    "jwks_url",
    "token_url",
    "seed",
    "approvals",
    "worker_interval_seconds",
    "ready_timeout_seconds",
    "database",
}
DATABASE_KEYS = {"host", "port", "dbname", "admin_url_env"}


class ConfigError(ValueError):
    """The configuration is unusable. `code` names what is wrong and never carries a value."""

    def __init__(self, code: str, key: str = ""):
        super().__init__(f"{code}: {key}" if key else code)
        self.code = code
        self.key = key


@dataclass(frozen=True)
class DatabaseConfig:
    host: str
    port: int
    dbname: str
    admin_url_env: str


@dataclass(frozen=True)
class DeployConfig:
    release: str
    state_dir: Path
    issuer: str
    host: str = "127.0.0.1"
    port: int = 8000
    candidate_port: int = 8001
    audience: str = "fde-lab-api"
    jwks_url: str = ""
    token_url: str = ""
    seed: int = 42
    approvals: bool = True
    worker_interval_seconds: float = 2.0
    ready_timeout_seconds: float = 30.0
    database: DatabaseConfig | None = field(default=None)
    # The interpreter the release runs on, with the folder resolved: under an installed bundle,
    # `current/venv/bin/python` becomes `releases/<id>/venv/bin/python`. Taken from the process
    # that reads the file, never from the file. So a new bundle is a new release, and a rollback
    # runs the old bundle's code.
    python: str = ""

    @property
    def keys_url(self) -> str:
        return self.jwks_url or f"{self.issuer}/protocol/openid-connect/certs"

    @property
    def tokens_url(self) -> str:
        return self.token_url or f"{self.issuer}/protocol/openid-connect/token"

    def spec(self) -> dict:
        """What a release runs with, apart from secrets. Stored, compared and restarted from."""
        out = asdict(self)
        out["state_dir"] = str(self.state_dir)
        return out

    def digest(self) -> str:
        return hashlib.sha256(json.dumps(self.spec(), sort_keys=True).encode()).hexdigest()

    @classmethod
    def from_spec(cls, spec: dict) -> DeployConfig:
        db = spec.get("database")
        return cls(
            **{
                **spec,
                "state_dir": Path(spec["state_dir"]),
                "database": DatabaseConfig(**db) if db else None,
            }
        )

    def with_release(self, release: str) -> DeployConfig:
        check_release(release)
        return replace(self, release=release)


def _interpreter(executable: str) -> str:
    """The folder resolved, the file not: a venv's `python` is a link to the base interpreter,
    and resolving it would leave the venv and lose the bundle's code."""
    path = Path(executable)
    return str(path.parent.resolve() / path.name)


def check_release(release: object) -> str:
    """A release id becomes part of file names, so only a short, plain id is accepted."""
    if not isinstance(release, str) or not RELEASE_PATTERN.fullmatch(release):
        raise ConfigError("bad_release_id")
    return release


def _secret_like(key: str, value: object) -> bool:
    if key not in NOT_SECRET_KEYS and any(word in key.lower() for word in SECRET_WORDS):
        return True
    return isinstance(value, str) and bool(USERINFO.search(value))


def _typed(raw: dict, key: str, kind: type | tuple[type, ...]):
    value = raw[key]
    # bool is an int in Python; a port of `true` must not become 1.
    if isinstance(value, bool) and kind is not bool:
        raise ConfigError("wrong_type", key)
    if not isinstance(value, kind):
        raise ConfigError("wrong_type", key)
    return value


def _port(raw: dict, key: str) -> int:
    value = _typed(raw, key, int)
    if not 1024 <= value <= 65535:
        raise ConfigError("bad_port", key)
    return value


def _url(raw: dict, key: str) -> str:
    value = _typed(raw, key, str)
    if not re.fullmatch(r"https?://[^\s]+", value) or value.endswith("/"):
        raise ConfigError("bad_url", key)
    return value


def parse(raw: dict, release: str, base: Path) -> DeployConfig:
    """Check a parsed TOML document. Relative paths are taken from the config file's folder."""
    for key, value in raw.items():
        if _secret_like(key, value):
            raise ConfigError("secret_in_config", key)
        if key not in TOP_KEYS:
            raise ConfigError("unknown_key", key)
    for key in ("state_dir", "issuer"):
        if key not in raw:
            raise ConfigError("missing_key", key)
    values: dict = {"release": check_release(release), "python": _interpreter(sys.executable)}
    state_dir = Path(_typed(raw, "state_dir", str))
    values["state_dir"] = (state_dir if state_dir.is_absolute() else base / state_dir).resolve()
    values["issuer"] = _url(raw, "issuer")
    for key in ("jwks_url", "token_url"):
        if key in raw:
            values[key] = _url(raw, key)
    if "host" in raw:
        values["host"] = _typed(raw, "host", str)
    if "audience" in raw:
        values["audience"] = _typed(raw, "audience", str)
    for key in ("port", "candidate_port"):
        if key in raw:
            values[key] = _port(raw, key)
    if values.get("port", 8000) == values.get("candidate_port", 8001):
        raise ConfigError("ports_must_differ", "candidate_port")
    if "seed" in raw:
        values["seed"] = _typed(raw, "seed", int)
    if "approvals" in raw:
        values["approvals"] = _typed(raw, "approvals", bool)
    for key in ("worker_interval_seconds", "ready_timeout_seconds"):
        if key in raw:
            number = _typed(raw, key, (int, float))
            if not 0 < number <= 600:
                raise ConfigError("out_of_range", key)
            values[key] = float(number)
    if "database" in raw:
        db = _typed(raw, "database", dict)
        for key, value in db.items():
            if _secret_like(key, value):
                raise ConfigError("secret_in_config", f"database.{key}")
            if key not in DATABASE_KEYS:
                raise ConfigError("unknown_key", f"database.{key}")
        for key in DATABASE_KEYS:
            if key not in db:
                raise ConfigError("missing_key", f"database.{key}")
        env_name = _typed(db, "admin_url_env", str)
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", env_name):
            raise ConfigError("bad_env_name", "database.admin_url_env")
        values["database"] = DatabaseConfig(
            host=_typed(db, "host", str),
            port=_port(db, "port"),
            dbname=_typed(db, "dbname", str),
            admin_url_env=env_name,
        )
    return DeployConfig(**values)


def load(path: str | Path, release: str) -> DeployConfig:
    path = Path(path)
    try:
        raw = tomllib.loads(path.read_text())
    except FileNotFoundError as exc:
        raise ConfigError("config_not_found") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError("config_not_toml") from exc
    return parse(raw, release, path.parent)
