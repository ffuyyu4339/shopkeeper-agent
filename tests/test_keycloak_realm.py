import json
from pathlib import Path

REALM_CONFIG = Path("config/keycloak/shopkeeper-realm.json")


def _load_realm() -> dict:
    return json.loads(REALM_CONFIG.read_text())


def test_client_default_scopes_are_declared() -> None:
    realm = _load_realm()
    declared_scopes = {scope["name"] for scope in realm["clientScopes"]}

    for client in realm["clients"]:
        assert set(client.get("defaultClientScopes", [])) <= declared_scopes


def test_demo_user_has_complete_verified_profile() -> None:
    realm = _load_realm()
    demo_user = next(
        user for user in realm["users"] if user["username"] == "demo-analyst"
    )

    assert demo_user["emailVerified"] is True
    assert demo_user["email"]
    assert demo_user["firstName"]
    assert demo_user["lastName"]
    assert demo_user["credentials"][0]["temporary"] is True
