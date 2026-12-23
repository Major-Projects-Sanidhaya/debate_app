"""Sign in with Apple and Google: checking ID tokens, and Apple's token endpoints.

Only the provider's opaque user id is used. Names and email addresses are neither
requested nor stored.
"""

import asyncio
import hashlib
import secrets
import time
from typing import Any, Literal, NamedTuple

import httpx
import jwt
import structlog

from app.config import Settings

logger = structlog.get_logger(__name__)

Provider = Literal["apple", "google"]

APPLE_ISSUER = "https://appleid.apple.com"
# From https://appleid.apple.com/.well-known/openid-configuration and
# https://accounts.google.com/.well-known/openid-configuration
ISSUERS = {
    "apple": [APPLE_ISSUER],
    "google": ["https://accounts.google.com", "accounts.google.com"],
}
JWKS_URLS = {
    "apple": "https://appleid.apple.com/auth/keys",
    "google": "https://www.googleapis.com/oauth2/v3/certs",
}
HTTP_TIMEOUT_SECONDS = 5


class SignInError(Exception):
    """The ID token does not prove who the user is."""


class SignInUnavailable(Exception):
    """The provider is not configured, or could not be reached."""


class Identity(NamedTuple):
    provider: Provider
    subject: str
    client_id: str  # the one of our client ids the token was issued to


class IdentityService:
    def __init__(self, settings: Settings, *, jwks: Any = None, http: Any = None):
        self._settings = settings
        self._client_ids = {
            "apple": settings.apple_client_id_list,
            "google": settings.google_client_id_list,
        }
        self._jwks = jwks or {
            name: jwt.PyJWKClient(url, timeout=HTTP_TIMEOUT_SECONDS)
            for name, url in JWKS_URLS.items()
        }
        self._http = http or httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def verify(self, provider: Provider, id_token: str, nonce: str | None) -> Identity:
        client_ids = self._client_ids[provider]
        if not client_ids:
            raise SignInUnavailable(f"{provider} is not configured")
        try:
            # Blocking, and it only fetches when the key isn't cached.
            key = await asyncio.to_thread(
                self._jwks[provider].get_signing_key_from_jwt, id_token
            )
            claims = jwt.decode(
                id_token,
                key.key,
                algorithms=["RS256"],
                audience=client_ids,
                issuer=ISSUERS[provider],
                leeway=30,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except jwt.PyJWKClientConnectionError as exc:
            raise SignInUnavailable(str(exc)) from exc
        except jwt.PyJWTError as exc:
            raise SignInError(f"{type(exc).__name__}: {exc}") from exc

        # The client gives the provider the hash and us the original, so a token
        # that leaks elsewhere can't be used here. Google's native SDK has no nonce.
        expected = claims.get("nonce")
        if provider == "apple" or expected or nonce:
            given = hashlib.sha256((nonce or "").encode()).hexdigest()
            if not nonce or not secrets.compare_digest(str(expected).encode(), given.encode()):
                raise SignInError("nonce mismatch")

        audience = claims["aud"] if isinstance(claims["aud"], list) else [claims["aud"]]
        return Identity(provider, claims["sub"], next(a for a in audience if a in client_ids))

    # ------------------------------------------------- Apple's token endpoints

    async def apple_refresh_token(
        self, code: str, client_id: str, redirect_uri: str | None
    ) -> str | None:
        """Needed only to revoke the sign-in when the account is deleted. None if it
        can't be had: that must not keep anyone from signing in."""
        form = {"grant_type": "authorization_code", "code": code}
        if redirect_uri:
            form["redirect_uri"] = redirect_uri
        response = await self._apple("token", client_id, form)
        return response.json().get("refresh_token") if response else None

    async def revoke_apple(self, refresh_token: str, client_id: str) -> None:
        """Best effort: Apple being down must not keep anyone from deleting."""
        form = {"token": refresh_token, "token_type_hint": "refresh_token"}
        if await self._apple("revoke", client_id, form):
            logger.info("apple_token_revoked")

    async def _apple(self, endpoint: str, client_id: str, form: dict) -> httpx.Response | None:
        s = self._settings
        if not (s.apple_team_id and s.apple_key_id and s.apple_private_key):
            logger.error("apple_key_not_configured", endpoint=endpoint)
            return None
        now = int(time.time())
        try:
            client_secret = jwt.encode(
                {
                    "iss": s.apple_team_id,
                    "iat": now,
                    "exp": now + 300,
                    "aud": APPLE_ISSUER,
                    "sub": client_id,
                },
                s.apple_private_key.replace("\\n", "\n"),
                algorithm="ES256",
                headers={"kid": s.apple_key_id},
            )
            response = await self._http.post(
                f"{APPLE_ISSUER}/auth/{endpoint}",
                data={"client_id": client_id, "client_secret": client_secret, **form},
            )
            response.raise_for_status()
            return response
        except (httpx.HTTPError, jwt.PyJWTError, ValueError) as exc:
            # The exception text of a request has its URL but never its form.
            logger.error("apple_request_failed", endpoint=endpoint, error=repr(exc))
            return None
