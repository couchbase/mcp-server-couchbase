"""
Tools for key-value operations.

This module contains tools for document operations by ID:
- get: Retrieve a document
- upsert: Insert or update a document (creates if not exists, updates if exists)
- insert: Create a document only if it does NOT exist (fails if exists)
- replace: Update a document only if it exists (fails if missing)
- delete: Remove a document
- exists: Check whether a document is present without fetching it
- touch / get and touch: Set a document's expiry, optionally reading it too
"""

import json
import logging
import os
from datetime import timedelta
from typing import Any

import couchbase.subdocument as subdoc
from couchbase.exceptions import CouchbaseException, DocumentNotFoundException
from couchbase.options import (
    GetOptions,
    InsertOptions,
    MutateInOptions,
    RemoveOptions,
    ReplaceOptions,
    UpsertOptions,
)
from couchbase.subdocument import StoreSemantics
from fastmcp import Context

from ...servers.operational.constants import OPERATIONAL_LOGGER_NAMESPACE
from ...utils.operational.cas_utils import add_cas_option
from ...utils.operational.cas_utils import with_cas as add_cas
from ...utils.operational.connection import connect_to_bucket, format_keyspace
from ...utils.operational.context import get_cluster_connection
from ...utils.operational.kv_utils import (
    expiry_info,
    kv_error,
    kv_error_message,
    sdk_kv_options,
)
from ...utils.responses import error_message, tool_error, tool_success

logger = logging.getLogger(f"{OPERATIONAL_LOGGER_NAMESPACE}.tools.kv")

# Store semantics accepted by mutate_subdocument, mapped to the SDK enum.
# Exposed as strings because MCP tool parameters are JSON-typed and
# LLM-generated; the mapping doubles as input validation.
STORE_SEMANTICS: dict[str, StoreSemantics] = {
    "REPLACE": StoreSemantics.REPLACE,
    "UPSERT": StoreSemantics.UPSERT,
    "INSERT": StoreSemantics.INSERT,
}


#: Upper bound on a single batch read. Enforced before the cluster is touched.
#: Lower than the cap on batch writes on purpose: on a write the agent already
#: holds the documents, while on a read they come back into its context and stay
#: there. Worth stating plainly in review: SQL++ `USE KEYS` carries no equivalent
#: cap on keys accepted or bytes returned, so if result size is the concern, the
#: bounded option is this one.
MAX_BULK_READ_DOCS = 50

#: Default bound on the combined size of the documents one batch read returns,
#: measured as the JSON text of the returned documents. 64 KiB is on the order of
#: 16,000 tokens at a rough four bytes per token: enough for a useful batch of
#: ordinary documents, small enough that one call cannot consume a context window.
DEFAULT_BULK_READ_BYTES = 64 * 1024

#: The most a deployment can raise the bound to. A deployment may lower the bound
#: freely and may raise it up to here, never past it.
MAX_BULK_READ_BYTES_CEILING = 128 * 1024

#: Environment variable a deployment sets to change the bound.
BULK_READ_BYTES_ENV_VAR = "CB_MCP_BULK_READ_MAX_BYTES"


def bulk_read_byte_limit() -> int:
    """The byte bound in force: the default, or the deployment's value clamped.

    A value that is not a positive integer is ignored rather than trusted, and a
    value above the ceiling is held at the ceiling, so a misconfiguration cannot
    turn the guardrail off.
    """
    raw = os.environ.get(BULK_READ_BYTES_ENV_VAR)
    if raw is None:
        return DEFAULT_BULK_READ_BYTES
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_BULK_READ_BYTES
    if value < 1:
        return DEFAULT_BULK_READ_BYTES
    return min(value, MAX_BULK_READ_BYTES_CEILING)


def _check_read_batch(
    *, single: Any, batch: Any, keyspace: str
) -> dict[str, Any] | None:
    """Validate the single/batch choice. Returns an error envelope, or None.

    The two modes are mutually exclusive on purpose. A caller that supplied both
    has not decided what it is asking for, and silently preferring one hides
    that rather than surfacing it.
    """
    if batch is None:
        if single is None:
            return tool_error(
                "Provide either document_id for one document, or document_ids "
                "for several. Neither was given.",
                keyspace=keyspace,
            )
        return None

    if single is not None:
        return tool_error(
            "Provide either document_id or document_ids, not both.",
            keyspace=keyspace,
        )

    if not batch:
        return tool_error("document_ids is empty. Nothing to read.", keyspace=keyspace)

    if len(batch) > MAX_BULK_READ_DOCS:
        return tool_error(
            f"document_ids holds {len(batch)} entries, which is more than the "
            f"limit of {MAX_BULK_READ_DOCS}. Nothing was read. Ask for fewer "
            "documents, or narrow the set first.",
            keyspace=keyspace,
            requested=len(batch),
            limit=MAX_BULK_READ_DOCS,
        )
    return None


