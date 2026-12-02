"""Unit tests for resolving REST endpoints from ``nodeServices`` (DA-2522).

The REST tools used to take their addresses from the SDK's ``ping``, which
reports only the IP each node was reached on. Against a certificate with DNS
SANs only, TLS host-name verification then fails. They now ask
``/pools/default/nodeServices`` — which names every node and its ports — once,
cache the answer, and ask again (once) whenever the first attempt failed,
even if the refreshed answer names the same nodes. Every host in the connection
string is asked in turn, and on a refresh the nodes of the cached answer are
asked too, since the connection string's hosts may be the very nodes that left.
The SDK's ``ping`` is only consulted, for port-mapped clusters, once the
standard management port has failed everywhere. If no node answers
``nodeServices``, the call fails naming every endpoint tried.

The payload below is trimmed from a real 3-node 8.0.3 cluster where every node
has its own hostname and its own ports, and cb2/cb3 run different services.
"""

from __future__ import annotations

import gc
import json
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from cb_mcp.utils.operational import index_utils
from cb_mcp.utils.operational.index_utils import (
    _endpoints_for_service,
    get_cluster_topology,
)

NODE_SERVICES = {
    "nodesExt": [
        {
            "services": {
                "mgmt": 8091,
                "mgmtSSL": 18091,
                "n1ql": 8093,
                "n1qlSSL": 18093,
                "indexHttp": 9102,
                "indexHttps": 19102,
                "kv": 11210,
            },
            "thisNode": True,
            "hostname": "cb1.test.local",
        },
        {
            "services": {
                "mgmt": 8191,
                "mgmtSSL": 18191,
                "indexHttp": 9202,
                "indexHttps": 19202,
                "kv": 11310,
            },
            "hostname": "cb2.test.local",
        },
        {
            "services": {
                "mgmt": 8291,
                "mgmtSSL": 18291,
                "n1ql": 8293,
                "n1qlSSL": 18293,
                "kv": 11410,
            },
            "hostname": "cb3.test.local",
        },
    ]
}


class TestServiceEndpoints:
    """``_endpoints_for_service``: one ``host:port`` per node running the service."""

    def test_management_uses_each_nodes_own_hostname_and_port(self):
        assert _endpoints_for_service(
            NODE_SERVICES, "cb1.test.local", "management", False
        ) == [
            "cb1.test.local:8091",
            "cb2.test.local:8191",
            "cb3.test.local:8291",
        ]

    def test_tls_uses_the_tls_ports(self):
        assert _endpoints_for_service(
            NODE_SERVICES, "cb1.test.local", "management", True
        ) == [
            "cb1.test.local:18091",
            "cb2.test.local:18191",
            "cb3.test.local:18291",
        ]

    def test_query_skips_nodes_that_do_not_run_it(self):
        assert _endpoints_for_service(
            NODE_SERVICES, "cb1.test.local", "query", True
        ) == [
            "cb1.test.local:18093",
            "cb3.test.local:18293",
        ]

    def test_node_without_a_hostname_is_reached_on_the_host_that_answered(self):
        payload = {"nodesExt": [{"services": {"mgmt": 8091}}]}
        assert _endpoints_for_service(payload, "10.0.0.5", "management", False) == [
            "10.0.0.5:8091"
        ]

    def test_ipv6_hostname_is_bracketed(self):
        payload = {"nodesExt": [{"services": {"mgmt": 8091}, "hostname": "::1"}]}
        assert _endpoints_for_service(payload, "::1", "management", False) == [
            "[::1]:8091"
        ]

    def test_cluster_registered_by_ip_reports_ips(self):
        payload = {
            "nodesExt": [{"services": {"n1ql": 8093}, "hostname": "172.31.0.11"}]
        }
        assert _endpoints_for_service(payload, "172.31.0.11", "query", False) == [
            "172.31.0.11:8093"
        ]

    @pytest.fixture
    def with_alternate(self):
        return {
            "nodesExt": [
                {
                    "services": {"mgmt": 8091},
                    "hostname": "node1.internal",
                    "alternateAddresses": {
                        "external": {
                            "hostname": "node1.example.com",
                            "ports": {"mgmt": 30091},
                        }
                    },
                },
            ]
        }

    def test_external_address_is_chosen_when_the_cluster_was_reached_on_it(
        self, with_alternate
    ):
        assert _endpoints_for_service(
            with_alternate, "node1.example.com", "management", False
        ) == ["node1.example.com:30091"]

    def test_internal_address_is_chosen_otherwise_and_never_both(self, with_alternate):
        # One per node: the query tools report each node, so listing a node under
        # both addresses would count it twice.
        assert _endpoints_for_service(
            with_alternate, "node1.internal", "management", False
        ) == ["node1.internal:8091"]


