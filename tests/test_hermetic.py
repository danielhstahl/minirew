"""Hermeticity: the suite needs no network, and it will not quietly take one (``mini-hv3.6``).

Three groups, all of them deliberate guard tests - each one exists to fail:

* **the guard bites** (``TestTheGuardBites``) - ``tests/conftest.py`` wraps ``socket.connect``,
  ``connect_ex``, ``create_connection`` and ``getaddrinfo`` for the whole session, and these
  prove the wrapper actually raises on a real attempt to leave, names the host and the way out
  in the message, and records the attempt.  Every address used here is documentation space
  (``TEST-NET``, ``.invalid``, ``.example``: RFC 6761 / RFC 5737), so a passing run also proves
  nothing was sent anywhere - a refused connect is the only thing that can happen.
* **loopback is not the internet** (``TestLoopbackIsStillTheNeighbourhood``) - the API tests,
  the ``minirew serve`` + ``minirew --remote`` smokes and the web checks all talk to a server
  the test itself started on ``127.0.0.1``.  The guard has to leave that alone: a guard that
  only passes by breaking the real smokes is not a guard, it is an outage.
* **the escape hatch is written down** (``TestTheEscapeHatchIsDeliberate``,
  ``TestNoCommittedTestFileReachesForTheNetwork``) - ``allow_network`` opens the guard for one
  test, ``MINIREW_TEST_NETWORK`` opens it for one *run*, deny is what an unset or misspelt value
  gives you, ``scripts/ci/test.sh`` sets the strict default so CI is strict by construction,
  and a scanner fails the build if a committed file under ``tests/`` grows a public URL
  without a loopback, a placeholder, or a line saying ``hermetic: documentation-only``.

The clock half of hermeticity - the pinned timezone, the pinned locale and the frozen ``now`` -
is policed next door, in ``tests/test_determinism.py``.
"""

from __future__ import annotations

import importlib
import ipaddress
import re
import socket
import subprocess
import urllib.request
from http.client import HTTPConnection
from pathlib import Path
from typing import Any, NamedTuple

import pytest

import conftest
from conftest import (
    NETWORK_ALLOW,
    NETWORK_DENY,
    NETWORK_ENV,
    NetworkBlocked,
    check_connect,
    is_local_address,
    network_guard_installed,
    network_policy,
)

REPO = Path(__file__).resolve().parents[1]
TESTS = Path(__file__).resolve().parent
ENTRY_POINT = REPO / "scripts/ci/test.sh"
CI_DOC = REPO / "docs/ci.md"

#: A name in the reserved .example TLD: never resolves, never routes (RFC 6761 §2).
PUBLIC_NAME = "instrumentation.example"
#: TEST-NET-2: reserved for documentation, so refusing it costs nothing (RFC 5737).
PUBLIC_IP = "198.51.100.7"
#: A host for the *planted* scanner fixtures, built in pieces on purpose: this file is itself
#: scanned by ``TestNoCommittedTestFileReachesForTheNetwork``, and a literal public URL in it
#: would be exactly the thing that test forbids.
PLANTED_HOST = "metrics" + "." + "example.com"