def _shape_multi_get(
    result: Any, requested_ids: list[str], max_bytes: int | None = None
) -> dict[str, Any]:
    """Turn an SDK multi-get into a complete account of what was asked for.

    Every requested id lands in exactly one of ``documents``, ``errors``,
    ``oversize`` and ``not_returned``. That is the difference from the SQL++
    alternative, and it is the point of the shape: ``SELECT * ... USE KEYS``
    simply produces no row for a key that is absent, so the caller has to diff
    what it asked for against what came back, and still cannot tell "absent"
    from "I mistyped it".

    A document the SDK reports neither way is recorded as an error rather than
    quietly dropped, for the same reason: a missing outcome is not an answer.

    The combined size of the returned documents is bounded by ``max_bytes``.
    Documents are added in request order. Truncation is never silent:

    * a document that is larger than the whole bound is never cut. It goes in
      ``oversize`` with its size, to be read on its own with ``document_id``;
    * once the next document would take the total past the bound, it and every
      later document that was read successfully go in ``not_returned``, in
      request order, so the caller can ask for exactly those next;
    * ``truncated`` and ``bytes_returned`` say whether and how much.
    """
    if max_bytes is None:
        max_bytes = bulk_read_byte_limit()
    exceptions = dict(getattr(result, "exceptions", None) or {})
    results = getattr(result, "results", None) or {}

    documents: dict[str, Any] = {}
    errors: dict[str, str] = {}
    oversize: dict[str, int] = {}
    not_returned: list[str] = []
    used_bytes = 0

    for doc_id in requested_ids:
        if doc_id in exceptions:
            exc = exceptions[doc_id]
            # Through the shared formatter, so up to 50 failures cannot inflate
            # one response past the cap every other tool error observes.
            errors[doc_id] = error_message(
                f"{type(exc).__name__}: {error_message(exc)}".strip(": ")
            )
            continue
        if doc_id in results:
            try:
                content = results[doc_id].content_as[dict]
                size = len(json.dumps(content).encode("utf-8"))
            except Exception as e:
                errors[doc_id] = error_message(
                    "The document was returned but could not be read as JSON: "
                    f"{type(e).__name__}: {error_message(e)}".strip(": ")
                )
                continue
            if size > max_bytes:
                oversize[doc_id] = size
                continue
            if not_returned or used_bytes + size > max_bytes:
                not_returned.append(doc_id)
                continue
            used_bytes += size
            documents[doc_id] = content
            continue
        errors[doc_id] = (
            "The server returned no outcome for this document. It was not read; "
            "this does not establish that it is absent."
        )

    fields: dict[str, Any] = {
        "documents": documents,
        "errors": errors,
        "oversize": oversize,
        "not_returned": not_returned,
        "truncated": bool(not_returned),
        "bytes_returned": used_bytes,
        "limit_bytes": max_bytes,
    }
    if oversize:
        fields["oversize_guidance"] = (
            f"Each document in oversize is larger than the {max_bytes} byte limit "
            "and was not returned. Read it on its own with document_id."
        )
    if not_returned:
        fields["not_returned_guidance"] = (
            "The result reached the byte limit. Call again with document_ids "
            "set to not_returned to get the rest."
        )
    return tool_success(**fields)


def get_document_by_id(
    ctx: Context,
    bucket_name: str,
    scope_name: str,
    collection_name: str,
    document_id: str | None = None,
    document_ids: list[str] | None = None,
    with_expiry: bool = False,
    with_cas: bool = False,
) -> dict[str, Any]:
    """Get a document by its ID from the specified scope and collection.

    Pass EITHER document_id for one document, OR document_ids for up to 50
    documents in a single call. The returned documents together are limited to
    64 KiB, so a call cannot flood your context. Prefer the batch form whenever
    you need several documents: it costs one tool call instead of one per
    document, and the result says explicitly what happened to each one.

    Single form returns the document, and raises if it is not found.
    Batch form returns {"success": True, "documents": {id: content},
    "errors": {id: reason}, "oversize": {id: bytes}, "not_returned": [ids],
    "truncated": bool, "bytes_returned": int, "limit_bytes": int}, where every
    requested ID appears in exactly one of documents, errors, oversize and
    not_returned, and it never raises for an individual document. If truncated
    is true, call again with document_ids set to not_returned. A document listed
    in oversize is larger than the whole limit: read it alone with document_id.

    with_expiry and with_cas apply to the single form only; combining either with
    document_ids is rejected.

    with_expiry: leave False (the default) for a plain read, which returns the
    document itself. Set it to True to also learn when the document expires: the
    return value becomes {"content": <document>, "expiry": <expiry>}, where expiry
    is null if the document never expires, or
    {"expires_at": "<ISO-8601 UTC time>", "seconds_remaining": <int>}. Use it
    before deciding whether to extend a TTL with touch_document_by_id.

    with_cas: leave False (the default) when you do not intend to write this
    document back. Set it to True when you do: the return value then also carries
    "cas": "<revision>" (a decimal string), and passing that "cas" to
    replace_document_by_id or delete_document_by_id makes the write fail if
    anything changed in between, instead of silently discarding the other change.
    Combined with with_expiry the return value is
    {"content": ..., "expiry": ..., "cas": ...}; with only with_cas it is
    {"content": ..., "cas": ...}."""

    keyspace = format_keyspace(bucket_name, scope_name, collection_name)
    invalid = _check_read_batch(
        single=document_id, batch=document_ids, keyspace=keyspace
    )
    if invalid is not None:
        return invalid
    if document_ids is not None and (with_expiry or with_cas):
        return tool_error(
            "with_expiry and with_cas apply to a single document_id; they cannot "
            "be combined with document_ids."
        )

    cluster = get_cluster_connection(ctx)
    bucket = connect_to_bucket(cluster, bucket_name)
    try:
        collection = bucket.scope(scope_name).collection(collection_name)

        if document_ids is not None:
            # Deduplicated, order preserved. Asking twice is one read, and
            # reporting the repeat separately would describe the caller's
            # typing rather than the collection.
            unique_ids = list(dict.fromkeys(document_ids))
            logger.debug(f"Getting {len(unique_ids)} document(s) from {keyspace}")
            result = collection.get_multi(unique_ids, return_exceptions=True)
            shaped = _shape_multi_get(result, unique_ids)
            logger.info(
                f"Read batch from {keyspace}: "
                f"{len(shaped['documents'])} returned, {len(shaped['errors'])} errors, "
                f"{len(shaped['oversize'])} oversize, "
                f"{len(shaped['not_returned'])} not returned"
            )
            return shaped

        if not with_expiry:
            result = collection.get(document_id)
            logger.info(f"Retrieved document from {keyspace}")
            if not with_cas:
                return result.content_as[dict]
            # Decimal string: CAS is unsigned 64-bit and would not survive a
            # JSON number round-trip intact above 2**53.
            return {"content": result.content_as[dict], "cas": str(result.cas)}
        result = collection.get(document_id, GetOptions(with_expiry=True))
        logger.info(f"Retrieved document and expiry from {keyspace}")
        response = {
            "content": result.content_as[dict],
            "expiry": expiry_info(result.expiry_time),
        }
        return add_cas(response, result) if with_cas else response
    except Exception as e:
        logger.error(f"Error getting document from {keyspace}: {e}", exc_info=True)
        if isinstance(e, CouchbaseException):
            # str() of an SDK error embeds node/client addresses and the SDK
            # build path; raise only the exception name and message (DA-2573).
            raise RuntimeError(kv_error_message(e)) from e
        raise