class _FakeHttpx:
    """Stands in for ``httpx.Client``: ``routes`` maps a URL to a payload or an exception.

    A URL with no route refuses the connection.
    """

    def __init__(self, routes):
        self.routes = routes
        self.requested: list[str] = []

    def __call__(self, *args, **kwargs):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, auth=None):
        self.requested.append(url)
        outcome = self.routes.get(url, httpx.ConnectError(f"no route to {url}"))
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: outcome)


class _FakeCluster:
    """Stands in for the SDK ``Cluster``.

    A class rather than a ``SimpleNamespace``: the node cache holds clusters
    weakly, and a namespace cannot be weakly referenced. ``ping`` reports the
    given management ``remote`` addresses, as the SDK does (IP:port).
    """

    def __init__(self, management_remotes=()):
        self.management_remotes = list(management_remotes)
        self.pinged = 0

    def ping(self, *args, **kwargs):
        self.pinged += 1
        report = {
            "services": {"management": [{"remote": r} for r in self.management_remotes]}
        }
        return SimpleNamespace(as_json=lambda: json.dumps(report))


@pytest.fixture
def cluster():
    """One cluster per test, so calls within a test share a cache entry."""
    return _FakeCluster()


def _iterate(
    cluster, connection_string="couchbase://cb1.test.local", service="management"
):
    return get_cluster_topology(cluster, connection_string, service, True, None)


