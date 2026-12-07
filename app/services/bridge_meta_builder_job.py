"""
Triggers the bridge-meta-builder Job once a tenant's database is up and the
workload is RUNNING -- adapted from HBSS's legacy 02_sql_mongo.sh +
meta-builder/ Node.js scripts (see the meta-builder/ directory at this
repo's root for the actual reference implementation this was ported from,
kept there verbatim alongside the adapted copy this Job's image is built
from). Separate from meta_builder_job.py, which only creates the empty
database + login -- this Job does everything after that:
  - runs the real SQL schema (QRaie-Table-Script) and default-data inserts
    (QRaie-Database-Default-Inserts) against the tenant's database
  - seeds this tenant's own MongoDB: a bridgeMetaInfo aggregate document,
    an admin user + auth/RBAC record, default WFM lookup data (activity
    types, paycodes, departments, sample employees), default ControlOps
    actors, and default IoT lookups/devices

Same reuse-not-simulate pattern as meta_builder_job.py: submits a real
batch/v1 Job on the hub, in tenant-operator's own namespace, via
in-cluster config. Gated on the same "does this tenant have a
controlops-server secret in Vault" check meta_builder_job.py uses -- if
there's nothing to migrate a real DB for, there's nothing for this Job to
seed either.

Unlike the legacy script, this Job never talks to Vault itself (no `vault`
binary/token baked into its image) -- tenant-operator already has
everything it needs from the same Vault reads meta_builder_job.py already
does, and hands it over as plain env vars.
"""
import logging
import time
from urllib.parse import urlparse

from kubernetes import client, config as k8s_config
from kubernetes.client import ApiException

from app.config import get_settings
from app.models.tenant import Tenant
from app.services import meta_builder_job, tenant_ids, vault_service

logger = logging.getLogger("tenant-operator.bridge_meta_builder_job")
settings = get_settings()

# Same gating service as meta_builder_job.py -- see that module's
# _DB_SERVICE comment for why this is the one service whose presence
# means there's a real database to seed at all.
_DB_SERVICE = "controlops-server"
# qraie-api-gateway's own generated JWT signing keys (QRAIE_BRIDGE_GENERATED_KEYS
# in vault_service.py) -- reused here rather than generating a second,
# separate JWT secret, since these are meant to sign/validate tokens for
# the same workplace/bridge service either way.
_JWT_SERVICE = "qraie-api-gateway"

_JOB_POLL_INTERVAL_SECONDS = 5
# This Job does substantially more work than meta_builder_job.py's (schema
# + inserts + a full Mongo seed across ~8 collections), so it gets a
# longer timeout budget.
_JOB_TIMEOUT_SECONDS = 300

_SQLCMD_IMAGE = "mcr.microsoft.com/mssql/server:2022-latest"


class BridgeMetaBuilderJobError(Exception):
    pass


def _get_hub_api_client() -> client.ApiClient:
    """Same reasoning as meta_builder_job.py's identical helper -- tenant-
    operator runs on the hub itself, so this is always in-cluster config."""
    k8s_config.load_incluster_config()
    return client.ApiClient()


def _parse_mongo_uri(uri: str) -> tuple[str, str, str, str]:
    """Splits settings.mongo_env_config_uri into (host, port, username,
    password) -- the individual fields tenantBridgeMeta.js's
    bridgeMetaBuilderService() needs for the values it bakes into
    ctrlOpsObj/wfmObj's own connection strings. Returns empty strings for
    any piece missing rather than raising -- build_bridge_meta_builder_job()
    already treats a fully-empty mongo config as "nothing to seed" via its
    own settings check."""
    parsed = urlparse(uri)
    host = parsed.hostname or ""
    port = str(parsed.port) if parsed.port else "27017"
    username = parsed.username or ""
    password = parsed.password or ""
    return host, port, username, password


def _mongo_base_uri_for_script(uri: str) -> str:
    """tenantBridgeMeta.js's getTenantConn() builds its own tenant-specific
    connection string as `${QRAIEAI_MONGODB_URI}${dbName}?authSource=admin`
    -- so this needs to be the bare scheme+auth+host+port with a trailing
    slash and nothing else (no db name, no query string) for that string
    concatenation to produce a valid URI."""
    base = uri.partition("?")[0]
    return base if base.endswith("/") else f"{base}/"


META_BUILDER_COMMAND = ["node", "/opt/meta-builder/tenantBridgeMeta.js"]


def meta_builder_container_image() -> tuple[str, list[str] | None]:
    """(image, command) for the seed Job. An explicit BRIDGE_META_BUILDER_IMAGE_TAG runs that
    standalone image with its own entrypoint (command None). Otherwise the Job runs the operator's
    own image (SELF_IMAGE) and starts the meta-builder baked into it."""
    if settings.bridge_meta_builder_image_tag:
        return f"{settings.bridge_meta_builder_image_repository}:{settings.bridge_meta_builder_image_tag}", None
    if settings.self_image:
        return settings.self_image, list(META_BUILDER_COMMAND)
    raise RuntimeError(
        "cannot tell which image runs the bridge meta-builder Job: set SELF_IMAGE (the operator's own "
        "image, as in its Deployment) or BRIDGE_META_BUILDER_IMAGE_TAG"
    )