def upsert_document_by_id(
    ctx: Context,
    bucket_name: str,
    scope_name: str,
    collection_name: str,
    document_id: str,
    document_content: dict[str, Any],
    durability: str | None = None,
    expiry_seconds: int | None = None,
    preserve_expiry: bool = False,
) -> dict[str, Any]:
    """Insert or update a document by its ID.

    IMPORTANT: Only use this tool when the user explicitly requests an 'upsert' operation
    or explicitly states they want to 'insert or update' a document.

    DO NOT use this as a fallback when insert_document_by_id or replace_document_by_id fails.

    durability: how durable the write must be before the tool reports success:
    "NONE" acknowledges from the active node's memory only, "MAJORITY" waits
    for a majority of replicas to hold it in memory,
    "MAJORITY_AND_PERSIST_TO_ACTIVE" adds a write to disk on the active node,
    and "PERSIST_TO_MAJORITY" waits for a disk write on a majority of nodes.
    Stronger levels cost latency and FAIL outright if the cluster has too few
    replicas to satisfy them. Omit this parameter for the cluster's own
    default; passing "NONE" explicitly requests no durability.

    expiry_seconds: time-to-live in seconds, after which the document is
    deleted automatically. 0 means no expiry. IMPORTANT: this is a
    full-document write, which resets the document's expiry either way -
    omitting this parameter clears any TTL the document already had, it does
    not preserve it. Pass the intended TTL on every write to a document that
    should keep expiring.

    preserve_expiry: if True, keeps the document's existing TTL through this
    write instead of clearing it. Use it to update content without disturbing
    an expiry set earlier. Cannot be combined with expiry_seconds (the call is
    rejected with code invalid_expiry).

    Returns {"success": True, "cas": "<token>"} on success (cas is the document's new
    revision as a decimal string, when the server returns one), or
    {"success": False, "error": "...", "code": "..."} on
    failure with the reason (e.g. permission denied, network error, invalid content,
    durability not satisfiable by this cluster)."""
    keyspace = format_keyspace(bucket_name, scope_name, collection_name)
    try:
        options = sdk_kv_options(
            UpsertOptions, durability, expiry_seconds, preserve_expiry
        )
    except ValueError as e:
        logger.warning(f"Invalid upsert options for {keyspace}: {e}")
        return kv_error(e)

    cluster = get_cluster_connection(ctx)
    bucket = connect_to_bucket(cluster, bucket_name)
    try:
        logger.debug(f"Upserting document in {keyspace}")
        collection = bucket.scope(scope_name).collection(collection_name)
        if options is None:
            result = collection.upsert(document_id, document_content)
        else:
            result = collection.upsert(document_id, document_content, options)
        logger.info(f"Successfully upserted document in {keyspace}")
        return add_cas(tool_success(), result)
    except Exception as e:
        logger.error(f"Error upserting document in {keyspace}: {e}", exc_info=True)
        return kv_error(e)


def delete_document_by_id(
    ctx: Context,
    bucket_name: str,
    scope_name: str,
    collection_name: str,
    document_id: str,
    durability: str | None = None,
    cas: str | None = None,
) -> dict[str, Any]:
    """Delete a document by its ID.

    durability: how durable the write must be before the tool reports success:
    "NONE" acknowledges from the active node's memory only, "MAJORITY" waits
    for a majority of replicas to hold it in memory,
    "MAJORITY_AND_PERSIST_TO_ACTIVE" adds a write to disk on the active node,
    and "PERSIST_TO_MAJORITY" waits for a disk write on a majority of nodes.
    Stronger levels cost latency and FAIL outright if the cluster has too few
    replicas to satisfy them. Omit this parameter for the cluster's own
    default; passing "NONE" explicitly requests no durability.

    cas: the exact document revision this operation is allowed to act on, as
    the decimal string returned by get_document_by_id(with_cas=True). If the
    document has changed since that read, the operation FAILS with code
    "cas_mismatch" instead of overwriting the newer revision. Use this for any
    read-modify-write: read with with_cas=True, decide what to change, then write
    back with the cas you were given. Omit it to act unconditionally. If it
    fails with "cas_mismatch", re-read the document, recompute the change and
    retry with the new cas - do not retry with the same cas or fall back to an
    unconditional write.
    Use cas whenever the decision to delete was based on document content you read
    earlier.

    Returns {"success": True, "cas": "<token>"} on success (cas is the document's new
    revision as a decimal string, when the server returns one), or
    {"success": False, "error": "...", "code": "..."} on
    failure with the reason (e.g. document not found, permission denied, network error,
    durability not satisfiable by this cluster, or code "cas_mismatch" when the
    document changed since the cas you supplied)."""
    keyspace = format_keyspace(bucket_name, scope_name, collection_name)
    try:
        options = add_cas_option(
            sdk_kv_options(RemoveOptions, durability), RemoveOptions, cas
        )
    except ValueError as e:
        logger.warning(f"Invalid delete options for {keyspace}: {e}")
        return kv_error(e)

    cluster = get_cluster_connection(ctx)
    bucket = connect_to_bucket(cluster, bucket_name)
    try:
        logger.debug(f"Deleting document from {keyspace}")
        collection = bucket.scope(scope_name).collection(collection_name)
        if options is None:
            result = collection.remove(document_id)
        else:
            result = collection.remove(document_id, options)
        logger.info(f"Successfully deleted document from {keyspace}")
        return add_cas(tool_success(), result)
    except Exception as e:
        logger.error(f"Error deleting document from {keyspace}: {e}", exc_info=True)
        return kv_error(e)


INVALID_EXPIRY_CODE = "invalid_expiry"


def _expiry_timedelta(expiry_seconds: int) -> timedelta:
    """Validate an expiry and convert it to the timedelta the SDK expects.

    Raises ValueError for a negative value so the calling tool can report an
    actionable message rather than handing an invalid expiry to the SDK.
    """
    if expiry_seconds < 0:
        raise ValueError(
            f"expiry_seconds must be zero or positive; got {expiry_seconds}"
        )
    # Couchbase treats an expiry of 0 as "no expiry", which is also how the SDK
    # interprets a zero timedelta, so 0 clears an existing TTL.
    return timedelta(seconds=expiry_seconds)


def _cas_string(result: Any) -> str | None:
    """Return an SDK result's CAS as a decimal string, or None when it has none.

    CAS is an unsigned 64-bit value. Above 2**53 a JSON number round trip alters
    it, so it is returned as a decimal string. A CAS of 0 means the server
    supplied none (for example, exists() on a missing document), and it is
    reported as None so callers leave the key out rather than emit a meaningless 0.
    """
    cas = getattr(result, "cas", 0)
    return str(cas) if cas else None


