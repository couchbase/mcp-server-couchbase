"""Unit tests for utils/operational/connection_string.py."""

from __future__ import annotations

import datetime
import http.server
import ipaddress
import os
import pathlib
import ssl
import threading
from typing import ClassVar
from unittest.mock import MagicMock, patch

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from cb_mcp.core.spec import Deployment
from cb_mcp.utils.operational.connection_string import (
    _get_capella_root_ca_path,
    _reject_key_passphrase,
    client_key_is_encrypted,
    determine_ssl_verification,
    extract_hosts_from_connection_string,
    is_capella_connection,
    resolve_deployment,
    rest_client_auth,
)


class TestResolveDeployment:
    """What the connection string alone can say about where the cluster runs."""

    def test_capella_host(self) -> None:
        assert (
            resolve_deployment("couchbases://cb.abc123.cloud.couchbase.com")
            is Deployment.CAPELLA
        )

    def test_private_endpoint_is_still_capella(self) -> None:
        """A Capella private endpoint keeps the cloud.couchbase.com domain.

        Confirmed with the Capella team: every private endpoint carries it, so
        a private-link cluster must be recognised exactly like a public one —
        otherwise it would be offered the Management REST tools it cannot run.
        """
        for connection_string in (
            "couchbases://private-endpoint.abc123.cloud.couchbase.com",
            "couchbases://cb.abc123.private.cloud.couchbase.com",
        ):
            assert resolve_deployment(connection_string) is Deployment.CAPELLA

    def test_self_managed_host(self) -> None:
        assert resolve_deployment("couchbase://localhost") is Deployment.ON_PREM

    def test_lookalike_domain_is_not_capella(self) -> None:
        """The suffix must be a whole label, not a substring of the host."""
        assert (
            resolve_deployment("couchbases://notcloud.couchbase.com.evil.test")
            is Deployment.ON_PREM
        )

    def test_ipv6_host_is_self_managed(self) -> None:
        assert resolve_deployment("couchbases://[::1]:11207") is Deployment.ON_PREM

    def test_mixed_hosts_are_not_capella(self) -> None:
        """``is_capella_connection`` requires *every* host; so does this.

        A list with one non-Capella host cannot be served by Capella's control
        plane, so the Capella-only answer would be wrong.
        """
        assert (
            resolve_deployment("couchbases://a.cloud.couchbase.com,b.corp.local")
            is Deployment.ON_PREM
        )

    def test_none_when_no_hosts(self) -> None:
        """Nothing parseable means "cannot tell", never a default.

        Returning ON_PREM here would withhold any Capella-only tool on the
        strength of a malformed string.
        """
        assert resolve_deployment("") is None
        assert resolve_deployment(None) is None
        assert resolve_deployment("couchbase://") is None

    @pytest.mark.parametrize(
        "connection_string",
        ["couchbase://[bad", "couchbases://]x[", "couchbase://[::1", "[["],
    )
    def test_unparseable_string_does_not_raise(self, connection_string: str) -> None:
        """``urlparse`` raises on an unmatched "[" — this must absorb it.

        This resolver runs during startup, so a raise here is the difference
        between a server that boots and one that does not. A typo in a
        connection string has to come back as "cannot tell" and be reported by
        the connection attempt, not as a traceback out of tool gating.
        """
        assert resolve_deployment(connection_string) is None


class TestExtractHostsFromConnectionString:
    def test_single_host(self) -> None:
        assert extract_hosts_from_connection_string("couchbase://host1") == ["host1"]

    def test_multiple_hosts(self) -> None:
        assert extract_hosts_from_connection_string("couchbases://host1,host2") == [
            "host1",
            "host2",
        ]

    def test_strips_port(self) -> None:
        assert extract_hosts_from_connection_string("couchbase://host1:8091") == [
            "host1"
        ]

    def test_ipv6_host(self) -> None:
        assert extract_hosts_from_connection_string("couchbase://[::1]:8091") == ["::1"]

    def test_multiple_ipv6_hosts(self) -> None:
        assert extract_hosts_from_connection_string(
            "couchbases://[2001:db8::1]:18091,[::1]:18091"
        ) == ["2001:db8::1", "::1"]

    def test_userinfo_ignored(self) -> None:
        """A user:pass@ prefix must not be mistaken for the host."""
        assert extract_hosts_from_connection_string(
            "couchbase://user:pass@host1:8091"
        ) == ["host1"]

    def test_empty_connection_string_returns_no_hosts(self) -> None:
        assert extract_hosts_from_connection_string("") == []

    def test_malformed_connection_string_returns_no_hosts(self) -> None:
        assert extract_hosts_from_connection_string("not-a-url") == []


