from __future__ import annotations

import ipaddress
import itertools
import socket
import warnings
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, NoReturn

import pytest

_true_socket = socket.socket
_true_connect = socket.socket.connect
_true_connect_ex = socket.socket.connect_ex
_true_sendto = socket.socket.sendto
_true_sendmsg = getattr(socket.socket, "sendmsg", None)
_true_getaddrinfo = socket.getaddrinfo
_true_gethostbyname = socket.gethostbyname

_IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


class SocketBlockedWarning(UserWarning):
    """Emitted when pytest-socket blocks a call, alongside the raised error."""


class SocketBlockedError(RuntimeError):
    def __init__(
        self,
        msg: str = "A test tried to use socket.socket.",
        *_args: Any,
        **_kwargs: Any,
    ) -> None:
        super().__init__(msg)


class SocketConnectBlockedError(RuntimeError):
    def __init__(
        self,
        allowed: list[str],
        host: str | None,
        call: str = "connect",
        *_args: Any,
        **_kwargs: Any,
    ) -> None:
        self._allowed = allowed
        self._host = host
        self._call = call
        allowed_str = ",".join(allowed)
        msg = (
            f"A test tried to use socket.socket.{call}() "
            f'with host "{host}" (allowed: "{allowed_str}").'
        )
        super().__init__(msg)

    def __reduce__(self) -> tuple[Any, tuple[Any, ...]]:
        # Reconstruct from the original constructor args so the exception
        # survives pickling by multiprocessing test runners (e.g. pytest-xdist,
        # Django's `--parallel`). The default `BaseException.__reduce__` would
        # replay `self.args` (the formatted message) and miss `host`.
        return (self.__class__, (self._allowed, self._host, self._call))


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("socket")
    group.addoption(
        "--disable-socket",
        action="store_true",
        help="Disable socket.socket by default to block network calls.",
    )
    group.addoption(
        "--force-enable-socket",
        action="store_true",
        help="Force enable socket.socket network calls (override --disable-socket).",
    )
    group.addoption(
        "--allow-hosts",
        metavar="ALLOWED_HOSTS_CSV",
        help="Only allow specified hosts through socket.socket.connect((host, port)).",
    )
    group.addoption(
        "--allow-unix-socket",
        action="store_true",
        help="Allow calls if they are to Unix domain sockets",
    )


@pytest.fixture
def socket_disabled(pytestconfig: pytest.Config) -> Iterator[None]:
    """disable socket.socket for duration of this test function"""
    socket_config = pytestconfig.stash[_STASH_KEY]
    disable_socket(allow_unix_socket=socket_config.allow_unix_socket)
    yield


@pytest.fixture
def socket_enabled(pytestconfig: pytest.Config) -> Iterator[None]:
    """enable socket.socket for duration of this test function"""
    enable_socket()
    yield


@dataclass
class _PytestSocketConfig:
    socket_disabled: bool
    socket_force_enabled: bool
    allow_unix_socket: bool
    allow_hosts: str | list[str] | None
    resolution_cache: dict[str, set[str]] = field(default_factory=dict)


_STASH_KEY = pytest.StashKey[_PytestSocketConfig]()


def _is_unix_socket(family: int) -> bool:
    return hasattr(socket, "AF_UNIX") and family == socket.AF_UNIX


def _warn_blocked(exc: RuntimeError) -> RuntimeError:
    """Emit the block warning for ``exc`` and return it for the caller to raise,
    so blocked calls stay visible even when the exception is swallowed by a
    bare ``except``."""
    warnings.warn(str(exc), SocketBlockedWarning, stacklevel=2)
    return exc


def _guarded_getaddrinfo(*_args: Any, **_kwargs: Any) -> Any:
    raise _warn_blocked(SocketBlockedError("A test tried to use socket.getaddrinfo."))


def _guarded_gethostbyname(*_args: Any, **_kwargs: Any) -> Any:
    raise _warn_blocked(SocketBlockedError("A test tried to use socket.gethostbyname."))