def document_exists_by_id(
    ctx: Context,
    bucket_name: str,
    scope_name: str,
    collection_name: str,
    document_id: str,
) -> dict[str, Any]:
    """Check whether a document exists, without fetching its content.

    Use this instead of get_document_by_id when you only need to know whether a
    key is present. It does not transfer the document body, and a missing
    document is a normal answer rather than an error, so it is the right tool
    for "does this record already exist" checks before an insert.

    Returns {"exists": true, "cas": "<token>"} when the document exists, or
    {"exists": false} when it does not. "cas" is the document's current CAS as a
    decimal string and is only present when the document exists; it is the
    same value get_document_by_id would report, so it can guard a later write. On
    a connection or server failure, returns {"success": false, "error": "..."}
    instead: a false "exists" always means the server answered and the document
    is absent, never that the call failed.
    """
    keyspace = format_keyspace(bucket_name, scope_name, collection_name)
    cluster = get_cluster_connection(ctx)
    bucket = connect_to_bucket(cluster, bucket_name)
    try:
        logger.debug(f"Checking existence of document in {keyspace}")
        collection = bucket.scope(scope_name).collection(collection_name)
        result = collection.exists(document_id)
        logger.info(f"Checked existence of document in {keyspace}")
        response: dict[str, Any] = {"exists": bool(result.exists)}
        # The server can return the old CAS for an expired or deleted document,
        # so a CAS is only reported when the document is actually present.
        cas = _cas_string(result) if result.exists else None
        if cas is not None:
            response["cas"] = cas
        return response
    except Exception as e:
        logger.error(
            f"Error checking document existence in {keyspace}: {e}", exc_info=True
        )
        return tool_error(kv_error_message(e))


def touch_document_by_id(
    ctx: Context,
    bucket_name: str,
    scope_name: str,
    collection_name: str,
    document_id: str,
    expiry_seconds: int,
) -> dict[str, Any]:
    """Set or clear a document's expiry (TTL) without rewriting its content.

    expiry_seconds: seconds from now until the document expires and is removed
    by the server. Must be zero or positive. 0 clears an existing expiry so the
    document is kept indefinitely.

    Use this to extend the life of a document an agent is still working with, or
    to schedule cleanup of working state without having to write the document
    again. A full-document write is the alternative, and it costs a round trip
    carrying the whole body.

    Expiry is applied lazily: an expired document may still occupy storage until
    the server reclaims it, but it stops being readable.

    Returns {"success": True, "cas": "<token>"} on success. "cas" is the
    document's new CAS as a decimal string (touching changes the revision) and is
    only present when the server returns one. On failure returns
    {"success": False, "error": "..."} with the reason (e.g. document not found,
    permission denied). A negative expiry_seconds also carries
    "code": "invalid_expiry", so the caller knows to fix the argument and not retry.
    """
    keyspace = format_keyspace(bucket_name, scope_name, collection_name)

    try:
        expiry = _expiry_timedelta(expiry_seconds)
    except ValueError as e:
        logger.warning(f"Error touching document in {keyspace}: {e}")
        return tool_error(e, code=INVALID_EXPIRY_CODE)

    cluster = get_cluster_connection(ctx)
    bucket = connect_to_bucket(cluster, bucket_name)
    try:
        logger.debug(f"Touching document in {keyspace}")
        collection = bucket.scope(scope_name).collection(collection_name)
        result = collection.touch(document_id, expiry)
        logger.info(f"Successfully touched document in {keyspace}")
        response = tool_success()
        cas = _cas_string(result)
        if cas is not None:
            response["cas"] = cas
        return response
    except DocumentNotFoundException as e:
        logger.warning(f"Document not found in {keyspace}: {e}")
        return tool_error(kv_error_message(e))
    except Exception as e:
        logger.error(f"Error touching document in {keyspace}: {e}", exc_info=True)
        return tool_error(kv_error_message(e))


def get_and_touch_document_by_id(
    ctx: Context,
    bucket_name: str,
    scope_name: str,
    collection_name: str,
    document_id: str,
    expiry_seconds: int,
) -> dict[str, Any]:
    """Get a document and set its expiry (TTL) in a single round trip.

    expiry_seconds: seconds from now until the document expires and is removed
    by the server. Must be zero or positive. 0 clears an existing expiry.

    This is get_document_by_id and touch_document_by_id combined. Prefer it when
    reading a document is itself the reason to keep it alive a while longer, for
    example a cached result or a lease an agent is still using, because doing the
    two separately leaves a window in which the document can expire between them.

    Returns {"content": <document>, "cas": "<token>"}. "cas" is the document's
    CAS as a decimal string and is only present when the server returns one. On
    failure returns {"success": false, "error": "..."} with the reason (e.g.
    document not found, permission denied). A negative expiry_seconds also carries
    "code": "invalid_expiry", so the caller knows to fix the argument and not retry.
    """
    keyspace = format_keyspace(bucket_name, scope_name, collection_name)

    try:
        expiry = _expiry_timedelta(expiry_seconds)
    except ValueError as e:
        logger.warning(f"Error getting and touching document in {keyspace}: {e}")
        return tool_error(e, code=INVALID_EXPIRY_CODE)

    cluster = get_cluster_connection(ctx)
    bucket = connect_to_bucket(cluster, bucket_name)
    try:
        logger.debug(f"Getting and touching document in {keyspace}")
        collection = bucket.scope(scope_name).collection(collection_name)
        result = collection.get_and_touch(document_id, expiry)
        logger.info(f"Retrieved and touched document in {keyspace}")
        response = {"content": result.content_as[dict]}
        cas = _cas_string(result)
        if cas is not None:
            response["cas"] = cas
        return response
    except DocumentNotFoundException as e:
        logger.warning(f"Document not found in {keyspace}: {e}")
        return tool_error(kv_error_message(e))
    except Exception as e:
        logger.error(
            f"Error getting and touching document in {keyspace}: {e}", exc_info=True
        )
        return tool_error(kv_error_message(e))


