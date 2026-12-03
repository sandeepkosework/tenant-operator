"""
Mirrors each qraie-bridge tenant's resolved env config (the same data
vault_service.write_initial_qraie_bridge_tenant_secrets() writes to Vault)
into that tenant's own MongoDB database, so it can be browsed/queried
without a Vault client -- one database per tenant (named after the tenant's
slug), one collection per service group, one document per service holding
all of that service's env keys.

Deliberately NOT the source of truth for anything -- Vault (via the chart's
envFrom, see helm-chart-bridge's README) is what pods actually read at
runtime. This is a read-only-for-humans mirror, written once at tenant
creation alongside the Vault write, never read back by this codebase.

Only writes for real when settings.mongo_env_config_enabled is True;
otherwise logs/echoes what would happen, same pattern as vault_service.py
and crossplane_service.py.
"""
import logging
import re
import time
from datetime import datetime, timezone

from app.config import get_settings
from app.services import tenant_ids

logger = logging.getLogger("tenant-operator.mongo_service")
settings = get_settings()

_client = None
# Registry writes happen on every status change; if Mongo is unreachable, skip
# further attempts for a while rather than stalling each one for the connect timeout.
_registry_retry_after = 0.0
_registry_no_uri_logged = False
_REGISTRY_BACKOFF_SECONDS = 60


class MongoServiceError(Exception):
    pass


def _get_client():
    global _client
    if _client is not None:
        return _client

    from pymongo import MongoClient
    from pymongo.errors import PyMongoError

    if not settings.mongo_env_config_uri:
        raise MongoServiceError("mongo_env_config_uri is not configured")
    try:
        client = MongoClient(settings.mongo_env_config_uri, serverSelectionTimeoutMS=5000)
        client.admin.command("ping")
    except PyMongoError as e:
        raise MongoServiceError(f"failed to connect to MongoDB: {e}") from e

    _client = client
    return _client


def _redact(data: dict) -> dict:
    return {k: ("***" if "password" in k.lower() or "secret" in k.lower() or "token" in k.lower() else v) for k, v in data.items()}


# Collection used when mongo_env_config_shared_db collapses every tenant into one database.
SHARED_ENV_CONFIG_COLLECTION = "tenant_env_config"

# service name -> which collection (service group) its document lands in.
# "service-common" is vault_service's own tenant-wide common-config entry (see
# QRAIE_BRIDGE_SERVICE_KEYS["service-common"]), not one of the ~32 chart services --
# given its own collection rather than folded into any one app group.
# Every other grouping mirrors the chart's own ingressPath prefixes where a
# service has one (e.g. /workplace/, /controlops/, /galaxy/), or groups by
# service-name family for internal services with no ingress path of their
# own (redis sidecars, an app's paired *-microservice/*-server).
QRAIE_BRIDGE_SERVICE_GROUPS: dict[str, str] = {
    "service-common": "common",

    "bridge": "bridge",
    "qraie-redis-shared": "bridge",
    "qraie-redis": "bridge",

    "controlops-server": "controlops",
    "bridge-cp-conductor": "controlops",
    "bridge-cp-conductor-redis": "controlops",

    "erep-server": "galaxy",
    "mcp-client": "galaxy",
    "mcp-server": "galaxy",

    "qraie-api-gateway": "workplace",
    "qraie-ui": "workplace",
    "admin-panel": "workplace",
    "microservice-qraie": "workplace",

    "wfm-api-gateway": "wfm",
    "wfm-ui": "wfm",
    "wfm-microservice": "wfm",

    "tranops-ui": "tranops",
    "tranops-backend": "tranops",

    "iot-broker-data": "iot-broker",
    "iot-broker-config": "iot-broker",
    "iot-broker-broker": "iot-broker",
    "iot-broker-admin": "iot-broker",
    "iot-broker-web": "iot-broker",
    "iot-broker-loconav-vision": "iot-broker",

    "enrollment-api": "enrollment",
    "acl-server": "acl",

    "prism-ui": "prism",
    "prism-backend": "prism",
    "prism-scanner": "prism",

    "voxflow": "voxflow",
    "scheduler-agent": "scheduler-agent",
    "radicale": "radicale",
}