def disable_socket(allow_unix_socket: bool = False) -> None:
    """disable socket.socket to disable the Internet. useful in testing."""

    class GuardedSocket(socket.socket):
        """socket guard to disable socket creation (from pytest-socket)"""

        _pytest_socket_guard = True

        def __new__(
            cls,
            family: socket.AddressFamily | int = -1,
            type: socket.SocketKind | int = -1,
            proto: int = -1,
            fileno: int | None = None,
        ) -> GuardedSocket:
            if (fileno is not None and not _is_unix_socket(family)) or (
                _is_unix_socket(family) and allow_unix_socket
            ):
                return super().__new__(cls, family, type, proto, fileno)  # type: ignore[call-arg] # noqa E501

            raise _warn_blocked(SocketBlockedError())

    socket.socket = GuardedSocket  # type: ignore[misc]
    socket.getaddrinfo = _guarded_getaddrinfo
    socket.gethostbyname = _guarded_gethostbyname


def enable_socket() -> None:
    """re-enable socket.socket to enable the Internet. useful in testing."""
    _remove_restrictions()


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers", "disable_socket(): Disable socket connections for a specific test"
    )
    config.addinivalue_line(
        "markers", "enable_socket(): Enable socket connections for a specific test"
    )
    config.addinivalue_line(
        "markers",
        "allow_hosts([hosts]): Restrict socket connection to defined list of hosts",
    )

    # Store the global configs in the `pytest.Config` object.
    config.stash[_STASH_KEY] = _PytestSocketConfig(
        socket_force_enabled=config.getoption("--force-enable-socket"),
        socket_disabled=config.getoption("--disable-socket"),
        allow_unix_socket=config.getoption("--allow-unix-socket"),
        allow_hosts=config.getoption("--allow-hosts"),
    )


def pytest_runtest_setup(item: pytest.Item) -> None:
    """During each test item's setup phase,
    choose the behavior based on the configurations supplied.

    This is the bulk of the logic for the plugin.
    As the logic can be extensive, this method is allowed complexity.
    It may be refactored in the future to be more readable.

    If the given item is not a function test (i.e a DoctestItem)
    or otherwise has no support for fixtures, skip it.
    """
    if not hasattr(item, "fixturenames"):
        return

    socket_config = item.config.stash[_STASH_KEY]

    # If test has the `enable_socket` marker, fixture or
    # it's forced from the CLI, we accept this as most explicit.
    if (
        "socket_enabled" in item.fixturenames
        or item.get_closest_marker("enable_socket")
        or socket_config.socket_force_enabled
    ):
        enable_socket()
        return

    # If the test has the `disable_socket` marker, it's explicitly disabled.
    if "socket_disabled" in item.fixturenames or item.get_closest_marker(
        "disable_socket"
    ):
        disable_socket(socket_config.allow_unix_socket)
        return

    # Resolve `allow_hosts` behaviors.
    hosts = _resolve_allow_hosts(item)

    # Finally, check the global config and disable socket if needed.
    if socket_config.socket_disabled and not hosts:
        disable_socket(socket_config.allow_unix_socket)


def _resolve_allow_hosts(item: pytest.Item) -> str | list[str] | None:
    """Resolve `allow_hosts` behaviors."""
    socket_config = item.config.stash[_STASH_KEY]

    mark_restrictions = item.get_closest_marker("allow_hosts")
    cli_restrictions = socket_config.allow_hosts
    hosts = None
    if mark_restrictions:
        hosts = mark_restrictions.args[0]
    elif cli_restrictions:
        hosts = cli_restrictions

    socket_allow_hosts(
        hosts,
        allow_unix_socket=socket_config.allow_unix_socket,
        resolution_cache=socket_config.resolution_cache,
    )
    return hosts


def pytest_runtest_teardown() -> None:
    _remove_restrictions()


# Every attribute pytest-socket patches, as (owner, name).
_SLOTS: tuple[tuple[Any, str], ...] = (
    (socket, "socket"),
    (_true_socket, "connect"),
    (_true_socket, "connect_ex"),
    (_true_socket, "sendto"),
    (socket, "getaddrinfo"),
    (socket, "gethostbyname"),
)
if _true_sendmsg is not None:
    _SLOTS += ((_true_socket, "sendmsg"),)