def insert_document_by_id(
    ctx: Context,
    bucket_name: str,
    scope_name: str,
    collection_name: str,
    document_id: str,
    document_content: dict[str, Any],
    durability: str | None = None,
    expiry_seconds: int | None = None,
) -> dict[str, Any]:
    """Insert a new document by its ID. This operation will FAIL if the document already exists.

    IMPORTANT: If this operation fails, DO NOT automatically try replace or upsert.
    Report the failure to the user. They can choose to 'replace' or 'upsert' if desired.

    durability: how durable the write must be before the tool reports success:
    "NONE" acknowledges from the active node's memory only, "MAJORITY" waits
    for a majority of replicas to hold it in memory,
    "MAJORITY_AND_PERSIST_TO_ACTIVE" adds a write to disk on the active node,
    and "PERSIST_TO_MAJORITY" waits for a disk write on a majority of nodes.
    Stronger levels cost latency and FAIL outright if the cluster has too few
    replicas to satisfy them. Omit this parameter for the cluster's own
    default; passing "NONE" explicitly requests no durability.

    expiry_seconds: time-to-live in seconds, after which the document is
    deleted automatically. 0 means no expiry.

    Returns {"success": True, "cas": "<token>"} on success (cas is the document's new
    revision as a decimal string, when the server returns one), or
    {"success": False, "error": "...", "code": "..."} on
    failure with the reason (e.g. document already exists, permission denied, network
    error, durability not satisfiable by this cluster)."""
    keyspace = format_keyspace(bucket_name, scope_name, collection_name)
    try:
        options = sdk_kv_options(InsertOptions, durability, expiry_seconds)
    except ValueError as e:
        logger.warning(f"Invalid insert options for {keyspace}: {e}")
        return kv_error(e)

    cluster = get_cluster_connection(ctx)
    bucket = connect_to_bucket(cluster, bucket_name)
    try:
        logger.debug(f"Inserting document in {keyspace}")
        collection = bucket.scope(scope_name).collection(collection_name)
        if options is None:
            result = collection.insert(document_id, document_content)
        else:
            result = collection.insert(document_id, document_content, options)
        logger.info(f"Successfully inserted document in {keyspace}")
        return add_cas(tool_success(), result)
    except Exception as e:
        logger.error(f"Error inserting document in {keyspace}: {e}", exc_info=True)
        return kv_error(e)


def replace_document_by_id(
    ctx: Context,
    bucket_name: str,
    scope_name: str,
    collection_name: str,
    document_id: str,
    document_content: dict[str, Any],
    durability: str | None = None,
    expiry_seconds: int | None = None,
    preserve_expiry: bool = False,
    cas: str | None = None,
) -> dict[str, Any]:
    """Replace an existing document by its ID. This operation will FAIL if the document does not exist.

    IMPORTANT: If this operation fails, DO NOT automatically try insert or upsert.
    Report the failure to the user. They can choose to 'insert' or 'upsert' if desired.

    durability: how durable the write must be before the tool reports success:
    "NONE" acknowledges from the active node's memory only, "MAJORITY" waits
    for a majority of replicas to hold it in memory,
    "MAJORITY_AND_PERSIST_TO_ACTIVE" adds a write to disk on the active node,
    and "PERSIST_TO_MAJORITY" waits for a disk write on a majority of nodes.
    Stronger levels cost latency and FAIL outright if the cluster has too few
    replicas to satisfy them. Omit this parameter for the cluster's own
    default; passing "NONE" explicitly requests no durability.

    expiry_seconds: time-to-live in seconds, after which the document is
    deleted automatically. 0 means no expiry. IMPORTANT: this is a
    full-document write, which resets the document's expiry either way -
    omitting this parameter clears any TTL the document already had, it does
    not preserve it. Pass the intended TTL on every write to a document that
    should keep expiring.

    preserve_expiry: if True, keeps the document's existing TTL through this
    write instead of clearing it. Use it to update content without disturbing
    an expiry set earlier. Cannot be combined with expiry_seconds (the call is
    rejected with code invalid_expiry).

    cas: the exact document revision this operation is allowed to act on, as
    the decimal string returned by get_document_by_id(with_cas=True). If the
    document has changed since that read, the operation FAILS with code
    "cas_mismatch" instead of overwriting the newer revision. Use this for any
    read-modify-write: read with with_cas=True, decide what to change, then write
    back with the cas you were given. Omit it to act unconditionally. If it
    fails with "cas_mismatch", re-read the document, recompute the change and
    retry with the new cas - do not retry with the same cas or fall back to an
    unconditional write.

    Returns {"success": True, "cas": "<token>"} on success (cas is the document's new
    revision as a decimal string, when the server returns one), or
    {"success": False, "error": "...", "code": "..."} on
    failure with the reason (e.g. document does not exist, permission denied, network
    error, durability not satisfiable by this cluster, or code "cas_mismatch" when the
    document changed since the cas you supplied)."""
    keyspace = format_keyspace(bucket_name, scope_name, collection_name)
    try:
        options = add_cas_option(
            sdk_kv_options(ReplaceOptions, durability, expiry_seconds, preserve_expiry),
            ReplaceOptions,
            cas,
        )
    except ValueError as e:
        logger.warning(f"Invalid replace options for {keyspace}: {e}")
        return kv_error(e)

    cluster = get_cluster_connection(ctx)
    bucket = connect_to_bucket(cluster, bucket_name)
    try:
        logger.debug(f"Replacing document in {keyspace}")
        collection = bucket.scope(scope_name).collection(collection_name)
        if options is None:
            result = collection.replace(document_id, document_content)
        else:
            result = collection.replace(document_id, document_content, options)
        logger.info(f"Successfully replaced document in {keyspace}")
        return add_cas(tool_success(), result)
    except Exception as e:
        logger.error(f"Error replacing document in {keyspace}: {e}", exc_info=True)
        return kv_error(e)


def _lookup_expiry(result: Any, index: int) -> dict[str, Any] | None:
    """Read the expiry that lookup_subdocument appended at ``index``."""
    try:
        return expiry_info(result.content_as[int](index))
    except CouchbaseException as e:
        return {"error": kv_error_message(e)}


