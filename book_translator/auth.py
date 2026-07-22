from __future__ import annotations

import hmac
from dataclasses import dataclass
from typing import Any

import jwt
from jwt import PyJWKClient

from .platform_config import PlatformSettings


@dataclass(frozen=True)
class Principal:
    subject: str
    tenant_id: str
    roles: frozenset[str]

    def has_any_role(self, *roles: str) -> bool:
        return "platform_admin" in self.roles or bool(self.roles.intersection(roles))


def nested_claim(payload: dict[str, Any], path: str) -> Any:
    value: Any = payload
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


class Authenticator:
    def __init__(self, settings: PlatformSettings):
        self.settings = settings
        self._jwks = (
            PyJWKClient(settings.oidc_jwks_url or
                        f"{settings.oidc_issuer}/protocol/openid-connect/certs")
            if settings.auth_mode == "oidc" and settings.oidc_issuer else None
        )

    def authenticate(
        self,
        *,
        authorization: str | None,
        api_key: str | None,
        tenant_id: str | None,
        user_id: str | None,
    ) -> Principal:
        if self.settings.auth_mode == "oidc":
            return self._authenticate_oidc(authorization)
        if self.settings.auth_mode not in {"api_key", "disabled"}:
            raise ValueError(f"Unsupported AUTH_MODE: {self.settings.auth_mode}")
        if self.settings.auth_mode == "api_key" and self.settings.api_key:
            if not hmac.compare_digest(api_key or "", self.settings.api_key):
                raise PermissionError("Missing or invalid X-API-Key header")
        return Principal(
            subject=user_id or "local-user",
            tenant_id=tenant_id or "default",
            roles=frozenset({"tenant_admin", "operator", "viewer"}),
        )

    def _authenticate_oidc(self, authorization: str | None) -> Principal:
        if not authorization or not authorization.lower().startswith("bearer "):
            raise PermissionError("A Bearer token is required.")
        if not self._jwks or not self.settings.oidc_issuer or not self.settings.oidc_audience:
            raise RuntimeError("OIDC issuer and audience must be configured.")
        token = authorization.split(" ", 1)[1].strip()
        signing_key = self._jwks.get_signing_key_from_jwt(token)
        payload = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            audience=self.settings.oidc_audience,
            issuer=self.settings.oidc_issuer,
        )
        tenant = nested_claim(payload, self.settings.oidc_tenant_claim)
        roles = nested_claim(payload, self.settings.oidc_roles_claim) or []
        if not tenant:
            raise PermissionError("Token does not contain the configured tenant claim.")
        if isinstance(roles, str):
            roles = roles.split()
        return Principal(
            subject=str(payload.get("sub") or "unknown"),
            tenant_id=str(tenant),
            roles=frozenset(str(role) for role in roles),
        )
