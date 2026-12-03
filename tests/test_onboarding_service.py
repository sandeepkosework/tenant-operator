"""Registering a tenant with the onboarding server: POST /config/dbconnstr, upper-case ID."""
import types

import httpx
import pytest

from app.services import mongo_service, onboarding_service as o


def _tenant(name="hbssa-bridgestg"):
    return types.SimpleNamespace(tenant_name=name, slug=name)


@pytest.fixture
def server(monkeypatch):
    s = o.settings
    monkeypatch.setattr(s, "onboarding_server_url", "http://onb:3001")
    monkeypatch.setattr(s, "onboarding_server_attempts", 2)
    monkeypatch.setattr(s, "onboarding_server_retry_delay_seconds", 0)
    monkeypatch.setattr(o.vault_service, "_tenant_mongodb_uri", lambda name: f"mongodb://m/{name}")
    calls = types.SimpleNamespace(posts=[], gets=[], post_status=201, stored=None)

    def post(url, json=None, **kw):
        calls.posts.append((url, json))
        return httpx.Response(calls.post_status, json={"data": {}}, request=httpx.Request("POST", url))

    def get(url, **kw):
        calls.gets.append(url)
        if calls.stored is None:
            return httpx.Response(404, json={"success": False}, request=httpx.Request("GET", url))
        return httpx.Response(200, json={"data": {"connectionString": calls.stored}}, request=httpx.Request("GET", url))

    monkeypatch.setattr(o.httpx, "post", post)
    monkeypatch.setattr(o.httpx, "get", get)
    return calls


def test_register_posts_the_upper_case_login_id(server):
    o.register_tenant(_tenant())
    url, body = server.posts[0]
    assert url == "http://onb:3001/config/dbconnstr"
    assert body == {"tenantId": "HBSSA", "connectionString": "mongodb://m/hbssa-bridgestg"}


def test_older_tenant_id_is_upper_cased_too(server):
    o.register_tenant(_tenant("hbssf"))
    assert server.posts[0][1]["tenantId"] == "HBSSF"


def test_409_means_already_registered(server):
    server.post_status = 409
    server.stored = "mongodb://m/hbssa-bridgestg"
    o.register_tenant(_tenant())
    assert server.gets == ["http://onb:3001/config/dbconnstr/HBSSA"]
    assert len(server.posts) == 1


def test_a_failure_with_no_record_raises_after_the_attempts(server):
    server.post_status = 500
    with pytest.raises(o.OnboardingRegistrationError):
        o.register_tenant(_tenant())
    assert len(server.posts) == 2


def test_delete_removes_the_uppercase_record(monkeypatch):
    monkeypatch.setattr(o.settings, "onboarding_server_url", "http://onb:3001")
    monkeypatch.setattr(o.settings, "mongo_env_config_uri", "mongodb://x")
    seen = []
    monkeypatch.setattr(mongo_service, "delete_onboarding_record", lambda tid, dry_run=False: seen.append((tid, dry_run)) or 1)
    assert o.delete_tenant_record(_tenant()) == "deleted"
    assert o.delete_tenant_record(_tenant(), dry_run=True) == "would_delete"
    assert seen == [("HBSSA", False), ("HBSSA", True)]


def test_delete_reports_absent(monkeypatch):
    monkeypatch.setattr(o.settings, "onboarding_server_url", "http://onb:3001")
    monkeypatch.setattr(o.settings, "mongo_env_config_uri", "mongodb://x")
    monkeypatch.setattr(mongo_service, "delete_onboarding_record", lambda tid, dry_run=False: 0)
    assert o.delete_tenant_record(_tenant()) == "absent"


def test_delete_only_touches_documents_with_a_connection_string(monkeypatch):
    """The operator's own registry records share the collection and must stay."""
    seen = {}

    class Coll:
        def delete_many(self, match):
            seen["match"] = match
            return types.SimpleNamespace(deleted_count=1)

    monkeypatch.setattr(mongo_service, "_get_client", lambda: {mongo_service.settings.qraieai_db_name: {mongo_service.settings.qraieai_registry_collection: Coll()}})
    assert mongo_service.delete_onboarding_record("HBSSA") == 1
    assert seen["match"] == {"tenantId": "HBSSA", "connectionString": {"$exists": True}}