def lookup_subdocument(
    ctx: Context,
    bucket_name: str,
    scope_name: str,
    collection_name: str,
    document_id: str,
    get_paths: list[str] | None = None,
    exists_paths: list[str] | None = None,
    count_paths: list[str] | None = None,
    with_expiry: bool = False,
    with_cas: bool = False,
) -> dict[str, Any]:
    """Look up parts of a document without fetching the whole thing, using Couchbase
    sub-document operations. Use this instead of get_document_by_id when you only need
    a few fields, a presence check, or the size of an array/object inside a document —
    AND you already know the exact field path(s) to look up (e.g. from a prior
    get_document_by_id call on this same document, from the user explicitly naming the
    field, or from a known/confirmed schema for this collection).

    IMPORTANT: Do NOT guess field paths. If you don't already know the document's exact
    field names/structure, call get_document_by_id first (or instead) — a guessed path
    that doesn't exist returns a per-path error here rather than the real data, and
    reporting "not found" for a wrong guess is worse than just fetching the whole
    document and reading the right field.

    with_expiry: leave False (the default) for the usual response. Set it to True
    to also learn when the document expires: the response then also carries
    "expiry", null if the document never expires, or
    {"expires_at": "<ISO-8601 UTC time>", "seconds_remaining": <int>}. It is read
    in the same round trip and counts as one more sub-document operation toward
    the server's per-call limit.

    with_cas: leave False (the default) for the usual response. Set it to True
    when you intend to write this document back: the response then also carries
    "cas": "<revision>", which you can pass to mutate_subdocument,
    replace_document_by_id or delete_document_by_id so the write fails with code
    "cas_mismatch" if anything changed in between.

    Provide one or more of the following. Each is a list of sub-document paths using
    Couchbase's dot/bracket path syntax (e.g. "address.city", "tags[0]", "tags[-1]" for
    the last array element):
    - get_paths: fetch the VALUE at each path.
    - exists_paths: check whether each path exists, without fetching its value (cheaper
      than get_paths — no payload transfer — when you only need a yes/no answer).
    - count_paths: get the number of elements in the array or object at each path (fails
      per-path if the path isn't an array/object).

    At least one of get_paths, exists_paths, or count_paths must be provided. As a rule of
    thumb, keep the combined number of paths across all three to 16 or fewer — Couchbase
    limits subdocument operations per call, though the exact limit is server-side and may
    change. If the server rejects the call (too many paths, or another constraint like path
    length or nesting depth), the whole call fails with {"error": "..."}.

    A path that doesn't exist (or otherwise fails, e.g. count on a non-array/object) does
    NOT fail the whole call — it is reported individually as {"error": ...} in the
    returned dict so the other requested paths can still be resolved.

    Returns a dict with a key for each category that was requested (only requested
    categories are included):
    {
        "get": {"<path>": {"value": <value>} | {"error": "..."}},
        "exists": {"<path>": {"value": true | false} | {"error": "..."}},
        "count": {"<path>": {"value": <count>} | {"error": "..."}},
    }
    On a connection/lookup failure, or an invalid request (no paths / too many paths),
    returns {"error": "<message>"} instead.
    """
    get_paths = get_paths or []
    exists_paths = exists_paths or []
    count_paths = count_paths or []

    specs: list[Any] = []
    spec_meta: list[tuple[str, str]] = []
    for path in get_paths:
        specs.append(subdoc.get(path))
        spec_meta.append(("get", path))
    for path in exists_paths:
        specs.append(subdoc.exists(path))
        spec_meta.append(("exists", path))
    for path in count_paths:
        specs.append(subdoc.count(path))
        spec_meta.append(("count", path))

    keyspace = format_keyspace(bucket_name, scope_name, collection_name)

    if not specs:
        error = (
            "At least one of get_paths, exists_paths, or count_paths must be provided"
        )
        logger.error(f"Error performing sub-document lookup in {keyspace}: {error}")
        return {"error": error}

    expiry_index = len(specs)
    if with_expiry:
        # The expiry lives in the $document virtual xattr (epoch seconds, 0 for
        # none), read alongside the requested paths in the same round trip.
        specs.append(subdoc.get("$document.exptime", xattr=True))

    cluster = get_cluster_connection(ctx)
    bucket = connect_to_bucket(cluster, bucket_name)

    try:
        logger.debug(f"Performing sub-document lookup in {keyspace}")
        collection = bucket.scope(scope_name).collection(collection_name)
        result = collection.lookup_in(document_id, specs)
    except Exception as e:
        logger.error(
            f"Error performing sub-document lookup in {keyspace}: {e}", exc_info=True
        )
        return {"error": kv_error_message(e)}

    response: dict[str, Any] = {}
    for index, (op, path) in enumerate(spec_meta):
        bucket_for_op = response.setdefault(op, {})
        try:
            if op == "exists":
                bucket_for_op[path] = {"value": result.exists(index)}
            else:
                # Identity transform: return the raw value at the path as whatever
                # JSON type it is (get), or the element count (count).
                bucket_for_op[path] = {"value": result.content_as[lambda v: v](index)}
        except CouchbaseException as e:
            bucket_for_op[path] = {"error": kv_error_message(e)}

    if with_expiry:
        response["expiry"] = _lookup_expiry(result, expiry_index)
    if with_cas:
        add_cas(response, result)

    logger.info(f"Successfully performed sub-document lookup in {keyspace}")
    return response


def _mutate_in_response(
    result: Any,
    spec_meta: list[tuple[str, str]],
    keyspace: str,
) -> dict[str, Any]:
    """Build the per-category path -> outcome mapping for a committed mutate_in.

    Extracted from mutate_subdocument unchanged. Adding the store_semantics
    parameter pushed that function past the project's configured branch and
    statement limits; lifting this block out is what brings it back under them.
    """
    response: dict[str, Any] = {}
    for index, (op, path) in enumerate(spec_meta):
        bucket_for_op = response.setdefault(op, {})
        if op != "counter":
            bucket_for_op[path] = {"success": True}
            continue

        # The installed SDK constructs MutateInResult without a transcoder
        # (unlike LookupInResult), which makes content_as always raise for
        # mutate_in results — fall back to decoding the raw field value.
        new_value = None
        for read_new_value in (
            lambda index=index: result.content_as[int](index),
            lambda index=index: int(
                json.loads(result._orig.raw_result["fields"][index]["value"])
            ),
        ):
            try:
                new_value = read_new_value()
                break
            except Exception:  # noqa: S112 (expected fallback attempt, not a swallowed bug)
                continue

        if new_value is None:
            logger.warning(
                f"Counter mutation at '{path}' in {keyspace} committed but "
                "its new value could not be read from the SDK result."
            )
            bucket_for_op[path] = {"success": True}
            continue
        bucket_for_op[path] = {"success": True, "value": new_value}

    return response


