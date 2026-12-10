# Cluster authentication in the Couchbase MCP Server

There are two authentication hops, and they are independent:

```
MCP client ──JWT1──► MCP server ──credential──► Couchbase cluster
           OAuth: which tools              this document: which identity
```

[OAUTH.md](OAUTH.md) covers the first hop — which client may call which tool.
This document covers the second: how the server authenticates **to the
cluster**.

Four modes are supported:

| Mode | Cluster identity | Configured with |
| --- | --- | --- |
| Username / password (default) | One database user | `CB_USERNAME` / `CB_PASSWORD` |
| mTLS | The client certificate's user | `CB_CLIENT_CERT_PATH` / `CB_CLIENT_KEY_PATH` |
| **JWT, client credentials** | One IdP-managed application identity | `CB_MCP_CLUSTER_JWT_*`, MCP OAuth **off** |
| **JWT, token exchange** | **Each calling end user** | `CB_MCP_CLUSTER_JWT_*`, MCP OAuth **on** |

The two JWT modes share the same settings. Which one runs is decided by MCP
OAuth, not by a separate switch:

- **MCP OAuth configured** (`--transport=http` + `CB_MCP_OAUTH_JWT_*`): token
  exchange. There is a user token, so the cluster sees that user.
- **No MCP OAuth** (stdio, or HTTP without OAuth): client credentials. There
  is no user token to exchange, so the cluster sees the application identity.

JWT mode removes the long-lived cluster password from the deployment: the
server fetches a short-lived, cluster-audienced token from your authorization
server and renews it as it expires. The identity is managed — and revoked —
in the IdP.

