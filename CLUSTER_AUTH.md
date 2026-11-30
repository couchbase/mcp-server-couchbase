# Cluster authentication in the Couchbase MCP Server

There are two authentication hops, and they are independent:

```
MCP client ──JWT1──► MCP server ──credential──► Couchbase cluster
           OAuth: which tools              this document: which identity
```

[OAUTH.md](OAUTH.md) covers the first hop — which client may call which tool.
This document covers the second: how the server authenticates **to the
cluster**.

Three modes are supported:

| Mode | Cluster identity | Configured with |
| --- | --- | --- |
| Username / password (default) | One database user | `CB_USERNAME` / `CB_PASSWORD` |
| mTLS | The client certificate's user | `CB_CLIENT_CERT_PATH` / `CB_CLIENT_KEY_PATH` |
| **JWT, client credentials** | One IdP-managed application identity | `CB_MCP_CLUSTER_JWT_*` |

JWT mode removes the long-lived cluster password from the deployment: the
server fetches a short-lived, cluster-audienced token from your authorization
server and renews it as it expires. The identity is managed — and revoked —
in the IdP.

> **This is one application identity, not per-user identity.** Every cluster
> operation is attributed to the configured client, whichever end user caused
> it. Per-user identity requires RFC 8693 token exchange of an incoming user
> token and is not implemented here.

---

## Requirements

- Couchbase Server with JWT authentication enabled and an issuer configured
  for your IdP (`/settings/jwt`). Enterprise Edition only.
- `couchbase` Python SDK 4.6.0 or later, for `JwtAuthenticator` and
  `Cluster.set_authenticator`. Enforced by the dependency floor.
- An authorization server supporting the `client_credentials` grant with
  `client_secret_post` client authentication, able to mint a token audienced
  for the cluster.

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
export CB_CONNECTION_STRING=couchbase://localhost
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

The cache is per process. A `--workers N` deployment holds N independent
caches and makes N token requests per renewal interval.

---

## Cluster-side configuration

The cluster decides what the identity may do; the MCP server performs no
mapping of its own. With JIT provisioning off, the token's `sub` must resolve
to a pre-created external user. With JIT on, the cluster maps the token's
`groups` / `roles` claims to cluster roles.

A client-credentials `sub` is often unergonomic as a username (Auth0, for
example, issues `<client_id>@clients`). Use the issuer's identity-mapping
rules to map it to a sensible database user rather than creating a user with
that literal name.

---

## Troubleshooting

| Symptom | Likely cause |
| --- | --- |
| `Incomplete cluster JWT configuration` at startup | One of the four required settings is missing. |
| `Cluster JWT settings cannot be combined with static cluster credentials` | `CB_PASSWORD` or a client certificate is still set. |
| `Authorization server returned HTTP 401` | Wrong client id or secret, or the client is not authorised for this audience. |
| `Could not reach the authorization server` | Network path or token URL. |
| Connects, but every operation is denied | The token is valid and the cluster accepted it, but the identity it resolved to has no roles. Check the external user or the JIT mapping. |

Token values, their claims and the client secret are never written to the
operational logs, the diagnostic record, or an error message. The diagnostic
record reports `cluster_jwt_client_secret_configured` as a boolean only.