def write_tenant_env_config(tenant_slug: str, service_data: dict[str, dict]) -> None:
    """Call once, right alongside write_initial_qraie_bridge_tenant_secrets()
    -- service_data is exactly that function's return value (service name ->
    its resolved env dict), so this never re-derives or re-classifies
    anything, just mirrors what was already written to Vault.

    Database = tenant_slug (or, if mongo_env_config_shared_db is set, that one
    shared database -- see below). Collection = that service's group
    (QRAIE_BRIDGE_SERVICE_GROUPS). Document _id = service name, so a
    service's doc is replaced (not duplicated) on a later tenant update
    that calls this again."""
    logger.info(
        "[mongo] tenant=%s writing env config for %d services%s",
        tenant_slug, len(service_data),
        " (echoed, mongo_env_config_enabled=false)" if not settings.mongo_env_config_enabled else "",
    )

    if not settings.mongo_env_config_enabled:
        for service, data in service_data.items():
            group = QRAIE_BRIDGE_SERVICE_GROUPS.get(service, service)
            logger.info("[mongo] tenant=%s would write %s.%s: %s", tenant_slug, group, service, _redact(data))
        return

    client = _get_client()

    if settings.mongo_env_config_shared_db:
        # One shared database for every tenant: a single collection, one
        # document per (tenant, service) with _id "<slug>/<service>".
        coll = client[settings.mongo_env_config_shared_db][SHARED_ENV_CONFIG_COLLECTION]
        coll.create_index("tenant")
        for service, data in service_data.items():
            group = QRAIE_BRIDGE_SERVICE_GROUPS.get(service, service)
            doc = {"_id": f"{tenant_slug}/{service}", "tenant": tenant_slug, "service": service, "group": group, **data}
            coll.replace_one({"_id": doc["_id"]}, doc, upsert=True)
            logger.info("[mongo] tenant=%s wrote %s.%s %s: %s", tenant_slug, settings.mongo_env_config_shared_db,
                        SHARED_ENV_CONFIG_COLLECTION, doc["_id"], _redact(data))
        logger.info("[mongo] tenant=%s env config ready (%d services, shared db=%s)",
                    tenant_slug, len(service_data), settings.mongo_env_config_shared_db)
        return

    db = client[tenant_slug]
    for service, data in service_data.items():
        group = QRAIE_BRIDGE_SERVICE_GROUPS.get(service, service)
        doc = {"_id": service, **data}
        db[group].replace_one({"_id": service}, doc, upsert=True)
        logger.info("[mongo] tenant=%s wrote %s.%s: %s", tenant_slug, group, service, _redact(data))

    logger.info("[mongo] tenant=%s env config ready (%d services, db=%s)", tenant_slug, len(service_data), tenant_slug)


def upsert_registry_record(tenant) -> None:
    """Writes/refreshes this tenant's one record in the shared registry
    database (settings.qraieai_db_name / qraieai_registry_collection),
    _id = tenant slug. Called from provisioner._set_status, so the record
    follows the tenant's status (PENDING ... RUNNING/FAILED ... DELETED);
    a deleted tenant is marked, not removed.

    Best-effort by design: any failure is logged and swallowed -- the
    registry must never fail or slow down provisioning."""
    global _registry_retry_after, _registry_no_uri_logged
    if not settings.qraieai_registry_enabled:
        return
    if not settings.mongo_env_config_uri:
        # On by default, so a deployment without Mongo configured must not warn on
        # every status change -- say it once.
        if not _registry_no_uri_logged:
            logger.warning("[mongo] tenant registry is enabled but mongo_env_config_uri is not set -- skipping")
            _registry_no_uri_logged = True
        return
    if time.monotonic() < _registry_retry_after:
        return
    try:
        now = datetime.now(timezone.utc)
        coll = _get_client()[settings.qraieai_db_name][settings.qraieai_registry_collection]
        coll.update_one(
            {"_id": tenant.slug},
            {
                "$set": {
                    "tenantId": str(tenant.id),
                    "tenantName": tenant.tenant_name,
                    "slug": tenant.slug,
                    "displayName": tenant.display_name,
                    "domain": tenant.domain,
                    "environment": tenant.environment,
                    "cluster": tenant.cluster,
                    "namespace": tenant.namespace,
                    "status": tenant.status.value,
                    "errorMessage": tenant.error_message,
                    "deletedAt": tenant.deleted_at,
                    "source": "tenant-operator",
                    "updatedAt": now,
                },
                "$setOnInsert": {"createdAt": now},
            },
            upsert=True,
        )
        logger.info("[mongo] tenant=%s registry record updated (%s.%s status=%s)",
                    tenant.slug, settings.qraieai_db_name, settings.qraieai_registry_collection, tenant.status.value)
    except Exception as e:  # noqa: BLE001 -- includes MongoServiceError/PyMongoError; must never propagate
        _registry_retry_after = time.monotonic() + _REGISTRY_BACKOFF_SECONDS
        logger.warning("[mongo] tenant=%s could not update registry record in %s: %s",
                       tenant.slug, settings.qraieai_db_name, e)