> **Client credentials is one application identity, not per-user identity.**
> Every cluster operation is attributed to the configured client, whichever end
> user caused it. For per-user identity, use [token exchange](#token-exchange-per-user-identity).

---

## Requirements

- Couchbase Server with JWT authentication enabled and an issuer configured
  for your IdP (`/settings/jwt`). Enterprise Edition only.
- `couchbase` Python SDK 4.6.0 or later, for `JwtAuthenticator` and
  `Cluster.set_authenticator`. Enforced by the dependency floor.
- An authorization server supporting the `client_credentials` grant (or, for
  token exchange, the RFC 8693 `token-exchange` grant) with
  `client_secret_post` client authentication, able to mint a token audienced
  for the cluster.
- **TLS to the cluster** (`couchbases://` plus `CB_CA_CERT_PATH` for a
  self-signed CA). The SDK sends the JWT over KV with SASL OAUTHBEARER, which
  the cluster only accepts on an encrypted connection: over plain
  `couchbase://` every KV operation fails with an authentication error even
  though HTTP services work.

---

## Activation contract

1. All four of `--cluster-jwt-token-url`, `--cluster-jwt-client-id`,
   `--cluster-jwt-client-secret` and `--cluster-jwt-audience` must be present.
   Partial configuration **fails loud** with a usage error rather than
   silently leaving static credentials in charge.
2. The mode **cannot be combined** with `--password` or with client
   certificates. Configuring both is a usage error at startup, because
   preferring one silently would make the server's cluster identity depend on
   which branch happened to win.
3. It **fails closed**. If a token cannot be obtained, the tool call fails.
   There is no fallback to any other credential.

Unlike OAuth, this mode is **not** restricted to the HTTP transport — a stdio
deployment can use it too.

---

## Configuration

| Flag | Environment variable | Required |
| --- | --- | --- |
| `--cluster-jwt-token-url` | `CB_MCP_CLUSTER_JWT_TOKEN_URL` | yes |
| `--cluster-jwt-client-id` | `CB_MCP_CLUSTER_JWT_CLIENT_ID` | yes |
| `--cluster-jwt-client-secret` | `CB_MCP_CLUSTER_JWT_CLIENT_SECRET` | yes |
| `--cluster-jwt-audience` | `CB_MCP_CLUSTER_JWT_AUDIENCE` | yes |
| `--cluster-jwt-scope` | `CB_MCP_CLUSTER_JWT_SCOPE` | no |

Prefer the environment variables over the flags for the secret, so it does not
reach the process table or your shell history.

```bash
export CB_CONNECTION_STRING=couchbases://localhost
export CB_CA_CERT_PATH=/path/to/cluster-ca.pem
export CB_MCP_CLUSTER_JWT_TOKEN_URL=https://auth.example.com/oauth/token
export CB_MCP_CLUSTER_JWT_CLIENT_ID=couchbase-mcp-server
export CB_MCP_CLUSTER_JWT_CLIENT_SECRET=...
export CB_MCP_CLUSTER_JWT_AUDIENCE=couchbase-cluster
couchbase-mcp-server
```

Note that `CB_USERNAME` may still be set — it is reported in diagnostics — but
it is not used to authenticate in this mode.

---

## What happens at runtime

1. On the first tool call that needs the cluster, the server requests a token
   from the authorization server and opens the cluster connection with
   `JwtAuthenticator`.
2. The token is cached in process memory and reused until it is within 60
   seconds of expiry.
3. On renewal the new token is applied to the **open** connection with
   `Cluster.set_authenticator`. The SDK re-authenticates live over OAUTHBEARER
   on existing KV connections and uses the new bearer for HTTP services, so a
   renewal does not cost a reconnect.
4. Direct REST calls to the Management, Query and Index services send
   `Authorization: Bearer <token>` instead of basic auth.
5. Expiry is tracked on the wall clock, the clock the token's `exp` and the
   cluster use. (The monotonic clock stops while a laptop sleeps or a VM is
   paused, which would keep an expired token in use after resume.)
6. If the cluster nevertheless **rejects** the cached token (KV authentication
   failure, SQL++ error 2120, or REST 401, e.g. after clock skew or an IdP
   signing-key rotation), the token is discarded and the tool call is retried
   **once** with a fresh one. Only authentication failures are retried, never
   authorization failures (403, SQL++ 13014): those are the identity lacking a
   role, which a new token would not change. In token-exchange mode only the
   calling user's token is discarded.

The cache is per process. A `--workers N` deployment holds N independent
caches and makes N token requests per renewal interval.

---

## Token exchange (per-user identity)

When MCP OAuth is enabled, the server reaches the cluster **as the user who
called the tool**:

```
user/agent ──JWT1 (aud = this MCP server)──► MCP server
                                              │ RFC 8693 token exchange
                                              │ subject_token = JWT1
                                              ▼
                                        authorization server
                                              │ JWT2: same subject,
                                              │ aud = cluster
                                              ▼
MCP server ──JWT2──► Couchbase cluster (that user's RBAC)
```

1. MCP OAuth validates JWT1 and gates tools by scope, exactly as in
   [OAUTH.md](OAUTH.md).
2. For a tool that needs the cluster, the server posts
   `grant_type=urn:ietf:params:oauth:grant-type:token-exchange` with JWT1 as
   `subject_token`, its own client id and secret, and
   `audience=<CB_MCP_CLUSTER_JWT_AUDIENCE>`.
3. JWT2 is cached **per subject** (JWT1's `sub`) until 60 s before expiry,
   and never beyond JWT1's own `exp`: a user whose MCP token expired cannot
   keep reaching the cluster through the cache.
4. Each user gets their own cluster connection in the process, renewed in
   place with `set_authenticator`. REST calls send that user's JWT2.
5. Per-user connections are bounded, with no background thread. On incoming
   calls (at most once a minute, and always when a new user arrives at the
   cap):
   - a connection unused for **30 minutes** is closed;
   - at most **100** connections stay open per process. A new user beyond
     that closes the least recently used one, but only one unused for at
     least 5 minutes. The server cannot tell when a tool has finished with a
     connection, so a recently used one may still be running a query. If
     every candidate is that recent, the cap is exceeded and a warning is
     logged instead.

   A closed user's next call exchanges again and reconnects (about a second).
   These limits are fixed for now and not configurable.
   `get_server_configuration_status` reports `cluster_connections_open`.

The server adds no claims and does no scope-to-role mapping: what the user can
do in the cluster is decided entirely by the cluster's RBAC for that user.

**Activation.** The same four settings as client credentials, with MCP OAuth
enabled (`--transport=http` and `CB_MCP_OAUTH_JWT_*`).

- It fails closed: a request without a validated OAuth token, a token without
  `sub`, or a rejected exchange fails the tool call. There is no fallback
  identity.

```bash
export CB_CONNECTION_STRING=couchbases://localhost
export CB_CA_CERT_PATH=/path/to/cluster-ca.pem
# Hop 1: validate JWT1
export CB_MCP_OAUTH_JWT_JWKS_URI=https://idp.example.com/realms/x/protocol/openid-connect/certs
export CB_MCP_OAUTH_JWT_ISSUER=https://idp.example.com/realms/x
export CB_MCP_OAUTH_JWT_AUDIENCE=couchbase-mcp-server
# Hop 2: exchange for JWT2
export CB_MCP_CLUSTER_JWT_TOKEN_URL=https://idp.example.com/realms/x/protocol/openid-connect/token
export CB_MCP_CLUSTER_JWT_CLIENT_ID=couchbase-mcp-server
export CB_MCP_CLUSTER_JWT_CLIENT_SECRET=...
export CB_MCP_CLUSTER_JWT_AUDIENCE=couchbase-cluster
couchbase-mcp-server --transport=http
```

**Authorization-server notes (Keycloak 26.2+, standard token exchange):**

- On the MCP server's confidential client, enable *Standard Token Exchange*
  (`standard.token.exchange.enabled=true`).
- JWT1 must list that client in its `aud`, or Keycloak rejects the exchange
  with `invalid_request`/`Client is not within the token audience`. Add an
  *Audience* mapper for it on the client the agent uses to get JWT1.
- The exchanging client needs an *Audience* mapper for the cluster audience
  (`couchbase-cluster`) so JWT2 carries it.

---

## Cluster-side configuration

The cluster decides what the identity may do; the MCP server performs no
mapping of its own. With JIT provisioning off, the token's `sub` must resolve
to a pre-created external user. With JIT on, the cluster maps the token's
`groups` / `roles` claims to cluster roles.

In token-exchange mode the subject is the end user, so create (or JIT-map)
one external user per person. With Keycloak, whose `sub` is a UUID, set the
issuer's `subClaim` to `preferred_username` so external users can be named
after the login.

A client-credentials `sub` is often unergonomic as a username (Auth0, for
example, issues `<client_id>@clients`). Use the issuer's identity-mapping
rules to map it to a sensible database user rather than creating a user with
that literal name.

---

## Troubleshooting

| Symptom | Likely cause |
| --- | --- |
| `Incomplete cluster JWT configuration` at startup | One of the four required settings is missing. |
| `HTTP 400 for the cluster token exchange` | The exchange is not enabled on the client, or JWT1's `aud` does not include the exchanging client. |
| Every KV operation fails with an authentication error, HTTP tools work | Plain `couchbase://`; JWT over KV needs `couchbases://`. |
| Key-value reads time out (`UnAmbiguousTimeoutException`) for one user only | That user has no role on the collection; the SDK cannot see it and retries until timeout instead of reporting access denied. |
| `Cluster JWT settings cannot be combined with static cluster credentials` | `CB_PASSWORD` or a client certificate is still set. |
| `Authorization server returned HTTP 401` | Wrong client id or secret, or the client is not authorised for this audience. |
| `Could not reach the authorization server` | Network path or token URL. |
| Connects, but every operation is denied | The token is valid and the cluster accepted it, but the identity it resolved to has no roles. Check the external user or the JIT mapping. |

Token values, their claims and the client secret are never written to the
operational logs, the diagnostic record, or an error message. The diagnostic
record reports `cluster_jwt_client_secret_configured` as a boolean only.
