"""An in-process egress guard: every Python process of an installed bundle refuses to reach any
address outside the customer's allow-list.

Standard library only. The installer puts one `.pth` file into the bundle's virtual environment,
and Python runs it at start-up, before any of our code or any library, so the guard is on in the
deploy, the API, the worker and anything else started with that interpreter.

It works with `sys.addaudithook`, which CPython calls before a socket connects, sends a datagram,
or resolves a name. A refusal raises `EgressDenied` before anything leaves the process, including
the DNS query: a lookup of an unlisted name is refused, because a lookup that the customer's
resolver forwards is itself a way out.

What it is and is not. This is a seatbelt against our own code and our libraries reaching out by
accident (an update check, telemetry, a keys URL typed with a public host). It is not a sandbox.
Code that does not go through Python's socket module is not seen: a C library that opens its own
sockets (libpq, measured in docs/airgap.md), `ctypes`, a subprocess such as `curl`, and
`python -S`. The control that holds against those is the network itself, which CI proves by
running the install with no network at all.
"""

from __future__ import annotations

import errno
import ipaddress
import json
import re
import socket
import sys
from dataclasses import dataclass
from pathlib import Path

POLICY_FILE = "egress.json"
# Loopback is always allowed: the deploy, the API and the worker talk to each other there.
LOOPBACK = (ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128"))
# Anything broader than this is not an air gap. A typo of /0 would allow the whole internet.
MIN_PREFIX = {4: 8, 6: 32}
LABEL = r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
HOSTNAME = re.compile(rf"^(?=.{{1,253}}$){LABEL}(\.{LABEL})*$")
# Names that resolve to loopback from the hosts file, never through a resolver.
LOOPBACK_NAMES = frozenset({"localhost"})
EVENTS = frozenset(
    {
        "socket.connect",
        "socket.sendto",
        "socket.sendmsg",
        "socket.getaddrinfo",
        "socket.gethostbyname",
        "socket.gethostbyaddr",
        "socket.getnameinfo",
    }
)


class EgressDenied(PermissionError):
    """A connection, datagram or lookup the policy does not allow. Nothing was sent.

    It carries EACCES, as the kernel's own refusal would, so code that looks at `errno` sees a
    permission problem and does not retry as it would for a timeout.
    """

    def __init__(self, message: str):
        super().__init__(errno.EACCES, message)


class PolicyError(ValueError):
    def __init__(self, code: str, entry: str = ""):
        super().__init__(f"{code}: {entry}" if entry else code)
        self.code = code
        self.entry = entry


Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def _address(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """An IP literal as an address, with IPv4-mapped IPv6 turned back into IPv4. None if a name."""
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return addr.ipv4_mapped
    # A zone id (fe80::1%en0) names an interface; `in` a network already ignores it.
    return addr


def _name(host: object) -> str | None:
    if isinstance(host, bytes | bytearray):
        try:
            host = bytes(host).decode("ascii")
        except UnicodeDecodeError:
            return None
    if not isinstance(host, str):
        return None
    return host.strip().rstrip(".").lower()


@dataclass(frozen=True)
class Policy:
    networks: tuple[Network, ...]
    names: frozenset[str]

    @classmethod
    def loopback_only(cls) -> Policy:
        return cls(networks=(), names=frozenset())

    @classmethod
    def parse(cls, raw: object) -> Policy:
        """`{"allow": ["10.20.0.0/16", "keycloak.acme.internal"]}`, checked strictly.

        A network lets connections reach its addresses. A name lets it be looked up, and the
        addresses it resolves to must still be in an allowed network: a name alone never opens a
        way out, so an internal name that someone points at a public address stays closed.
        """
        if not isinstance(raw, dict) or set(raw) != {"allow"} or not isinstance(raw["allow"], list):
            raise PolicyError("bad_policy")
        networks: list[Network] = []
        names: set[str] = set()
        for entry in raw["allow"]:
            if not isinstance(entry, str) or not entry or entry != entry.strip():
                raise PolicyError("bad_entry", str(entry))
            if "/" in entry or ":" in entry or re.fullmatch(r"[0-9.]+", entry):
                try:
                    net = ipaddress.ip_network(entry, strict=True)
                except ValueError as exc:
                    raise PolicyError("bad_network", entry) from exc
                if net.prefixlen < MIN_PREFIX[net.version]:
                    raise PolicyError("allow_too_broad", entry)
                networks.append(net)
                continue
            name = entry.lower()
            if entry != name or not HOSTNAME.fullmatch(name):  # no wildcards: one host each
                raise PolicyError("bad_name", entry)
            names.add(name)
        return cls(networks=tuple(networks), names=frozenset(names))

    def entries(self) -> list[str]:
        return sorted(str(n) for n in self.networks) + sorted(self.names)

    def address_allowed(self, text: object) -> bool:
        name = _name(text)
        addr = _address(name) if name is not None else None
        if addr is None:
            return False
        return any(addr in net for net in LOOPBACK + self.networks)

    def lookup_allowed(self, host: object) -> bool:
        if host is None:  # a passive lookup, for bind
            return True
        name = _name(host)
        if name is None:
            return False
        if name == "":  # the wildcard address, as None
            return True
        if _address(name) is not None:
            return self.address_allowed(name)
        return name in LOOPBACK_NAMES or name in self.names

    def connect_allowed(self, family: int, address: object) -> bool:
        if family == getattr(socket, "AF_UNIX", object()):
            return True
        if family not in (socket.AF_INET, socket.AF_INET6):
            return False
        if not isinstance(address, tuple) or not address:
            return False
        host = address[0]
        if _address(_name(host) or "") is not None:
            return self.address_allowed(host)
        # A name given straight to connect: Python resolves it without an audit event of its own,
        # so resolve it here (which passes through the lookup check) and require every address.
        if not self.lookup_allowed(host):
            return False
        try:
            infos = socket.getaddrinfo(host, None, family)
        except OSError:
            return False
        return bool(infos) and all(self.address_allowed(info[4][0]) for info in infos)


_STATE: dict = {"active": False, "source": None, "allow": []}


def _hook_for(policy: Policy):
    def hook(event: str, args: tuple) -> None:
        if event not in EVENTS:
            return
        if event in ("socket.connect", "socket.sendto", "socket.sendmsg"):
            sock, address = args[0], args[1]
            if event == "socket.sendmsg" and address is None:
                return  # a connected socket, already checked at connect
            if not policy.connect_allowed(sock.family, address):
                raise EgressDenied(f"egress denied: {event} to {_describe(address)}")
        elif event in ("socket.getaddrinfo", "socket.gethostbyname"):
            if not policy.lookup_allowed(args[0]):
                raise EgressDenied(f"egress denied: lookup of {_describe(args[0])}")
        elif event == "socket.gethostbyaddr":
            if not policy.address_allowed(args[0]):
                raise EgressDenied(f"egress denied: reverse lookup of {_describe(args[0])}")
        elif event == "socket.getnameinfo":
            sockaddr = args[0]
            if not (isinstance(sockaddr, tuple) and policy.address_allowed(sockaddr[0])):
                raise EgressDenied(f"egress denied: reverse lookup of {_describe(sockaddr)}")

    return hook


def _describe(value: object) -> str:
    text = repr(value)
    return text if len(text) <= 80 else text[:77] + "..."


def install(policy: Policy, source: str = "argument") -> None:
    """Turn the guard on in this process. Once on, it cannot be widened or turned off."""
    if _STATE["active"]:
        raise PolicyError("guard_already_installed")
    sys.addaudithook(_hook_for(policy))
    _STATE.update(active=True, source=source, allow=policy.entries())


def enforce_installed(prefix: str) -> None:
    """Called from the bundle's `.pth` at interpreter start. Never raises.

    A missing or damaged policy file must not leave the guard off, and must not stop Python from
    starting with a message nobody reads: it falls back to loopback only, and `status()` says so.
    """
    if _STATE["active"]:
        return
    try:
        raw = json.loads(Path(prefix, POLICY_FILE).read_text())
        policy, source = Policy.parse(raw), "policy_file"
    except (OSError, ValueError):
        policy, source = Policy.loopback_only(), "fallback_loopback_only"
    install(policy, source)


def status() -> dict:
    return {"active": _STATE["active"], "source": _STATE["source"], "allow": list(_STATE["allow"])}


def installed_release() -> Path | None:
    """The release folder our code runs from, if it runs from an installed bundle."""
    import fde_lab

    release = Path(fde_lab.__file__).resolve().parents[2]
    return release if (release / "INSTALLED.json").is_file() else None


def require_guard() -> None:
    """Refuse to run code from an installed bundle with the guard off.

    The `.pth` line that puts the bundle on the path also turns the guard on, so a plain start
    cannot have one without the other. Someone can still put the folder on `PYTHONPATH` and start
    Python with `-S`; then this stops the deploy and the services before they do anything.
    """
    if installed_release() is not None and not _STATE["active"]:
        raise SystemExit("egress_guard_inactive: this release was started without its guard")