def _mutation_options(
    durability: str | None,
    expiry_seconds: int | None,
    preserve_expiry: bool,
    cas: str | None,
    store_semantics: str | None,
) -> MutateInOptions | None:
    """Build MutateInOptions for a sub-document mutation, or None if nothing is set.

    Returning None when no option is requested keeps the call path identical to
    the one used before these parameters existed, so the default behaviour (fail
    if the document is missing, no revision guard, cluster-default durability) is
    untouched.

    A CAS names the revision of an EXISTING document. store_semantics "INSERT" and
    "UPSERT" may create the document, and the SDK refuses a CAS on such a mutation
    client-side (InvalidArgumentException with no server status), so both
    combinations are rejected here with a clear message before anything reaches the
    cluster. A CAS with the default semantics is allowed.
    """
    semantics = None
    if store_semantics is not None:
        semantics = STORE_SEMANTICS.get(store_semantics)
        if semantics is None:
            raise ValueError(
                f"store_semantics must be one of {sorted(STORE_SEMANTICS)}; "
                f"got {store_semantics!r}"
            )
        if cas is not None and semantics in (
            StoreSemantics.INSERT,
            StoreSemantics.UPSERT,
        ):
            name = "INSERT" if semantics == StoreSemantics.INSERT else "UPSERT"
            raise ValueError(
                f'cas cannot be combined with store_semantics "{name}": the SDK '
                f"rejects a CAS on a mutation that may create the document. Omit "
                f"cas, or omit store_semantics to guard an existing document."
            )
    options = add_cas_option(
        sdk_kv_options(MutateInOptions, durability, expiry_seconds, preserve_expiry),
        MutateInOptions,
        cas,
    )
    if semantics is not None:
        options = options if options is not None else MutateInOptions()
        options["store_semantics"] = semantics
    return options