def build_bridge_meta_builder_job(tenant: Tenant, admin_password: str) -> dict | None:
    """Returns None if there's nothing to seed for this tenant -- same
    gating meta_builder_job.py uses (no controlops-server secret means no
    service in this tenant actually models a real DB connection)."""
    db_secret = vault_service.read_qraie_bridge_tenant_secret(tenant.slug, _DB_SERVICE)
    if not db_secret or not db_secret.get("DB_NAME"):
        return None

    if not settings.mongo_env_config_uri:
        logger.info(
            "[bridge-meta] tenant=%s skipping: mongo_env_config_uri not configured",
            tenant.tenant_name,
        )
        return None

    jwt_secret = vault_service.read_qraie_bridge_tenant_secret(tenant.slug, _JWT_SERVICE) or {}

    mongo_host, mongo_port, mongo_user, mongo_pass = _parse_mongo_uri(settings.mongo_env_config_uri)
    mongo_base_uri = _mongo_base_uri_for_script(settings.mongo_env_config_uri)

    job_name = f"bridge-meta-{tenant.slug}-{int(time.time())}"[:63].rstrip("-")

    # tenantBridgeMeta.js's positional CLI args, in the legacy script's own
    # order (see main()'s `process.argv[2..7]`) -- kept identical to the
    # legacy 02_sql_mongo.sh -> node invocation so the reference
    # implementation in meta-builder/ and this Job stay directly
    # comparable. TENANT_ID (arg 1) is tenant.tenant_name (the bare,
    # human-chosen name, e.g. "hbss"), NOT tenant.slug ("hbss-15") -- the
    # legacy system's own Mongo DB name and public hostname were both
    # built from the bare name, never a sequence number (confirmed against
    # a real live example: "hbss-bridgestg.qraie.ai" only decomposes
    # correctly as tenant_name="hbss" + "-bridge" + "stg" + ".qraie.ai").
    # TENANT_NAME (last arg) is tenant.display_name -- the legacy script
    # uses this one (not its own separate DISPLAY_NAME arg, which is
    # validated but never actually used in its business logic) for every
    # human-readable name it seeds (Mongo users.fullName, the SQL
    # TENANT.tenant_name/description columns).
    args = [
        tenant.tenant_name,
        settings.bridge_base_domain,
        tenant.email or "",
        tenant.display_name or tenant.tenant_name,
        admin_password,
        tenant.display_name or tenant.tenant_name,
    ]

    env = [
        # The real MSSQL server address, same as meta_builder_job.py's admin
        # connection -- NOT db_secret["DB_HOST"], which is an unpopulated
        # platform-default field (empty unless someone fills it in via
        # PUT /api/v1/vault/qraie-bridge-defaults/controlops-server), never
        # meant to be this job's own connection target.
        {"name": "DB_HOST", "value": settings.mssql_admin_host or ""},
        {"name": "DB_PORT", "value": str(settings.mssql_admin_port)},
        {"name": "DB_USER", "value": db_secret.get("DB_USER", "")},
        {"name": "DB_PASSWORD", "value": db_secret.get("DB_PASSWORD", "")},
        # The real database/login name meta_builder_job.py already created
        # on the MSSQL server -- tenant.slug (e.g. "bridge-meta-test-16"),
        # NOT tenant.tenant_name (args[0] above, the bare name used for
        # Mongo/domain purposes). tenantBridgeMeta.js's SQL connection and
        # its schema/inserts SQL substitution both key off this value, not
        # its CLI tenantId arg -- see that file's main() for why.
        {"name": "DB_NAME", "value": db_secret.get("DB_NAME", "")},
        # The tenant's qraie-redis-shared Service. Derived here, not read from Vault:
        # the chart now sets REDIS_HOST in the pods' env, so Vault no longer holds it.
        {"name": "REDIS_HOST", "value": vault_service.tenant_redis_host(tenant.slug)},
        {"name": "REDIS_PASSWORD", "value": db_secret.get("REDIS_PASSWORD", "")},
        {"name": "MONGO_DB_HOST", "value": mongo_host},
        {"name": "MONGO_DB_PORT", "value": mongo_port},
        {"name": "MONGO_DB_USERNAME", "value": mongo_user},
        {"name": "MONGO_DB_PASSWORD", "value": mongo_pass},
        {"name": "QRAIEAI_MONGODB_URI", "value": mongo_base_uri},
        {"name": "JWT_SECRETKEY", "value": jwt_secret.get("G_JWT_SECRETKEY", "")},
        {"name": "RT_SECRETKEY", "value": jwt_secret.get("G_RT_SECRETKEY", "")},
        # Third-party (Perplexity) API token, seeded into the tenant's
        # bridgeMetaInfo.workplace.PerplexityToken. Same value the tenant's pods
        # get from secret/k8s/tenant-common (key PerplexityToken); an ERROR is
        # logged if it isn't there (the tenant is still created, with an empty
        # token). See vault_service.read_tenant_common_value().
        {"name": "PERPLEXITY_TOKEN", "value": vault_service.read_tenant_common_value("PerplexityToken")},
        {"name": "DLM_SECRET_KEY", "value": settings.bridge_dlm_secret_key or ""},
        {"name": "SLM_KB_AUTH_PASSWORD", "value": settings.bridge_slm_kb_auth_password or ""},
        {"name": "IS_STAGING", "value": "true" if settings.environment == "stage" else "false"},
        # The tenant's real public host (the one its Ingress serves). The seed
        # writes it into every URL it seeds (bridgeMetaInfo, controlops_actors)
        # instead of composing "<tenant>-bridge[stg].<base domain>" itself.
        {"name": "TENANT_DOMAIN", "value": tenant.domain or ""},
        # What the seed stores as the tenant ID in SQL and Mongo (MEMBER.username, TENANT.tenant_id,
        # tenantObj.tenantId, ...): the part of the name before the first hyphen for a new-style tenant
        # ("hbss" for "hbss-bridgestg"), because the frontend sends that on login. And the name of the
        # tenant's Mongo database, which the Vault MONGODB_URI uses too. See tenant_ids.py.
        {"name": "TENANT_LOGIN_ID", "value": tenant_ids.login_id(tenant.tenant_name)},
        {"name": "MONGO_DB_NAME", "value": tenant_ids.mongo_db_name(tenant.tenant_name)},
        # Prefix of this tenant's in-cluster Service names ("<prefix>-wfm-microservice"),
        # the same one the Vault-derived URLs use. The seed writes service URLs with it.
        {"name": "K8S_SERVICE_PREFIX", "value": vault_service._k8s_service_slug(tenant.slug)},
    ]

    # The QraieBot credential the operator already generated and wrote to Vault (it is
    # what bridge-cp-conductor logs in with). Handing the same one to the seed makes it
    # store this credential instead of inventing its own. Absent for a tenant created
    # before this existed, or with Vault off; the seed then generates one, as before.
    qraie_bot = vault_service.read_qraie_bot_credential(tenant.slug)
    if qraie_bot:
        env += [
            {"name": "QRAIE_BOT_PASSWORD", "value": qraie_bot["password"]},
            {"name": "QRAIE_BOT_PASSWORD_HASH", "value": qraie_bot["password_hash"]},
        ]

    image, command = meta_builder_container_image()
    container = {"name": "bridge-meta-builder", "image": image, "args": args, "env": env}
    if command:
        container["command"] = command
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": job_name,
            "namespace": settings.bridge_meta_builder_job_namespace,
            "labels": {
                "app.kubernetes.io/component": "bridge-meta-builder",
                "tenant": tenant.tenant_name,
            },
        },
        "spec": {
            "backoffLimit": 2,
            "ttlSecondsAfterFinished": 3600,
            "template": {
                "spec": {
                    "restartPolicy": "Never",
                    "containers": [container],
                }
            },
        },
    }