class TestIterServiceEndpoints:
    BOOTSTRAP = "http://cb1.test.local:8091/pools/default/nodeServices"

    def test_first_use_asks_the_connection_strings_host_on_the_standard_port(
        self, cluster
    ):
        fake = _FakeHttpx({self.BOOTSTRAP: NODE_SERVICES})
        with patch.object(index_utils.httpx, "Client", fake):
            first = next(_iterate(cluster))
        assert fake.requested == [self.BOOTSTRAP]
        assert first == [
            "cb1.test.local:8091",
            "cb2.test.local:8191",
            "cb3.test.local:8291",
        ]

    def test_tls_connection_string_asks_the_tls_management_port(self, cluster):
        url = "https://cb1.test.local:18091/pools/default/nodeServices"
        fake = _FakeHttpx({url: NODE_SERVICES})
        with patch.object(index_utils.httpx, "Client", fake):
            first = next(_iterate(cluster, "couchbases://cb1.test.local"))
        assert fake.requested == [url]
        assert first[0] == "cb1.test.local:18091"

    def test_success_is_served_from_the_cache_without_another_request(self, cluster):
        fake = _FakeHttpx({self.BOOTSTRAP: NODE_SERVICES})
        with patch.object(index_utils.httpx, "Client", fake):
            next(_iterate(cluster))
            gen = _iterate(cluster)
            cached = next(gen)
            gen.close()  # the caller's host loop returned on success
        assert len(fake.requested) == 1
        assert cached[0] == "cb1.test.local:8091"

    def test_the_cache_is_shared_across_services(self, cluster):
        fake = _FakeHttpx({self.BOOTSTRAP: NODE_SERVICES})
        with patch.object(index_utils.httpx, "Client", fake):
            next(_iterate(cluster, service="management"))
            query = next(_iterate(cluster, service="query"))
        assert len(fake.requested) == 1
        assert query == ["cb1.test.local:8093", "cb3.test.local:8293"]

    def test_first_boot_does_not_ask_twice(self, cluster):
        """The first answer is already fresh, so a failure on it gets no refresh."""
        fake = _FakeHttpx({self.BOOTSTRAP: NODE_SERVICES})
        with patch.object(index_utils.httpx, "Client", fake):
            gen = _iterate(cluster)
            next(gen)
            with pytest.raises(StopIteration):
                next(gen)
        assert len(fake.requested) == 1

    def test_failure_on_cached_nodes_refreshes_once_and_yields_the_new_nodes(
        self, cluster
    ):
        moved = {
            "nodesExt": [{"services": {"mgmt": 9000}, "hostname": "cb9.test.local"}]
        }
        fake = _FakeHttpx({self.BOOTSTRAP: NODE_SERVICES})
        with patch.object(index_utils.httpx, "Client", fake):
            next(_iterate(cluster))  # first boot fills the cache
            gen = _iterate(cluster)
            assert next(gen)[0] == "cb1.test.local:8091"  # cached
            fake.routes[self.BOOTSTRAP] = moved
            refreshed = next(gen)  # the caller found nothing answering and came back
            with pytest.raises(StopIteration):
                next(gen)  # and there is no third try
        assert refreshed == ["cb9.test.local:9000"]
        assert len(fake.requested) == 2

    def test_refresh_that_finds_the_same_nodes_yields_them_again(self, cluster):
        """Whatever the failure was (a timeout, a 5xx), the nodes get one more try."""
        fake = _FakeHttpx({self.BOOTSTRAP: NODE_SERVICES})
        with patch.object(index_utils.httpx, "Client", fake):
            next(_iterate(cluster))
            gen = _iterate(cluster)
            cached = next(gen)
            again = next(gen)
            with pytest.raises(StopIteration):
                next(gen)  # still only one retry
        assert again == cached
        assert len(fake.requested) == 2

    def test_an_empty_cached_list_refreshes_straight_away(self, cluster):
        """A service added since the first call must not stay invisible."""
        before = {
            "nodesExt": [{"services": {"mgmt": 8091}, "hostname": "cb1.test.local"}]
        }
        after = {
            "nodesExt": [
                {"services": {"mgmt": 8091, "n1ql": 8093}, "hostname": "cb1.test.local"}
            ]
        }
        fake = _FakeHttpx({self.BOOTSTRAP: before})
        with patch.object(index_utils.httpx, "Client", fake):
            assert next(_iterate(cluster, service="query")) == []
            fake.routes[self.BOOTSTRAP] = after
            assert next(_iterate(cluster, service="query")) == ["cb1.test.local:8093"]

    def test_no_answer_on_the_standard_port_fails_rather_than_guessing(self, cluster):
        """A cluster with management elsewhere is not supported: the call fails
        with the reason."""
        fake = _FakeHttpx({self.BOOTSTRAP: httpx.ConnectError("refused")})
        with (
            patch.object(index_utils.httpx, "Client", fake),
            pytest.raises(
                RuntimeError, match=r"Could not get nodeServices from cb1.*refused"
            ),
        ):
            next(_iterate(cluster))
        assert fake.requested == [self.BOOTSTRAP]

    def test_a_later_connection_string_host_answers_when_the_first_is_down(
        self, cluster
    ):
        second = "http://cb2.test.local:8091/pools/default/nodeServices"
        fake = _FakeHttpx(
            {self.BOOTSTRAP: httpx.ConnectError("down"), second: NODE_SERVICES}
        )
        with patch.object(index_utils.httpx, "Client", fake):
            first = next(_iterate(cluster, "couchbase://cb1.test.local,cb2.test.local"))
        assert fake.requested == [self.BOOTSTRAP, second]
        assert first[0] == "cb1.test.local:8091"
        assert index_utils._node_services_cache[cluster][1] == "cb2.test.local"
        assert cluster.pinged == 0  # the standard port answered, so no ping

    def test_refresh_falls_back_to_the_nodes_of_the_cached_answer(self, cluster):
        """The connection string's host is gone, but the cluster still has nodes
        that know the new topology; they are asked at the management port the
        cached answer gave."""
        survivors = {"nodesExt": NODE_SERVICES["nodesExt"][1:]}
        cb2 = "http://cb2.test.local:8191/pools/default/nodeServices"
        fake = _FakeHttpx({self.BOOTSTRAP: NODE_SERVICES})
        with patch.object(index_utils.httpx, "Client", fake):
            next(_iterate(cluster))  # first boot fills the cache
            gen = _iterate(cluster)
            next(gen)
            fake.routes[self.BOOTSTRAP] = httpx.ConnectError("decommissioned")
            fake.routes[cb2] = survivors
            refreshed = next(gen)
        assert fake.requested[1:] == [self.BOOTSTRAP, cb2]
        assert refreshed == ["cb2.test.local:8191", "cb3.test.local:8291"]
        assert index_utils._node_services_cache[cluster][1] == "cb2.test.local"

    def test_clusters_with_the_same_connection_string_do_not_share_an_entry(
        self, cluster
    ):
        other = _FakeCluster()
        elsewhere = {
            "nodesExt": [{"services": {"mgmt": 8091}, "hostname": "other.test.local"}]
        }
        fake = _FakeHttpx({self.BOOTSTRAP: NODE_SERVICES})
        with patch.object(index_utils.httpx, "Client", fake):
            assert next(_iterate(cluster))[0] == "cb1.test.local:8091"
            fake.routes[self.BOOTSTRAP] = elsewhere
            assert next(_iterate(other)) == ["other.test.local:8091"]
            assert next(_iterate(cluster))[0] == "cb1.test.local:8091"

    def test_the_cache_entry_goes_away_with_its_cluster(self):
        gone = _FakeCluster()
        fake = _FakeHttpx({self.BOOTSTRAP: NODE_SERVICES})
        with patch.object(index_utils.httpx, "Client", fake):
            next(_iterate(gone))
        assert gone in index_utils._node_services_cache
        del gone
        gc.collect()
        assert len(index_utils._node_services_cache) == 0

    def test_port_mapped_cluster_is_found_through_the_ports_the_sdk_reports(self):
        """The connection string carries a KV port, so management elsewhere is only
        known to the SDK. Its port is used, but the host stays the connection
        string's name, not the IP ``ping`` reports, so TLS verification still sees
        the name on the certificate."""
        mapped = "http://cb1.test.local:19191/pools/default/nodeServices"
        cluster = _FakeCluster(["127.0.0.1:19191", "127.0.0.1:19291"])
        fake = _FakeHttpx(
            {self.BOOTSTRAP: httpx.ConnectError("refused"), mapped: NODE_SERVICES}
        )
        with patch.object(index_utils.httpx, "Client", fake):
            endpoints = next(_iterate(cluster))
        assert fake.requested == [self.BOOTSTRAP, mapped]
        assert endpoints[0] == "cb1.test.local:8091"

    def test_the_sdk_is_only_asked_once_the_standard_port_has_failed(self):
        cluster = _FakeCluster(["127.0.0.1:19191"])
        fake = _FakeHttpx({self.BOOTSTRAP: NODE_SERVICES})
        with patch.object(index_utils.httpx, "Client", fake):
            next(_iterate(cluster))
        assert cluster.pinged == 0

    def test_tls_standard_port_is_not_retried_when_the_sdk_repeats_it(self):
        standard = "https://cb1.test.local:18091/pools/default/nodeServices"
        cluster = _FakeCluster(
            ["127.0.0.1:18091", "[::1]:18191", "bogus", "x:notaport"]
        )
        fake = _FakeHttpx(
            {standard: httpx.ConnectError("refused")}
            | {
                "https://cb1.test.local:18191/pools/default/nodeServices": NODE_SERVICES,
            }
        )
        with patch.object(index_utils.httpx, "Client", fake):
            next(_iterate(cluster, "couchbases://cb1.test.local"))
        assert fake.requested == [
            standard,
            "https://cb1.test.local:18191/pools/default/nodeServices",
        ]

    def test_every_port_failing_names_each_one_tried(self):
        cluster = _FakeCluster(["127.0.0.1:19191"])
        fake = _FakeHttpx(
            {
                self.BOOTSTRAP: httpx.ConnectError("refused"),
                "http://cb1.test.local:19191/pools/default/nodeServices": httpx.ConnectError(
                    "nope"
                ),
            }
        )
        with (
            patch.object(index_utils.httpx, "Client", fake),
            pytest.raises(RuntimeError) as exc,
        ):
            next(_iterate(cluster))
        assert "cb1.test.local:8091" in str(exc.value)
        assert "cb1.test.local:19191" in str(exc.value)

    def test_the_error_lists_every_endpoint_tried(self):
        """Connection-string hosts on the standard port, then on the SDK's ports,
        then (on a refresh) the nodes of the cached answer."""
        cluster = _FakeCluster(["127.0.0.1:19191"])
        connection_string = "couchbase://cb1.test.local,cb2.test.local"
        fake = _FakeHttpx({self.BOOTSTRAP: NODE_SERVICES})
        with patch.object(index_utils.httpx, "Client", fake):
            next(_iterate(cluster, connection_string))  # fills the cache
            fake.routes.clear()  # everything refuses from here on
            with pytest.raises(RuntimeError) as exc:
                index_utils._node_services(
                    cluster, connection_string, True, None, refresh=True
                )
        message = str(exc.value)
        for endpoint in (
            "cb1.test.local:8091",
            "cb2.test.local:8091",
            "cb1.test.local:19191",
            "cb2.test.local:19191",
            "cb2.test.local:8191",
            "cb3.test.local:8291",
        ):
            assert endpoint in message
        # cb1:8091 is also the cached answer's own port for cb1, but asked once
        # in the refresh (the first request was the one that filled the cache).
        assert fake.requested.count(self.BOOTSTRAP) == 2

    def test_a_failing_sdk_ping_does_not_hide_the_standard_port_failure(self):
        class BrokenPing(_FakeCluster):
            def ping(self, *args, **kwargs):
                raise RuntimeError("sdk down")

        fake = _FakeHttpx({self.BOOTSTRAP: httpx.ConnectError("refused")})
        with (
            patch.object(index_utils.httpx, "Client", fake),
            pytest.raises(RuntimeError, match=r"cb1.test.local:8091.*refused"),
        ):
            next(_iterate(BrokenPing()))

    def test_failed_refresh_with_nothing_cached_to_try_raises(self, cluster):
        """The service is not on any cached node and the cluster cannot be asked
        again: there is nothing to attempt, so say why."""
        no_query = {
            "nodesExt": [{"services": {"mgmt": 8091}, "hostname": "cb1.test.local"}]
        }
        fake = _FakeHttpx({self.BOOTSTRAP: no_query})
        with patch.object(index_utils.httpx, "Client", fake):
            assert next(_iterate(cluster, service="query")) == []
            fake.routes[self.BOOTSTRAP] = httpx.ConnectError("down")
            with pytest.raises(RuntimeError, match="Could not get nodeServices"):
                next(_iterate(cluster, service="query"))

    def test_one_node_mode_yields_a_single_node_for_each_attempt(self, cluster):
        fake = _FakeHttpx({self.BOOTSTRAP: NODE_SERVICES})
        with patch.object(index_utils.httpx, "Client", fake):
            first = next(
                get_cluster_topology(
                    cluster,
                    "couchbase://cb1.test.local",
                    "query",
                    True,
                    None,
                    one_node=True,
                )
            )
        # cb2 runs no query service, so the first node that does is cb1.
        assert first == ["cb1.test.local:8093"]

    def test_one_node_mode_retries_the_same_node_after_a_refresh(self, cluster):
        """The failure may have been transient, so the same node is tried once more."""
        other_order = {
            "nodesExt": [*NODE_SERVICES["nodesExt"][:1], *NODE_SERVICES["nodesExt"][2:]]
        }
        fake = _FakeHttpx({self.BOOTSTRAP: NODE_SERVICES})
        with patch.object(index_utils.httpx, "Client", fake):
            attempts = lambda: get_cluster_topology(  # noqa: E731
                cluster,
                "couchbase://cb1.test.local",
                "management",
                True,
                None,
                one_node=True,
            )
            next(attempts())  # fills the cache
            gen = attempts()
            assert next(gen) == ["cb1.test.local:8091"]
            fake.routes[self.BOOTSTRAP] = other_order  # cb2 left; cb1 is still first
            assert next(gen) == ["cb1.test.local:8091"]
            with pytest.raises(StopIteration):
                next(gen)

    def test_connection_string_without_a_host_is_rejected(self, cluster):
        with pytest.raises(ValueError, match="No hosts found"):
            next(_iterate(cluster, "couchbase://"))

    def test_a_failed_refresh_keeps_the_cache_and_stops(self, cluster):
        fake = _FakeHttpx({self.BOOTSTRAP: NODE_SERVICES})
        with patch.object(index_utils.httpx, "Client", fake):
            next(_iterate(cluster))
            gen = _iterate(cluster)
            next(gen)
            fake.routes[self.BOOTSTRAP] = httpx.ConnectError("down")
            with pytest.raises(StopIteration):
                next(gen)
        assert index_utils._node_services_cache[cluster][0] == NODE_SERVICES