_OURS = [
    _true_socket,
    _true_connect,
    _true_connect_ex,
    _true_sendto,
    _true_getaddrinfo,
    _true_gethostbyname,
    _guarded_getaddrinfo,
    _guarded_gethostbyname,
]
if _true_sendmsg is not None:
    _OURS.append(_true_sendmsg)


def _is_ours(value: Any) -> bool:
    """Whether ``value`` is a real socket function or one of our guards, as
    opposed to another tool's patch."""
    return (
        any(value is ours for ours in _OURS)
        or getattr(value, "_pytest_socket_guard", False) is True
    )


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_fixture_setup(fixturedef: pytest.FixtureDef[Any]) -> Iterator[None]:
    """Tear each fixture down under the socket state its setup ran under.

    Finalizers run last-in, first-out, so the pair registered around the
    fixture's setup brackets the teardown it and inner wrappers register:
    the setup state is applied before it and the previous state put back
    after. Slots holding another tool's patch, such as monkeypatch's, are
    left for that tool to undo.
    """
    setup_state = [getattr(owner, name) for owner, name in _SLOTS]
    previous: list[Any] = []

    def restore() -> None:
        for (owner, name), saved in zip(_SLOTS, previous):
            if _is_ours(saved) and _is_ours(getattr(owner, name)):
                setattr(owner, name, saved)

    def apply() -> None:
        previous[:] = [getattr(owner, name) for owner, name in _SLOTS]
        for (owner, name), current, wanted in zip(_SLOTS, previous, setup_state):
            if _is_ours(current) and _is_ours(wanted):
                setattr(owner, name, wanted)

    fixturedef.addfinalizer(restore)
    yield
    fixturedef.addfinalizer(apply)


def host_from_address(address: tuple[Any, ...]) -> str | None:
    host = address[0]
    if isinstance(host, str):
        return host
    return None


def host_from_connect_args(args: tuple[Any, ...]) -> str | None:
    address = args[0]

    if isinstance(address, tuple):
        return host_from_address(address)
    return None


def host_from_send_args(args: tuple[Any, ...]) -> str | None:
    """The address of ``sendto()`` is the trailing argument.

    ``sendto(data, address)`` and ``sendto(data, flags, address)`` both end
    with it, so the last tuple or string in the call is the address to check.
    """
    for arg in reversed(args):
        if isinstance(arg, tuple):
            return host_from_address(arg)
        if isinstance(arg, str):
            return arg
    return None


def is_ipaddress(address: str) -> bool:
    """
    Determine if the address is a valid IPv4 or IPv6 address.
    """
    try:
        ipaddress.ip_address(address)
        return True
    except ValueError:
        return False


def resolve_hostnames(hostname: str) -> set[str]:
    try:
        return {
            addr_struct[0]  # type: ignore[misc]
            for *_, addr_struct in _true_getaddrinfo(hostname, None)
        }
    except socket.gaierror:
        return set()


def normalize_allowed_hosts(
    allowed_hosts: list[str],
    resolution_cache: dict[str, set[str]] | None = None,
) -> dict[str, set[str]]:
    """Map all items in `allowed_hosts` to IP addresses."""
    if resolution_cache is None:
        resolution_cache = {}
    ip_hosts = defaultdict(set)
    for host in allowed_hosts:
        host = host.strip()
        if is_ipaddress(host):
            ip_hosts[host].add(host)
            continue
        if host not in resolution_cache:
            resolution_cache[host] = resolve_hostnames(host)
        ip_hosts[host].update(resolution_cache[host])

    return ip_hosts


def _partition_allowed(
    allowed: list[str],
) -> tuple[list[str], list[_IPNetwork]]:
    """Split an allow-list into plain hosts and CIDR networks.

    Entries containing ``/`` are parsed as networks. Invalid CIDR entries
    fall through to the plain-host path so an existing test failure mode
    (block + meaningful error) is preserved.
    """
    plain_hosts: list[str] = []
    networks: list[_IPNetwork] = []
    for entry in allowed:
        candidate = entry.strip()
        if "/" in candidate:
            try:
                networks.append(ipaddress.ip_network(candidate, strict=False))
                continue
            except ValueError:
                pass
        plain_hosts.append(candidate)
    return plain_hosts, networks