class TestIsCapellaConnection:
    def test_capella_host_detected(self) -> None:
        assert (
            is_capella_connection("couchbases://cb.abc123.cloud.couchbase.com") is True
        )

    def test_self_managed_host_not_detected(self) -> None:
        assert is_capella_connection("couchbase://localhost") is False
        assert is_capella_connection("couchbases://my-cluster.internal") is False

    def test_mixed_hosts_not_all_capella_not_detected(self) -> None:
        """Every host must be a Capella host for the connection to count as Capella."""
        assert (
            is_capella_connection(
                "couchbases://node1.abc123.cloud.couchbase.com,node2.internal"
            )
            is False
        )

    def test_multiple_capella_hosts_detected(self) -> None:
        assert (
            is_capella_connection(
                "couchbases://node1.abc123.cloud.couchbase.com,"
                "node2.abc123.cloud.couchbase.com"
            )
            is True
        )


class TestDetermineSSLVerification:
    def test_non_tls(self) -> None:
        """Non-TLS connection should disable SSL verification."""
        assert determine_ssl_verification("couchbase://localhost", None) is False

    def test_tls_no_cert(self) -> None:
        """TLS connection without cert uses system CA bundle."""
        assert determine_ssl_verification("couchbases://localhost", None) is True

    def test_tls_with_cert(self) -> None:
        """TLS connection with cert uses provided cert."""
        result = determine_ssl_verification("couchbases://localhost", "/path/to/ca.pem")
        assert result == "/path/to/ca.pem"


class TestRestClientAuth:
    """rest_client_auth: the REST equivalent of the SDK's authenticator choice."""

    CERT_SETTINGS: ClassVar[dict[str, str]] = {
        "connection_string": "couchbases://localhost",
        "client_cert_path": "/path/to/client.pem",
        "client_key_path": "/path/to/client.key",
    }

    def test_password_mode_returns_basic_auth_and_a_context_trusting_the_ca(
        self,
    ) -> None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        settings = {
            "connection_string": "couchbases://localhost",
            "username": "admin",
            "password": "secret",
            "ca_cert_path": "/path/to/ca.pem",
        }
        with patch(
            "cb_mcp.utils.operational.connection_string.ssl.create_default_context",
            return_value=context,
        ) as create_context:
            verify, auth = rest_client_auth(settings)

        create_context.assert_called_once_with(cafile="/path/to/ca.pem")
        assert verify is context
        assert auth == ("admin", "secret")

    def test_non_tls_disables_verification(self) -> None:
        verify, auth = rest_client_auth(
            {
                "connection_string": "couchbase://localhost",
                "username": "admin",
                "password": "secret",
                "disable_x509_strict": True,
            }
        )
        assert verify is False
        assert auth == ("admin", "secret")

    @pytest.mark.parametrize(
        ("setting", "strict"),
        [
            ({}, True),
            ({"disable_x509_strict": False}, True),
            ({"disable_x509_strict": True}, False),
        ],
    )
    def test_strict_validation_is_on_unless_disabled(
        self, setting: dict[str, bool], strict: bool
    ) -> None:
        """Whatever the Python version's default context is, only the setting decides."""
        context = ssl.create_default_context()
        context.verify_flags |= ssl.VERIFY_X509_STRICT  # as on Python 3.13
        with patch(
            "cb_mcp.utils.operational.connection_string.httpx.create_ssl_context",
            return_value=context,
        ):
            verify, _ = rest_client_auth(
                {
                    "connection_string": "couchbases://localhost",
                    "username": "admin",
                    "password": "secret",
                    **setting,
                }
            )
        assert bool(verify.verify_flags & ssl.VERIFY_X509_STRICT) is strict
        # Only the strict flag changes: the chain and the host name are still checked.
        assert verify.verify_mode == ssl.CERT_REQUIRED
        assert verify.check_hostname is True

    def test_cert_mode_loads_chain_and_drops_basic_auth(self) -> None:
        context = MagicMock()
        with (
            patch("os.path.exists", return_value=True),
            patch(
                "cb_mcp.utils.operational.connection_string.httpx.create_ssl_context",
                return_value=context,
            ) as create_context,
        ):
            verify, auth = rest_client_auth(self.CERT_SETTINGS)

        create_context.assert_called_once_with(verify=True)
        context.load_cert_chain.assert_called_once_with(
            "/path/to/client.pem",
            "/path/to/client.key",
            password=_reject_key_passphrase,
        )
        assert verify is context
        assert auth is None

    def test_cert_mode_wins_over_password(self) -> None:
        with (
            patch("os.path.exists", return_value=True),
            patch(
                "cb_mcp.utils.operational.connection_string.httpx.create_ssl_context",
                return_value=MagicMock(),
            ),
        ):
            _, auth = rest_client_auth(
                {**self.CERT_SETTINGS, "username": "admin", "password": "secret"}
            )
        assert auth is None

    def test_cert_mode_trusts_the_given_ca(self) -> None:
        context = MagicMock()
        with (
            patch("os.path.exists", return_value=True),
            patch(
                "cb_mcp.utils.operational.connection_string.ssl.create_default_context",
                return_value=context,
            ) as create_context,
        ):
            rest_client_auth({**self.CERT_SETTINGS, "ca_cert_path": "/path/to/ca.pem"})

        create_context.assert_called_once_with(cafile="/path/to/ca.pem")
        context.load_cert_chain.assert_called_once()

    def test_missing_cert_files_report_basenames_only(self) -> None:
        with (
            patch("os.path.exists", return_value=False),
            pytest.raises(ValueError, match=r"client\.pem or client\.key") as exc,
        ):
            rest_client_auth(self.CERT_SETTINGS)
        assert "/path/to" not in str(exc.value)

    def test_no_credentials_is_a_clear_error(self) -> None:
        """Callable directly (not just via a tool), so it validates for itself."""
        with pytest.raises(ValueError, match="username, password"):
            rest_client_auth({"connection_string": "couchbases://localhost"})