@pytest.fixture(autouse=True)
def strict_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test here runs under ``deny``, even a run that was launched with ``allow``.

    ``MINIREW_TEST_NETWORK=allow scripts/ci/test.sh`` is a supported way to run the suite, and
    the tests that prove the guard bites cannot depend on how the job was started: they set the
    policy they are about.  Tests that want it open do so themselves, after this.
    """
    monkeypatch.setenv(NETWORK_ENV, NETWORK_DENY)


# =====================================================================================
# the guard bites
# =====================================================================================


class TestTheGuardBites:
    def test_the_wrappers_are_in_place_before_any_test_runs(self) -> None:
        """The guard is installed at import, so there is no window to slip through."""
        assert conftest.install_network_guard() is None  # idempotent, and already done
        assert network_guard_installed()
        originals = conftest._state.originals
        assert socket.socket.connect is not originals["connect"]
        assert socket.create_connection is not originals["create_connection"]
        assert socket.getaddrinfo is not originals["getaddrinfo"]

    def test_connecting_to_a_public_name_is_refused(self) -> None:
        with pytest.raises(NetworkBlocked):
            socket.socket(socket.AF_INET, socket.SOCK_STREAM).connect((PUBLIC_NAME, 443))

    def test_connecting_to_a_public_address_is_refused(self) -> None:
        with pytest.raises(NetworkBlocked, match=PUBLIC_IP):
            socket.create_connection((PUBLIC_IP, 443), timeout=5)

    def test_a_private_address_is_not_loopback(self) -> None:
        """A lab box on a LAN is still *out*; "it is only the intranet" is not hermetic."""
        for host in ("10.0.0.5", "192.168.1.20", "172.16.4.9"):
            assert not is_local_address((host, 53)), host
            with pytest.raises(NetworkBlocked):
                check_connect("test", (host, 53))

    def test_dns_is_refused_before_the_query_leaves(self) -> None:
        """Refusing the lookup too: a resolver query is outbound traffic as much as a socket is."""
        with pytest.raises(NetworkBlocked, match="getaddrinfo"):
            socket.getaddrinfo(PUBLIC_NAME, 443)

    def test_the_high_level_clients_cannot_walk_out(self) -> None:
        """``urllib`` and ``http.client`` go through the same door - no second guard needed."""
        with pytest.raises(NetworkBlocked):
            urllib.request.urlopen(f"http://{PUBLIC_NAME}/", timeout=5)
        with pytest.raises(NetworkBlocked):
            HTTPConnection(PUBLIC_NAME, timeout=5).request("GET", "/")

    def test_the_refusal_names_the_host_the_policy_and_the_way_out(self) -> None:
        """A red test has to be diagnosable from its own message."""
        with pytest.raises(NetworkBlocked) as excinfo:
            socket.create_connection((PUBLIC_NAME, 443), timeout=5)
        text = str(excinfo.value)
        assert PUBLIC_NAME in text, text
        assert NETWORK_ENV in text and NETWORK_ALLOW in text, text
        assert "allow_network" in text, text
        assert "loopback" in text.lower(), text

    def test_a_refused_attempt_is_recorded_for_the_run_summary(self) -> None:
        """``pytest_terminal_summary`` can only say "refused N" if the guard kept score."""
        before = len(conftest.blocked_attempts())
        with pytest.raises(NetworkBlocked):
            socket.create_connection((PUBLIC_IP, 8080), timeout=5)
        after = conftest.blocked_attempts()
        assert len(after) == before + 1
        assert f"{PUBLIC_IP}:8080" in after[-1]

    def test_the_guard_is_not_an_oserror(self) -> None:
        """Code that wraps a connect in ``except OSError`` must not swallow the refusal."""
        assert not issubclass(NetworkBlocked, OSError)

    def test_the_guard_is_one_guard_even_if_the_conftest_is_imported_twice(self) -> None:
        """A second copy of ``tests/conftest.py`` must not mean a second guard.

        Importing the file under a second name (``tests.conftest``, which one module here does
        for a helper) used to wrap the wrappers and split the counters, so a refusal raised a
        class the test's ``pytest.raises`` had never heard of.
        """
        other = importlib.import_module("tests.conftest")
        conftest.install_network_guard()  # what a second copy does at import
        assert conftest._state is other._state, "the guard's state is not a singleton"
        assert socket.socket.connect is not None
        with pytest.raises(NetworkBlocked):
            socket.create_connection((PUBLIC_IP, 443), timeout=5)
        assert network_policy() == NETWORK_DENY

    def test_connect_ex_refuses_as_loudly_as_connect(self) -> None:
        """A ``connect_ex`` that returned -1 would be a silent no; the answer is a raise."""
        with pytest.raises(NetworkBlocked):
            socket.socket(socket.AF_INET, socket.SOCK_STREAM).connect_ex((PUBLIC_IP, 9))


class TestTheSocketLayerIsReached:
    """The wrapper has to *delegate*, not swallow - in both directions.

    ``socket.socket`` is replaced with a recorder that notes the address it was handed and
    refuses, so nothing can leave the process in either half of this pair.  Denied, the
    recorder never sees the address; allowed (``allow_network``), it does.  That is the
    difference between a guard that blocks and a fixture that merely has a name.
    """

    class Recorder:
        """A socket stand-in that records a connect attempt, then refuses it."""

        seen: list[Any] = []

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def settimeout(self, _timeout: float) -> None:
            pass

        def connect(self, address: Any) -> None:
            type(self).seen.append(address)
            raise ConnectionRefusedError("recorded, not sent")

        def close(self) -> None:
            pass

    def _recorder(self, monkeypatch: Any) -> type:
        """Install a fresh recorder over ``socket.socket`` (nothing can leave via it)."""
        recorder = type("Recorder", (self.Recorder,), {"seen": []})
        monkeypatch.setattr(socket, "socket", recorder)
        return recorder

    def test_a_denied_attempt_never_reaches_the_socket_layer(self, monkeypatch: Any) -> None:
        recorder = self._recorder(monkeypatch)
        with pytest.raises(NetworkBlocked):
            socket.create_connection((PUBLIC_IP, 443), timeout=5)
        assert recorder.seen == [], "the guard refuses before the socket layer, not instead of it"

    def test_an_allowed_attempt_reaches_the_socket_layer(
        self, monkeypatch: Any, allow_network: None
    ) -> None:
        recorder = self._recorder(monkeypatch)
        with pytest.raises(ConnectionRefusedError):
            socket.create_connection((PUBLIC_IP, 443), timeout=5)
        assert recorder.seen == [(PUBLIC_IP, 443)], (
            "with the guard open, the connect should have reached the socket layer"
        )


# =====================================================================================
# loopback is the neighbourhood: the smokes and the API tests live here
# =====================================================================================


@pytest.fixture
def loopback_listener() -> Any:
    """A real one-shot TCP listener on ``127.0.0.1`` (what ``minirew serve`` gets to be)."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    try:
        yield server
    finally:
        server.close()


