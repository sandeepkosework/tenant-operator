"""
Registers a new tenant with the qraie onboarding server (the "config API").

Several tenant services -- erep-server, wfm-microservice, mcp-client -- ask that
server for their MongoDB connection string at startup (GET
<CONFIG_API_URL>/<tenant id>, CONFIG_API_URL ending in /config/dbconnstr) and
crash-loop when it has no record for the tenant. The legacy flow never registered
tenants itself; the record was added by hand. This does it as part of provisioning:
one POST {tenantId, connectionString} to `POST /config/dbconnstr`.

The server stores and matches the tenant ID in UPPER CASE (lookups are case-sensitive:
"HBSS" is found, "hbss" is not), so the ID is sent upper-cased -- and the tenant's
services must send the same TENANT_ID.

Opt-in: does nothing (one warning) until ONBOARDING_SERVER_URL is set, so
deployments that don't use the server are unaffected. When it IS set, a failure
raises OnboardingRegistrationError and provision_tenant marks the tenant FAILED
-- without the record the tenant's pods could never become healthy anyway.

Idempotent: 201 = created; 409 = the tenant already exists (the response holds the
stored record, nothing is overwritten), which counts as registered -- with a warning if
it holds a different connection string (PUT /config/dbconnstr updates one by hand).
The server has no delete route. Removing the record is part of an explicit data purge
only, not of a plain tenant delete: delete_tenant_record() removes the document from the
`tenants` collection of the global database (mongo_service.delete_onboarding_record).
"""
import logging
import time

import httpx

from app.config import get_settings
from app.models.tenant import Tenant
from app.services import mongo_service, tenant_ids, vault_service

logger = logging.getLogger("tenant-operator.onboarding")
settings = get_settings()


class OnboardingRegistrationError(Exception):
    pass


def _base_url() -> str:
    return (settings.onboarding_server_url or "").rstrip("/")


def record_id(tenant: Tenant) -> str:
    """The ID the server stores the tenant under: the login ID, upper-cased."""
    return tenant_ids.login_id(tenant.tenant_name).upper()


def _existing_connection_string(tenant_id: str) -> str | None:
    """The connectionString the server already holds for this tenant, or None
    (404 = no record)."""
    resp = httpx.get(
        f"{_base_url()}/config/dbconnstr/{tenant_id}",
        timeout=settings.onboarding_server_timeout_seconds,
        headers=_headers(),
    )
    if resp.status_code != 200:
        return None
    return (resp.json().get("data") or {}).get("connectionString")


def _headers() -> dict:
    return {"Authorization": f"Bearer {settings.onboarding_server_token}"} if settings.onboarding_server_token else {}


def register_tenant(tenant: Tenant) -> None:
    """Creates the tenant's record. Does nothing if ONBOARDING_SERVER_URL is unset."""
    if not settings.onboarding_server_url:
        logger.warning("[onboarding] tenant=%s skipped: ONBOARDING_SERVER_URL is not set", tenant.tenant_name)
        return

    # The login ID (not the slug), upper-cased: what the tenant's pods send as TENANT_ID. The
    # database is named from the full tenant name (tenant_ids.mongo_db_name, see vault_service).
    tenant_id = record_id(tenant)
    connection_string = vault_service._tenant_mongodb_uri(tenant.tenant_name)
    if not connection_string:
        raise OnboardingRegistrationError("MONGO_ENV_CONFIG_URI is not configured, so there is no connection string to register")

    attempts = max(1, settings.onboarding_server_attempts)
    last = "no attempt made"
    for attempt in range(1, attempts + 1):
        try:
            resp = httpx.post(
                f"{_base_url()}/config/dbconnstr",
                json={"tenantId": tenant_id, "connectionString": connection_string},
                timeout=settings.onboarding_server_timeout_seconds,
                headers=_headers(),
            )
            if resp.status_code in (200, 201):
                logger.info("[onboarding] tenant=%s registered as '%s'", tenant.tenant_name, tenant_id)
                return
            # 409: the tenant already exists -- fine, and nothing was overwritten.
            existing = _existing_connection_string(tenant_id)
            if existing is not None:
                if existing != connection_string:
                    logger.warning(
                        "[onboarding] tenant=%s already registered with a DIFFERENT connection string; "
                        "fix it with PUT /config/dbconnstr", tenant.tenant_name,
                    )
                else:
                    logger.info("[onboarding] tenant=%s already registered", tenant.tenant_name)
                return
            last = f"HTTP {resp.status_code}: {resp.text[:200]}"
        except httpx.HTTPError as e:
            last = f"{type(e).__name__}: {e}"
        logger.warning("[onboarding] tenant=%s attempt %d/%d failed (%s)", tenant.tenant_name, attempt, attempts, last)
        if attempt < attempts:
            time.sleep(settings.onboarding_server_retry_delay_seconds)
    raise OnboardingRegistrationError(
        f"could not register with the onboarding server after {attempts} attempts ({_base_url()}): {last}"
    )


def delete_tenant_record(tenant: Tenant, dry_run: bool = False) -> str:
    """Removes the tenant's record from the global database (the server has no delete
    route), used by the data purge. Returns "deleted", "absent" (no such record) or
    "would_delete" (dry run, record exists); "skipped" if ONBOARDING_SERVER_URL is unset
    or there is no Mongo connection. Raises OnboardingRegistrationError if Mongo refuses."""
    if not settings.onboarding_server_url or not settings.mongo_env_config_uri:
        return "skipped"
    try:
        removed = mongo_service.delete_onboarding_record(record_id(tenant), dry_run=dry_run)
    except mongo_service.MongoServiceError as e:
        raise OnboardingRegistrationError(f"could not remove the onboarding record: {e}") from e
    if removed:
        if not dry_run:
            logger.info("[onboarding] tenant=%s record removed", tenant.tenant_name)
        return "would_delete" if dry_run else "deleted"
    return "absent"