class TestEncryptedClientKey:
    """A passphrase-protected client key is refused up front, never prompted for."""

    @pytest.fixture
    def key_files(self, tmp_path) -> dict[str, str]:
        """A self-signed client cert plus the same key in each on-disk form."""
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "client")])
        now = datetime.datetime.now(datetime.UTC)
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .sign(key, hashes.SHA256())
        )
        pem = serialization.Encoding.PEM
        passphrase = serialization.BestAvailableEncryption(b"secret")
        files = {
            "cert": cert.public_bytes(pem),
            "plain": key.private_bytes(
                pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            ),
            "pkcs8": key.private_bytes(
                pem, serialization.PrivateFormat.PKCS8, passphrase
            ),
            "legacy": key.private_bytes(
                pem, serialization.PrivateFormat.TraditionalOpenSSL, passphrase
            ),
        }
        paths = {}
        for label, data in files.items():
            paths[label] = str(tmp_path / f"{label}.pem")
            pathlib.Path(paths[label]).write_bytes(data)
        return paths

    def test_detects_both_encrypted_pem_forms(self, key_files) -> None:
        assert client_key_is_encrypted(key_files["pkcs8"])
        assert client_key_is_encrypted(key_files["legacy"])

    def test_plain_or_unreadable_key_is_not_reported_encrypted(
        self, key_files, tmp_path
    ) -> None:
        assert not client_key_is_encrypted(key_files["plain"])
        assert not client_key_is_encrypted(str(tmp_path / "missing.pem"))

    @pytest.mark.parametrize("form", ["pkcs8", "legacy"])
    def test_rest_auth_fails_fast_instead_of_prompting(self, key_files, form) -> None:
        """Regression: with no ``password`` callback OpenSSL waits on the tty."""
        settings = {
            "connection_string": "couchbases://localhost",
            "client_cert_path": key_files["cert"],
            "client_key_path": key_files[form],
        }
        with pytest.raises(ValueError, match="Client key is encrypted") as exc:
            rest_client_auth(settings)
        assert key_files[form] not in str(exc.value)

    def test_rest_auth_still_loads_an_unencrypted_key(self, key_files) -> None:
        verify, auth = rest_client_auth(
            {
                "connection_string": "couchbases://localhost",
                "client_cert_path": key_files["cert"],
                "client_key_path": key_files["plain"],
            }
        )
        assert isinstance(verify, ssl.SSLContext)
        assert auth is None