def wait_for_job(job_name: str, namespace: str | None = None) -> bool:
    """Blocks until the schema+inserts+Mongo-seed Job succeeds (True) or
    fails/times out (False). provisioner.py uses this so a failed seed marks
    the tenant FAILED instead of leaving it RUNNING with an empty database."""
    api_client = _get_hub_api_client()
    return meta_builder_job._poll_job_to_completion(
        api_client,
        job_name,
        namespace or settings.bridge_meta_builder_job_namespace,
        label="bridge-meta",
        timeout_seconds=_JOB_TIMEOUT_SECONDS,
    )


def trigger_bridge_meta_builder_job(tenant: Tenant, admin_password: str) -> str | None:
    """Submits the real schema+inserts+Mongo-seed Job for this tenant, if
    there's a controlops-server secret to seed against. Returns the Job
    name, or None if there's nothing to seed -- logged, not raised, same
    as meta_builder_job.py's identical soft-skip behavior."""
    job = build_bridge_meta_builder_job(tenant, admin_password)
    if job is None:
        logger.info(
            "[bridge-meta] tenant=%s skipping: no '%s' secret in Vault (service not enabled for this tenant)",
            tenant.tenant_name, _DB_SERVICE,
        )
        return None

    job_name = job["metadata"]["name"]
    namespace = settings.bridge_meta_builder_job_namespace

    logger.info(
        "[bridge-meta] tenant=%s submitting schema+inserts+mongo-seed Job '%s' in namespace '%s' on the hub",
        tenant.tenant_name, job_name, namespace,
    )

    api_client = _get_hub_api_client()
    batch_v1 = client.BatchV1Api(api_client)
    try:
        batch_v1.create_namespaced_job(namespace, job)
    except ApiException as e:
        logger.error("[bridge-meta] tenant=%s failed to submit Job: %s", tenant.tenant_name, e)
        raise meta_builder_job.SeedJobError(f"could not submit bridge meta-builder Job: {e.reason or e}") from e

    return job_name
