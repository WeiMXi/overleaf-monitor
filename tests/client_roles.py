"""Exercise client-only authorization without contacting an identity provider."""
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from auth import KeycloakAuth, KeycloakConfig, _b64url_encode


def main():
    with TemporaryDirectory() as folder, patch.dict("os.environ", {
        "KEYCLOAK_ENABLED": "1", "KEYCLOAK_ISSUER": "https://id.example.org",
        "KEYCLOAK_CLIENT_ID": "demo", "KEYCLOAK_REQUIRED_CLIENT_ROLE": "member",
        "KEYCLOAK_ADMIN_ROLE": "manager", "ALLOW_SELF_REGISTRATION": "1",
        "KEYCLOAK_ADMIN_USERS": "alice", "PUBLIC_BASE_URL": "https://example.org",
    }):
        auth = KeycloakAuth(KeycloakConfig.from_env(), Path(folder))
        endpoints = dict(authorization_endpoint="https://id.example.org/login",
                         token_endpoint="https://id.example.org/token",
                         userinfo_endpoint="https://id.example.org/me")
        with patch.object(auth, "_endpoints", return_value=endpoints):
            for roles, expected in [([], None), (["member"], "user"), (["manager"], "admin"),
                                    (["member"], "user"), (["other"], None)]:
                claims = {"roles": ["manager"], "realm_access": {"roles": ["manager"]},
                          "resource_access": {"other": {"roles": ["manager"]}, "demo": {"roles": roles}}}
                token = "mock." + _b64url_encode(json.dumps(claims).encode()) + ".mock"
                responses = [io.BytesIO(json.dumps({"access_token": token}).encode()),
                             io.BytesIO(b'{"sub":"test","preferred_username":"alice"}')]
                state = parse_qs(urlsplit(auth.start_login("example.org")).query)["state"][0]
                with patch("urllib.request.urlopen", side_effect=responses):
                    user, error, _ = auth.finish_login("test", state)
                assert (user or {}).get("role") == expected, (roles, error)
                assert bool(error) == (expected is None)
        print("Client role checks passed")


if __name__ == "__main__":
    main()
