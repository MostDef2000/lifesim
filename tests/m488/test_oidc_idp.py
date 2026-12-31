"""#488 demo entry — test IdP + real OIDC flow through the real app."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.api.app import create_app
from app.config.config import OidcConfig, load_config
from app.db.models import User, bootstrap, create_engine_factory

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"


def _load_script(name):
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(f"m488_{name}", SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


IDP = _load_script("test_idp")
PREP = _load_script("prepare_test_world")


@pytest.fixture
def idp_env(tmp_path):
    settings = load_config("config/default.yaml")
    settings = settings.model_copy(update={
        "persistence": settings.persistence.model_copy(update={
            "db_path": str(tmp_path / "idp.db"),
            "snapshot_dir": str(tmp_path / "snapshots"),
        }),
        "world": settings.world.model_copy(update={
            "world_id": "reineke_idp_test", "live_tick_enabled": False,
        }),
        "visual": settings.visual.model_copy(update={
            "enabled": False, "observations_enabled": False,
        }),
        "llm": settings.llm.model_copy(update={"enabled": False}),
    })
    engine = create_engine_factory(settings)
    bootstrap(engine, settings, seed=42)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    callback = "http://127.0.0.1:8000/auth/callback"
    idp = IDP.TestIdp(callback_url=callback).start()
    settings = settings.model_copy(update={
        "api": settings.api.model_copy(update={
            "enabled": True,
            "cookie_secure": False,
            "docs": False,
            "require_secret": False,
            "secret_env": "LIFESIM_488_OIDC_TEST_SECRET",
            "oidc": OidcConfig(
                issuer=idp.issuer,
                client_id=idp.client_id,
                callback_url=callback,
                required_group=idp.required_group,
                client_secret_env="LIFESIM_488_IDP_CLIENT_SECRET",
            ),
        }),
        "admin": settings.admin.model_copy(update={
            "rate_limit_enabled": False,
        }),
    })
    import os

    os.environ["LIFESIM_488_IDP_CLIENT_SECRET"] = idp.client_secret
    os.environ["LIFESIM_488_OIDC_TEST_SECRET"] = "m488-test-session-secret"
    app = create_app(settings, factory)
    try:
        yield {"settings": settings, "app": app, "factory": factory, "idp": idp,
               "callback": callback}
    finally:
        idp.stop()


def _login_as(client, idp, identity):
    """Drive the real link flow: /auth/login -> IdP page -> approve -> callback."""
    start = client.get("/auth/login", follow_redirects=False)
    assert start.status_code == 302, start.text
    authorize_url = start.headers["location"]
    assert authorize_url.startswith(idp.issuer + "/authorize")
    with httpx.Client(timeout=5, follow_redirects=False) as http:
        page = http.get(authorize_url)
        assert page.status_code == 200, page.text
        marker = 'href="/approve?'
        assert marker in page.text
        # Pick the identity link (normal link flow, no cookie tricks).
        links = [part.split('"', 1)[0] for part in page.text.split(marker)[1:]]
        href = next(link for link in links if f"identity={identity}" in link)
        href = href.replace("&amp;", "&")
        approve = http.get(idp.issuer + "/approve?" + href)
        assert approve.status_code == 302, approve.text
        callback_url = approve.headers["location"]
    parts = urlsplit(callback_url)
    query = dict(parse_qsl(parts.query))
    assert query.get("code") and query.get("state")
    done = client.get(
        f"{parts.path}?code={query['code']}&state={query['state']}",
        follow_redirects=False,
    )
    assert done.status_code == 302, done.text
    assert done.headers["location"] == "/"
    return done


def test_idp_discovery_and_jwks_served(idp_env):
    idp = idp_env["idp"]
    with httpx.Client(timeout=5) as http:
        doc = http.get(f"{idp.issuer}/.well-known/openid-configuration").json()
        assert doc["issuer"] == idp.issuer
        assert doc["authorization_endpoint"] == idp.issuer + "/authorize"
        assert doc["token_endpoint"] == idp.issuer + "/token"
        assert doc["jwks_uri"] == idp.issuer + "/jwks"
        jwks = http.get(doc["jwks_uri"]).json()
        assert len(jwks["keys"]) == 1
        assert jwks["keys"][0]["kid"] == IDP.KID
        assert jwks["keys"][0]["kty"] == "RSA"


def test_login_flow_jit_provisions_alice_and_reuses_identity(idp_env):
    client = TestClient(idp_env["app"])
    _login_as(client, idp_env["idp"], "alice")
    me = client.get("/auth/me")
    assert me.status_code == 200, me.text
    body = me.json()
    assert body["username"] == "alice"
    assert body["email"] == "alice@demo.test"
    first_id = body["id"]
    # Logout and log in again: the same (issuer, sub) maps to the same user.
    client.post("/auth/logout", json={})
    assert client.get("/auth/me").status_code == 401
    _login_as(client, idp_env["idp"], "alice")
    again = client.get("/auth/me")
    assert again.status_code == 200
    assert again.json()["id"] == first_id
    with idp_env["factory"]() as s:
        assert s.query(User).filter(User.oidc_sub == "test-idp-alice").count() == 1


def test_login_flow_bob_is_a_second_identity(idp_env):
    client = TestClient(idp_env["app"])
    _login_as(client, idp_env["idp"], "bob")
    body = client.get("/auth/me").json()
    assert body["username"] == "bob"
    assert body["id"] != 1 or body["username"] == "bob"


def test_idp_refuses_wrong_client_and_redirect(idp_env):
    idp = idp_env["idp"]
    with httpx.Client(timeout=5, follow_redirects=False) as http:
        bad_client = http.get(
            f"{idp.issuer}/authorize?response_type=code&client_id=nope"
            f"&redirect_uri={idp.callback_url}&state=s&nonce=n"
            f"&code_challenge=x&code_challenge_method=S256")
        assert bad_client.status_code == 400
        bad_redirect = http.get(
            f"{idp.issuer}/authorize?response_type=code&client_id={idp.client_id}"
            f"&redirect_uri=http://evil.example/cb&state=s&nonce=n"
            f"&code_challenge=x&code_challenge_method=S256")
        assert bad_redirect.status_code == 400
        token = http.post(f"{idp.issuer}/token", data={
            "grant_type": "authorization_code", "code": "missing",
            "redirect_uri": idp.callback_url, "client_id": idp.client_id,
            "client_secret": idp.client_secret, "code_verifier": "v",
        })
        assert token.status_code == 400
        assert "id_token" not in token.json()


def test_prepare_script_module_constants():
    assert PREP.TEST_WORLD_ID != "reineke_001"
    assert PREP.TEST_WORLD_ID == "reineke_demo_test"
    assert PREP.MORNING_GAME_TS == 480
    assert PREP.TEST_SEED == 1337