def socket_allow_hosts(
    allowed: str | list[str] | None = None,
    allow_unix_socket: bool = False,
    resolution_cache: dict[str, set[str]] | None = None,
) -> None:
    """disable socket.socket.connect() to disable the Internet. useful in testing."""
    if isinstance(allowed, str):
        allowed = allowed.split(",")

    if not isinstance(allowed, list):
        return

    plain_hosts, networks = _partition_allowed(allowed)

    allowed_ip_hosts_by_host = normalize_allowed_hosts(plain_hosts, resolution_cache)
    allowed_ip_hosts_and_hostnames = set(
        itertools.chain(*allowed_ip_hosts_by_host.values())
    ) | set(allowed_ip_hosts_by_host.keys())
    allowed_list = sorted(
        [
            (
                host
                if len(normalized) == 1 and next(iter(normalized)) == host
                else f"{host} ({','.join(sorted(normalized))})"
            )
            for host, normalized in allowed_ip_hosts_by_host.items()
        ]
        + [str(net) for net in networks]
    )

    def is_allowed(inst: socket.socket, host: str | None) -> bool:
        if host in allowed_ip_hosts_and_hostnames:
            return True

        if _is_unix_socket(inst.family) and allow_unix_socket:
            return True

        if host and networks and is_ipaddress(host):
            ip = ipaddress.ip_address(host)
            return any(ip in net for net in networks)

        return False

    def blocked(inst: socket.socket, host: str | None, call: str) -> NoReturn:
        # Close the real socket before raising. The blocking error is a
        # RuntimeError, which bypasses callers' `except OSError` cleanup
        # (e.g. socket.create_connection), so the fd would otherwise leak.
        inst.close()
        raise _warn_blocked(SocketConnectBlockedError(allowed_list, host, call))

    def guarded_connect(inst: socket.socket, *args: Any) -> None:
        host = host_from_connect_args(args)
        if is_allowed(inst, host):
            return _true_connect(inst, *args)

        blocked(inst, host, "connect")

    def guarded_connect_ex(inst: socket.socket, *args: Any) -> int:
        host = host_from_connect_args(args)
        if is_allowed(inst, host):
            return _true_connect_ex(inst, *args)

        blocked(inst, host, "connect_ex")

    def guarded_sendto(inst: socket.socket, *args: Any) -> Any:
        host = host_from_send_args(args)
        if is_allowed(inst, host):
            return _true_sendto(inst, *args)

        blocked(inst, host, "sendto")

    def guarded_sendmsg(inst: socket.socket, *args: Any) -> Any:
        # sendmsg(buffers[, ancdata[, flags[, address]]]). Without an address
        # the socket is already connected, and connect() was checked.
        address = args[3] if len(args) > 3 else None
        if address is None:
            assert _true_sendmsg is not None
            return _true_sendmsg(inst, *args)

        host = host_from_send_args((address,))
        if is_allowed(inst, host):
            assert _true_sendmsg is not None
            return _true_sendmsg(inst, *args)

        blocked(inst, host, "sendmsg")

    guards = (
        ("connect", guarded_connect),
        ("connect_ex", guarded_connect_ex),
        ("sendto", guarded_sendto),
    )
    for name, guard in guards:
        setattr(guard, "_pytest_socket_guard", True)
        setattr(socket.socket, name, guard)

    if _true_sendmsg is not None:
        setattr(guarded_sendmsg, "_pytest_socket_guard", True)
        setattr(socket.socket, "sendmsg", guarded_sendmsg)


def _remove_restrictions() -> None:
    """restore socket.socket.* to allow access to the Internet. useful in testing."""
    socket.socket = _true_socket  # type: ignore[misc]
    socket.socket.connect = _true_connect  # type: ignore[method-assign]
    socket.socket.connect_ex = _true_connect_ex  # type: ignore[method-assign]
    socket.socket.sendto = _true_sendto  # type: ignore[method-assign]
    if _true_sendmsg is not None:
        setattr(socket.socket, "sendmsg", _true_sendmsg)
    if socket.getaddrinfo is _guarded_getaddrinfo:
        socket.getaddrinfo = _true_getaddrinfo
    if socket.gethostbyname is _guarded_gethostbyname:
        socket.gethostbyname = _true_gethostbyname