class TestLoopbackIsStillTheNeighbourhood:
    def test_a_local_server_still_accepts(self, loopback_listener: socket.socket) -> None:
        port = loopback_listener.getsockname()[1]
        client = socket.create_connection(("127.0.0.1", port), timeout=5)
        connection, _peer = loopback_listener.accept()
        client.sendall(b"ping")
        assert connection.recv(4) == b"ping"
        connection.close()
        client.close()

    def test_localhost_by_name_is_as_local_as_the_address(
        self, loopback_listener: socket.socket
    ) -> None:
        port = loopback_listener.getsockname()[1]
        with socket.create_connection(("localhost", port), timeout=5) as client:
            assert client.getpeername()[1] == port

    def test_a_refused_loopback_port_is_the_kernel_answering(self) -> None:
        """Loopback passes the guard and fails the way a real refusal fails: ECONNREFUSED."""
        with pytest.raises(ConnectionRefusedError) as excinfo:
            socket.create_connection(("127.0.0.1", 1), timeout=5)
        assert not isinstance(excinfo.value, NetworkBlocked)

    def test_a_unix_socket_is_not_outbound_traffic(self, tmp_path: Path) -> None:
        path = tmp_path / "minirew-test.sock"
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            server.bind(str(path))
            server.listen(1)
            client.connect(str(path))
            assert server.accept()[0] is not None
        finally:
            client.close()
            server.close()

    @pytest.mark.parametrize(
        ("address", "local"),
        (
            (("127.0.0.1", 80), True),
            (("127.0.0.53", 53), True),  # the whole of 127.0.0.0/8
            (("127.255.255.254", 1), True),
            (("0.0.0.0", 8080), True),  # "everywhere", but never off this box
            (("::1", 80), True),
            (("[::1]", 80), True),
            (("localhost", 80), True),
            (("IP6-LOCALHOST", 80), True),
            (("/tmp/minirew.sock",), True),  # AF_UNIX arrives as a bare path
            (("//?/pipe/minirew",), True),
            ((PUBLIC_IP, 443), False),
            ((PUBLIC_NAME, 443), False),
            (("minirew.example", 8000), False),
            (("", 80), True),  # an empty host is a bind, not a journey
        ),
    )
    def test_classification(self, address: Any, local: bool) -> None:
        assert is_local_address(address) is local, address
        if local:
            check_connect("test", address)  # must not raise
        else:
            with pytest.raises(NetworkBlocked):
                check_connect("test", address)


# =====================================================================================
# the way out is a decision with your name on it
# =====================================================================================