def mutate_subdocument(
    ctx: Context,
    bucket_name: str,
    scope_name: str,
    collection_name: str,
    document_id: str,
    upsert_specs: list[dict[str, Any]] | None = None,
    insert_specs: list[dict[str, Any]] | None = None,
    replace_specs: list[dict[str, Any]] | None = None,
    remove_paths: list[str] | None = None,
    array_append_specs: list[dict[str, Any]] | None = None,
    array_prepend_specs: list[dict[str, Any]] | None = None,
    array_insert_specs: list[dict[str, Any]] | None = None,
    array_add_unique_specs: list[dict[str, Any]] | None = None,
    counter_specs: list[dict[str, Any]] | None = None,
    create_parents: bool = False,
    durability: str | None = None,
    expiry_seconds: int | None = None,
    preserve_expiry: bool = False,
    cas: str | None = None,
    store_semantics: str | None = None,
) -> dict[str, Any]:
    """Modify parts of a document without rewriting the whole thing, using
    Couchbase sub-document mutation operations. By default the document must already
    exist — either call upsert_document_by_id first, or pass store_semantics="UPSERT"
    to have this call create it.

    Use this instead of upsert_document_by_id/replace_document_by_id when you only need to
    change, add, or remove a few fields — AND you already know the exact field path(s) to
    mutate (e.g. from a prior get_document_by_id or lookup_subdocument call, from the
    user explicitly naming the field, or from a known schema). Do NOT guess field paths.

    IMPORTANT — atomicity: a mutate_in call is all-or-nothing. If ANY requested spec fails
    (e.g. an insert on a path that already exists), the ENTIRE call fails and NONE of the
    mutations are applied — unlike lookup_subdocument, there is no partial success.

    Provide one or more of the following lists. Each path uses Couchbase's dot/bracket path
    syntax (e.g. "address.city", "tags[0]", "tags[-1]" for the last array element):
    - upsert_specs: [{"path": str, "value": <any JSON value>}, ...] — set the value at each
      path, creating the field if it doesn't exist.
    - insert_specs: [{"path": str, "value": <any JSON value>}, ...] — create the field at
      each path; fails if a path already exists.
    - replace_specs: [{"path": str, "value": <any JSON value>}, ...] — set the value at each
      path; fails if a path doesn't already exist.
    - remove_paths: [str, ...] — delete the field at each path; fails if a path doesn't exist.
    - array_append_specs / array_prepend_specs: [{"path": str, "values": [<any JSON value>,
      ...]}, ...] — add one or more values to the end/start of the array at each path.
    - array_insert_specs: [{"path": str, "values": [<any JSON value>, ...]}, ...] — insert
      one or more values at a specific array index; path must point at an index, e.g.
      "tags[2]".
    - array_add_unique_specs: [{"path": str, "value": <scalar: str|int|float|bool>}, ...] —
      add a scalar value to the array at each path only if it isn't already present; fails
      if the value is already in the array.
    - counter_specs: [{"path": str, "delta": int}, ...] — increment (delta >= 0) or
      decrement (delta < 0) the integer at each path by delta, returning the new value. If
      the field doesn't exist yet, it is created (and its parents, if create_parents=True).

    create_parents: if True, missing intermediate path segments are created automatically
    for every category except replace_specs, remove_paths and array_insert_specs, which
    always require the full path (for array_insert, the array itself) to already exist.
    The server doesn't support create_parents on array inserts, so it is ignored for them.
    Note: with store_semantics "UPSERT", when the document is created by this call the
    missing parent paths are created as well, even if create_parents is False.

    durability: how durable the write must be before the tool reports success:
    "NONE", "MAJORITY", "MAJORITY_AND_PERSIST_TO_ACTIVE" or "PERSIST_TO_MAJORITY".
    Stronger levels cost latency and FAIL outright if the cluster has too few
    replicas to satisfy them. Omit it for the cluster's own default. The level
    applies to the whole resulting document revision, not to individual paths.

    expiry_seconds: time-to-live in seconds, after which the document is deleted
    automatically. 0 means no expiry. IMPORTANT: a mutation resets the document's
    expiry either way - omitting this parameter clears any TTL the document already
    had, it does not preserve it. Pass preserve_expiry=True to keep an existing TTL.

    preserve_expiry: if True, keeps the document's existing TTL through this
    mutation instead of clearing it. Use it to change content without disturbing an
    expiry set earlier. Cannot be combined with expiry_seconds.

    cas: the exact document revision this mutation is allowed to act on, as the
    decimal string returned by get_document_by_id(with_cas=True) or
    lookup_subdocument(with_cas=True). If the document changed since that read,
    the whole call FAILS with code "cas_mismatch" and nothing is applied: re-read,
    recompute and retry with the new cas. Omit it to mutate unconditionally.
    cas cannot be combined with store_semantics "INSERT" or "UPSERT" (either may create
    the document, and the SDK refuses a CAS then); that call is rejected before it
    reaches the cluster. To guard an existing document, pass cas and omit store_semantics.

    store_semantics controls what happens when the DOCUMENT does not exist. Note the
    distinction from create_parents: that one is about missing paths INSIDE a document,
    this one is about the document itself.
    - "REPLACE" (the default, and the previous behaviour): fail if the document is missing.
    - "UPSERT": create the document if it is missing (and any missing parent paths of
      the specs), then apply the mutations. This turns
      the common "set this field, creating the record if needed" pattern into one call
      instead of a get, a branch and a write.
    - "INSERT": create the document, failing if it already exists.
    With "UPSERT" or "INSERT" against a document that did not exist, replace_specs and
    remove_paths have nothing to act on and will fail — use upsert_specs instead.

    At least one spec must be provided. As a rule of thumb, keep the combined number of
    specs across all categories to 16 or fewer — Couchbase limits subdocument operations
    per call, though the exact limit is server-side and may change. If the server rejects
    the call, the whole call fails with {"error": "..."} and nothing is mutated.

    Returns a dict with a key for each requested category, mapping path -> {"success": true}
    (or, for counter_specs, {"success": true, "value": <new value>}):
    {
        "upsert": {"<path>": {"success": true}},
        "counter": {"<path>": {"success": true, "value": <new value>}},
        ...
    }
    Also includes "cas": "<token>" (the document's new revision, as a decimal string)
    when the server returns one.
    On a connection/mutation failure, or an invalid request, returns {"error": "<message>"}
    instead, plus "code" when the failure has a stable name (invalid_durability_level,
    invalid_expiry, durability_impossible, sync_write_ambiguous, cas_mismatch); no
    mutations are applied.
    """
    keyspace = format_keyspace(bucket_name, scope_name, collection_name)

    specs: list[Any] = []
    spec_meta: list[tuple[str, str]] = []
    # (category, requested specs, builder) — table-driven so building the flat spec list
    # doesn't require a separate branch per category.
    value_categories: list[tuple[str, list[dict[str, Any]], Any]] = [
        (
            "upsert",
            upsert_specs or [],
            lambda s: subdoc.upsert(
                s["path"], s["value"], create_parents=create_parents
            ),
        ),
        (
            "insert",
            insert_specs or [],
            lambda s: subdoc.insert(
                s["path"], s["value"], create_parents=create_parents
            ),
        ),
        (
            "replace",
            replace_specs or [],
            lambda s: subdoc.replace(s["path"], s["value"]),
        ),
        (
            "array_append",
            array_append_specs or [],
            lambda s: subdoc.array_append(
                s["path"], *s["values"], create_parents=create_parents
            ),
        ),
        (
            "array_prepend",
            array_prepend_specs or [],
            lambda s: subdoc.array_prepend(
                s["path"], *s["values"], create_parents=create_parents
            ),
        ),
        (
            "array_insert",
            array_insert_specs or [],
            lambda s: subdoc.array_insert(s["path"], *s["values"]),
        ),
        (
            "array_add_unique",
            array_add_unique_specs or [],
            lambda s: subdoc.array_addunique(
                s["path"], s["value"], create_parents=create_parents
            ),
        ),
        (
            "counter",
            counter_specs or [],
            lambda s: (
                subdoc.increment(s["path"], s["delta"], create_parents=create_parents)
                if s["delta"] >= 0
                else subdoc.decrement(
                    s["path"], abs(s["delta"]), create_parents=create_parents
                )
            ),
        ),
    ]

    try:
        for category, category_specs, build_spec in value_categories:
            for spec in category_specs:
                specs.append(build_spec(spec))
                spec_meta.append((category, spec["path"]))
        for path in remove_paths or []:
            specs.append(subdoc.remove(path))
            spec_meta.append(("remove", path))
    except (KeyError, TypeError, CouchbaseException) as e:
        error = f"Invalid mutation spec: {e}"
        logger.warning(f"Error building sub-document mutation for {keyspace}: {error}")
        return {"error": error}

    if not specs:
        error = "At least one mutation spec must be provided"
        logger.warning(f"Error performing sub-document mutation in {keyspace}: {error}")
        return {"error": error}

    try:
        options = _mutation_options(
            durability, expiry_seconds, preserve_expiry, cas, store_semantics
        )
    except ValueError as e:
        logger.warning(f"Invalid sub-document mutation options for {keyspace}: {e}")
        failure = kv_error(e)
        return {
            "error": failure["error"],
            **({"code": failure["code"]} if "code" in failure else {}),
        }

    cluster = get_cluster_connection(ctx)
    bucket = connect_to_bucket(cluster, bucket_name)

    try:
        logger.debug(f"Performing sub-document mutation in {keyspace}")
        collection = bucket.scope(scope_name).collection(collection_name)
        if options is None:
            result = collection.mutate_in(document_id, specs)
        else:
            result = collection.mutate_in(document_id, specs, options)
    except Exception as e:
        error_context = getattr(e, "error_context", None)
        failed_index = getattr(error_context, "first_error_index", None)
        detail = ""
        if failed_index is not None and 0 <= failed_index < len(spec_meta):
            detail = f" (spec {failed_index}: {spec_meta[failed_index][1]})"
        logger.error(
            f"Error performing sub-document mutation in {keyspace}: {e}{detail}",
            exc_info=True,
        )
        failure = kv_error(e)
        return {
            "success": False,
            # The spec path is caller-supplied and can be long: cap the combined
            # message, since the registration wrapper cannot shorten a dict.
            "error": error_message(f"{failure['error']}{detail}"),
            **({"code": failure["code"]} if "code" in failure else {}),
        }

    response = _mutate_in_response(result, spec_meta, keyspace)

    logger.info(f"Successfully performed sub-document mutation in {keyspace}")
    return add_cas(response, result)