class TestDetermineSSLVerificationCapella:
    """determine_ssl_verification's Capella branch."""

    def test_capella_returns_bundled_ca_when_present(self) -> None:
        """For *.cloud.couchbase.com hosts, the Capella CA bundle should
        be returned when the file is present on disk."""
        capella_conn = "couchbases://cb.abc123.cloud.couchbase.com"

        with (
            patch(
                "cb_mcp.utils.operational.connection_string._get_capella_root_ca_path",
                return_value="/fake/capella_root_ca.pem",
            ),
            patch(
                "cb_mcp.utils.operational.connection_string.os.path.exists",
                return_value=True,
            ),
        ):
            result = determine_ssl_verification(capella_conn, None)

        assert result == "/fake/capella_root_ca.pem"

    def test_capella_detected_with_port_and_query_params(self) -> None:
        """Ports and query parameters must not break Capella detection."""
        capella_conn = "couchbases://cb.abc123.cloud.couchbase.com:11207?network=auto"

        with (
            patch(
                "cb_mcp.utils.operational.connection_string._get_capella_root_ca_path",
                return_value="/fake/capella_root_ca.pem",
            ),
            patch(
                "cb_mcp.utils.operational.connection_string.os.path.exists",
                return_value=True,
            ),
        ):
            result = determine_ssl_verification(capella_conn, None)

        assert result == "/fake/capella_root_ca.pem"

    def test_capella_detected_with_query_params_only(self) -> None:
        """Query parameters without a port must not break Capella detection."""
        capella_conn = "couchbases://cb.abc123.cloud.couchbase.com?network=external"

        with (
            patch(
                "cb_mcp.utils.operational.connection_string._get_capella_root_ca_path",
                return_value="/fake/capella_root_ca.pem",
            ),
            patch(
                "cb_mcp.utils.operational.connection_string.os.path.exists",
                return_value=True,
            ),
        ):
            result = determine_ssl_verification(capella_conn, None)

        assert result == "/fake/capella_root_ca.pem"

    def test_capella_falls_back_to_system_bundle_when_missing(self) -> None:
        """If the bundled Capella CA cannot be located on disk, fall back
        to the system CA bundle (verify=True) so connections still work."""
        capella_conn = "couchbases://cb.abc123.cloud.couchbase.com"

        with (
            patch(
                "cb_mcp.utils.operational.connection_string._get_capella_root_ca_path",
                return_value="/missing/capella_root_ca.pem",
            ),
            patch(
                "cb_mcp.utils.operational.connection_string.os.path.exists",
                return_value=False,
            ),
        ):
            result = determine_ssl_verification(capella_conn, None)

        assert result is True

    def test_capella_ignores_user_ca_path(self) -> None:
        """A Capella host should pick the bundled Capella CA over a
        user-supplied CA path — Capella certs are pinned."""
        capella_conn = "couchbases://cb.abc123.cloud.couchbase.com"

        with (
            patch(
                "cb_mcp.utils.operational.connection_string._get_capella_root_ca_path",
                return_value="/fake/capella_root_ca.pem",
            ),
            patch(
                "cb_mcp.utils.operational.connection_string.os.path.exists",
                return_value=True,
            ),
        ):
            result = determine_ssl_verification(capella_conn, "/user/supplied/ca.pem")

        assert result == "/fake/capella_root_ca.pem"


class TestGetCapellaRootCAPath:
    """_get_capella_root_ca_path resource resolution."""

    def test_uses_importlib_resources_when_available(self) -> None:
        """The installed-package path uses importlib.resources.files()."""
        fake_path = MagicMock()
        fake_path.__str__ = lambda self: (
            "/site-packages/cb_mcp/certs/capella_root_ca.pem"
        )

        with patch("cb_mcp.utils.operational.connection_string.files") as mock_files:
            mock_files.return_value.joinpath.return_value = fake_path
            result = _get_capella_root_ca_path()

        assert result == "/site-packages/cb_mcp/certs/capella_root_ca.pem"
        mock_files.assert_called_once_with("cb_mcp.utils.operational.certs")

    def test_falls_back_to_dev_path_when_importlib_fails(self) -> None:
        """When importlib.resources raises, the fallback returns a path
        derived from this module's location and logs a fallback message
        when the file exists."""
        with (
            patch(
                "cb_mcp.utils.operational.connection_string.files",
                side_effect=FileNotFoundError("no resource"),
            ),
            patch(
                "cb_mcp.utils.operational.connection_string.os.path.exists",
                return_value=True,
            ),
        ):
            result = _get_capella_root_ca_path()

        # Path must end with the expected filename and the certs/ dir.
        assert result.endswith(os.path.join("certs", "capella_root_ca.pem"))

    def test_returns_fallback_path_even_when_file_missing(self) -> None:
        """If both the resource lookup AND the fallback file are missing,
        the fallback path is still returned (with a warning logged)."""
        with (
            patch(
                "cb_mcp.utils.operational.connection_string.files",
                side_effect=ImportError("no module"),
            ),
            patch(
                "cb_mcp.utils.operational.connection_string.os.path.exists",
                return_value=False,
            ),
        ):
            result = _get_capella_root_ca_path()

        assert result.endswith(os.path.join("certs", "capella_root_ca.pem"))