class TestTheEscapeHatchIsDeliberate:
    def test_allow_network_lifts_the_guard_for_one_test(self, allow_network: None) -> None:
        assert network_policy() == NETWORK_ALLOW
        check_connect("test", (PUBLIC_NAME, 443))  # must not raise

    def test_the_guard_closes_again_when_the_fixture_ends(self) -> None:
        with pytest.raises(NetworkBlocked):
            check_connect("test", (PUBLIC_NAME, 443))
        with conftest.network_allowed():
            check_connect("test", (PUBLIC_NAME, 443))
        with pytest.raises(NetworkBlocked):
            check_connect("test", (PUBLIC_NAME, 443))

    def test_deny_is_the_default_with_nothing_in_the_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(NETWORK_ENV, raising=False)
        assert network_policy() == NETWORK_DENY

    @pytest.mark.parametrize("value", ("alow", "ALLOWED", "true", "0", "", "  "))
    def test_a_value_that_is_not_allow_is_deny(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        """A typo must not be an outage *or* a hole: anything but ``allow`` keeps the guard on."""
        monkeypatch.setenv(NETWORK_ENV, value)
        assert network_policy() == NETWORK_DENY

    @pytest.mark.parametrize("value", (NETWORK_ALLOW, " ALLOW "))
    def test_the_environment_opens_the_run_for_what_it_says(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        monkeypatch.setenv(NETWORK_ENV, value)
        assert network_policy() == NETWORK_ALLOW

    def test_the_ci_entry_point_is_strict_by_construction(self) -> None:
        """``scripts/ci/test.sh`` sets the policy itself, so no job has to remember to."""
        text = ENTRY_POINT.read_text(encoding="utf-8")
        assert f'{NETWORK_ENV}="${{{NETWORK_ENV}:-{NETWORK_DENY}}}"' in text, (
            "scripts/ci/test.sh no longer defaults the network policy to deny"
        )
        assert f"{NETWORK_ENV}={NETWORK_ALLOW}" in text, (
            "scripts/ci/test.sh no longer says how to loosen the policy for one run"
        )

    def test_the_rule_is_written_down(self) -> None:
        doc = CI_DOC.read_text(encoding="utf-8")
        for phrase in (NETWORK_ENV, "allow_network", "frozen_clock", "TZ=UTC", "C.UTF-8"):
            assert phrase in doc, f"docs/ci.md does not document {phrase!r}"


# =====================================================================================
# the static half: no committed test file reaches for the network either
# =====================================================================================

#: An ``http(s)://`` URL, read as far as the host (and its port): that is all a
#: "reaches for the network" claim needs.  Deliberately does not swallow ``/`` or ``:`` so
#: ``http://127.0.0.1:8033/api`` reports the host ``127.0.0.1`` and not the whole path.
URL = re.compile(r"https?://(?P<host>[A-Za-z0-9._%\-\[\]]*)(?P<port>:\d+)?")
#: The written exception, for a URL that is prose about a place rather than a trip there.
DOCUMENTATION_MARKER = "hermetic: documentation-only"
#: Names that can never resolve to anything real (RFC 6761), so they cannot be egress.
PLACEHOLDER_SUFFIXES = (".invalid", ".example", ".test", ".localhost", ".local")
#: Vendored upstream data and recorded output: their URLs are provenance, and
#: ``scripts/dev/fixtures.py --check`` is what guards the bytes.
VENDORED_PREFIXES = ("tests/fixtures/", "tests/golden/")
#: What counts as a test file: code and docs, not the fixtures' opaque payload.
SCANNED_SUFFIXES = frozenset(
    {".py", ".sh", ".bash", ".js", ".md", ".json", ".toml", ".yaml", ".yml", ".cfg", ".txt"}
)


class Finding(NamedTuple):
    """One URL in one committed file that has to be justified."""

    path: str
    line: int
    url: str
    why: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.url} - {self.why}"


#: Reserved for documentation and examples, so a URL that points here cannot be egress:
#: RFC 5737 for v4, RFC 3849 for v6.  Written out as networks because `ipaddress` has no
#: "is this documentation space" flag - `is_private` would also let 10.0.0.0/8 through, and a
#: box on the lab LAN is very much *out there* as far as a hermetic suite is concerned.
DOCUMENTATION_NETS = tuple(
    ipaddress.ip_network(network)
    for network in (
        "192.0.2.0/24",
        "198.51.100.0/24",
        "203.0.113.0/24",
        "2001:db8::/32",
    )
)


def _host_is_innocuous(host: str) -> str | None:
    """Why ``host`` cannot be egress, or ``None`` when it might be."""
    name = host.strip().strip("[]").rstrip(".").lower()
    if not name or name in conftest._LOCAL_NAMES:
        return "loopback"
    if name.endswith(PLACEHOLDER_SUFFIXES):
        return "a reserved name that can never resolve"
    if "." not in name:
        return "a single-label placeholder, not a public host"
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        return None
    if address.is_loopback or address.is_unspecified:
        return "loopback"
    if any(address in network for network in DOCUMENTATION_NETS):
        return "documentation address space (RFC 5737)"
    return None


def scan_text(path: str, text: str) -> list[Finding]:
    """Every ``http(s)://`` URL in ``text`` that this file has not justified."""
    vendored = path.startswith(VENDORED_PREFIXES)
    findings: list[Finding] = []
    for number, line in enumerate(text.splitlines(), start=1):
        for match in URL.finditer(line):
            host = match["host"] or ""
            reason = _host_is_innocuous(host)
            if reason:
                continue
            if DOCUMENTATION_MARKER in line:
                continue
            if vendored:
                continue
            findings.append(
                Finding(path, number, match.group(0), "reaches a host outside this machine")
            )
    return findings


def committed_test_files() -> list[Path]:
    """The files ``git`` thinks are under ``tests/`` (so a scratch file cannot hide a URL)."""
    listing = subprocess.run(
        ["git", "ls-files", "-z", "--", "tests"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    if listing.returncode == 0 and listing.stdout:
        names = [name for name in listing.stdout.split("\0") if name]
    else:  # pragma: no cover - a source tree without git
        names = [str(path.relative_to(REPO)) for path in TESTS.rglob("*") if path.is_file()]
    return [
        REPO / name
        for name in names
        if Path(name).suffix in SCANNED_SUFFIXES and (REPO / name).is_file()
    ]


class TestNoCommittedTestFileReachesForTheNetwork:
    def test_no_test_file_names_a_url_outside_this_machine(self) -> None:
        """The greppable version of the rule: a public URL in ``tests/`` is a failing test.

        Fixture data and recorded goldens are the exception by definition - they are upstream
        bytes, and their provenance links are what ``make fixtures`` checks - and everything
        else has to be loopback, a placeholder, or marked ``hermetic: documentation-only``.
        """
        findings: list[Finding] = []
        files = committed_test_files()
        assert files, "found no committed files under tests/ to scan"
        for path in files:
            findings += scan_text(str(path.relative_to(REPO)), path.read_text(encoding="utf-8"))
        assert not findings, "public URLs in committed test files:\n" + "\n".join(
            str(finding) for finding in findings
        )

    def test_the_scanner_finds_a_planted_public_url(self) -> None:
        """The guard bites: a planted URL is a finding, in a file, with a line number."""
        planted = f'BASE = "https://{PLANTED_HOST}/v1/ingest"\n'
        findings = scan_text("tests/test_planted.py", planted)
        assert len(findings) == 1
        assert findings[0].line == 1
        assert PLANTED_HOST in str(findings[0])

    def test_the_scanner_accepts_everything_that_cannot_leave(self) -> None:
        innocent = "\n".join(
            (
                'A = "http://127.0.0.1:8033/api"',
                'B = "http://localhost:8033/api"',
                'C = "http://box:8080/api"',
                'D = "https://instrumentation.example/beam"',
                'E = "http://198.51.100.7:443/probe"',
                'F = "http://"',
            )
        )
        assert scan_text("tests/test_planted.py", innocent) == []

    def test_the_exception_is_written_on_the_line_it_excuses(self) -> None:
        """The marker has to be on the line, so a public URL is still a grep away from visible."""
        url = f"https://{PLANTED_HOST}/v1/ingest"
        marked = f'UV = "{url}"  # {DOCUMENTATION_MARKER}'
        assert scan_text("tests/test_planted.py", marked) == []
        assert len(scan_text("tests/test_planted.py", f'UV = "{url}"')) == 1

    def test_the_one_prose_url_in_the_suite_uses_the_marker(self) -> None:
        """``test_bootstrap`` quotes an install URL; it is documentation about a pin, not a fetch."""
        text = (TESTS / "test_bootstrap.py").read_text(encoding="utf-8")
        urls = [
            match.group(0)
            for line in text.splitlines()
            for match in URL.finditer(line)
            if not _host_is_innocuous(match["host"])
        ]
        assert urls, "the astral.sh URL this check exists for has gone away"
        assert scan_text("tests/test_bootstrap.py", text) == []


class TestHermeticityIsTheWholeJob:
    def test_the_pytest_header_reports_the_policy(self) -> None:
        """The header line is where a stranger reads, in the first second of a run, what they get."""
        header = conftest.pytest_report_header(config=None)  # type: ignore[arg-type]
        assert NETWORK_ENV in header
        assert f"network={network_policy()}" in header
        assert "tz=" in header and "locale=" in header

    def test_the_guard_reaches_a_subprocess_only_by_the_environment(self) -> None:
        """The in-process wrappers cannot follow a child, so the *rule* travels as an env var.

        That is the one honest limit of an in-process guard: ``minirew serve`` started by a test
        is a different process.  It is why ``scripts/ci/test.sh`` exports the policy and why
        nothing in the suite starts a server that wants the internet.
        """
        probe = subprocess.run
        assert callable(probe)  # the statement is about the design, not about a call
        assert NETWORK_ENV in ENTRY_POINT.read_text(encoding="utf-8")