# --- tenant data purge --------------------------------------------------------

_PURGE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
# Never dropped, whatever the tenant is called.
_PROTECTED_DATABASES = {"admin", "local", "config", "test"}


def delete_onboarding_record(tenant_id: str, dry_run: bool = False) -> int:
    """Removes the onboarding server's record for `tenant_id` (upper-case login ID) from the
    `tenants` collection of the global database. Only a document that holds a connectionString is
    touched: the operator's own registry records live in the same collection (keyed by slug, with
    the tenant's UUID as tenantId) and are the audit trail, so they stay. Returns how many
    documents matched (removed unless dry_run). Raises MongoServiceError if Mongo is unavailable."""
    if not tenant_id:
        raise MongoServiceError("no tenant ID given")
    try:
        coll = _get_client()[settings.qraieai_db_name][settings.qraieai_registry_collection]
        match = {"tenantId": tenant_id, "connectionString": {"$exists": True}}
        if dry_run:
            return coll.count_documents(match)
        return coll.delete_many(match).deleted_count
    except MongoServiceError:
        raise
    except Exception as e:  # noqa: BLE001 -- PyMongoError
        raise MongoServiceError(f"onboarding record in {settings.qraieai_db_name}: {e}") from e


def _protected_databases() -> set[str]:
    protected = set(_PROTECTED_DATABASES)
    protected.add(settings.qraieai_db_name)
    if settings.mongo_env_config_shared_db:
        protected.add(settings.mongo_env_config_shared_db)
    return protected


def _drop_if_allowed(client, name: str, dry_run: bool, allowed_collections: set[str] | None = None) -> dict:
    """Drops database `name` unless it is protected, absent, or (when
    allowed_collections is given) holds anything other than those collections."""
    if not _PURGE_NAME_RE.fullmatch(name):
        return {"database": name, "action": "skipped", "reason": "name is not a valid tenant database name"}
    if name in _protected_databases():
        return {"database": name, "action": "skipped", "reason": "protected database"}
    collections = client[name].list_collection_names()
    if not collections:
        return {"database": name, "action": "absent", "collections": 0}
    if allowed_collections is not None:
        unexpected = sorted(set(collections) - allowed_collections)
        if unexpected:
            return {"database": name, "action": "skipped", "collections": len(collections),
                    "reason": f"contains collections the operator does not create: {', '.join(unexpected[:5])}"}
    if dry_run:
        return {"database": name, "action": "would_drop", "collections": len(collections)}
    client.drop_database(name)
    logger.info("[mongo] dropped database %s (%d collections)", name, len(collections))
    return {"database": name, "action": "dropped", "collections": len(collections)}


def purge_tenant_databases(tenant_name: str, tenant_slug: str, dry_run: bool = False) -> list[dict]:
    """Drops the tenant's data database (tenant_ids.mongo_db_name) and removes its
    env-config mirror (the database named after the slug, or, when
    mongo_env_config_shared_db is set, just this tenant's documents in that shared
    database -- the shared database itself is never dropped). Returns one result
    dict per target. Raises MongoServiceError if Mongo is unavailable."""
    client = _get_client()
    results = [_drop_if_allowed(client, tenant_ids.mongo_db_name(tenant_name), dry_run)]

    if not settings.mongo_env_config_enabled:
        results.append({"database": tenant_slug, "action": "skipped",
                        "reason": "the env-config mirror is disabled, so the operator never created it"})
    elif settings.mongo_env_config_shared_db:
        coll = client[settings.mongo_env_config_shared_db][SHARED_ENV_CONFIG_COLLECTION]
        count = coll.count_documents({"tenant": tenant_slug})
        if count and not dry_run:
            coll.delete_many({"tenant": tenant_slug})
            logger.info("[mongo] removed %d env-config documents for %s from %s",
                        count, tenant_slug, settings.mongo_env_config_shared_db)
        results.append({
            "database": f"{settings.mongo_env_config_shared_db} (tenant documents)",
            "action": "absent" if not count else ("would_remove" if dry_run else "removed"),
            "documents": count,
        })
    else:
        # The mirror holds one collection per service group; refuse to drop a database
        # named like the slug if it holds anything else (it would not be ours).
        ours = set(QRAIE_BRIDGE_SERVICE_GROUPS.values()) | set(QRAIE_BRIDGE_SERVICE_GROUPS)
        results.append(_drop_if_allowed(client, tenant_slug, dry_run, allowed_collections=ours))
    return results