class TestStrictCertValidationAgainstARealServer:
    """A private CA whose Basic Constraints is not marked critical (the CBSE-24145 CA).

    Python 3.13's strict X.509 validation rejects it with "Basic Constraints of
    CA cert not marked critical"; the Couchbase SDK connection accepts it. A
    local TLS server is the only way to see the handshake outcome rather than
    the flag.
    """

    @pytest.fixture
    def server(self, tmp_path):
        now = datetime.datetime.now(datetime.UTC)

        def name(cn: str) -> x509.Name:
            return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])

        ca_key = ec.generate_private_key(ec.SECP256R1())
        ca = (
            x509.CertificateBuilder()
            .subject_name(name("test ca"))
            .issuer_name(name("test ca"))
            .public_key(ca_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(
                x509.BasicConstraints(ca=True, path_length=None), critical=False
            )
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()),
                critical=False,
            )
            # Strict validation also requires KeyUsage on a CA (OpenSSL 4 reports
            # its absence before Basic Constraints); with it, the only defect
            # is the non-critical Basic Constraints.
            .add_extension(
                x509.KeyUsage(
                    digital_signature=False,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .sign(ca_key, hashes.SHA256())
        )
        leaf_key = ec.generate_private_key(ec.SECP256R1())
        leaf = (
            x509.CertificateBuilder()
            .subject_name(name("node"))
            .issuer_name(ca.subject)
            .public_key(leaf_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(
                x509.SubjectAlternativeName(
                    [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
                ),
                critical=False,
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
                critical=False,
            )
            .sign(ca_key, hashes.SHA256())
        )
        pem = serialization.Encoding.PEM
        ca_path = tmp_path / "ca.pem"
        ca_path.write_bytes(ca.public_bytes(pem))
        leaf_path = tmp_path / "leaf.pem"
        leaf_path.write_bytes(
            leaf.public_bytes(pem)
            + leaf_key.private_bytes(
                pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            )
        )

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *args) -> None:
                pass

        httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(leaf_path)
        httpd.socket = tls.wrap_socket(httpd.socket, server_side=True)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        yield httpd.server_address[1], str(ca_path)
        httpd.shutdown()
        httpd.server_close()

    @staticmethod
    def _get(port: int, ca_path: str, **setting: bool) -> httpx.Response:
        verify, auth = rest_client_auth(
            {
                "connection_string": "couchbases://127.0.0.1",
                "username": "admin",
                "password": "secret",
                "ca_cert_path": ca_path,
                **setting,
            }
        )
        with httpx.Client(verify=verify) as client:
            return client.get(f"https://127.0.0.1:{port}/", auth=auth)

    def test_rejected_by_default(self, server) -> None:
        port, ca_path = server
        # Not every TLS stack rejects this CA even in strict mode (Python 3.14
        # with OpenSSL 4 accepts it), so ask a context built outside our code.
        reference = ssl.create_default_context(cafile=ca_path)
        reference.verify_flags |= ssl.VERIFY_X509_STRICT
        try:
            httpx.get(f"https://127.0.0.1:{port}/", verify=reference)
        except httpx.ConnectError:
            pass
        else:
            pytest.skip("this TLS stack accepts a non-critical CA in strict mode")
        with pytest.raises(httpx.ConnectError, match="not marked critical"):
            self._get(port, ca_path)

    def test_accepted_when_x509_strict_is_disabled(self, server) -> None:
        port, ca_path = server
        assert self._get(port, ca_path, disable_x509_strict=True).status_code == 200
