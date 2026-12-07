"""OAuth2 implementation for Duke Energy."""

from __future__ import annotations

import logging
import secrets
import time
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import jwt
from homeassistant.helpers.config_entry_oauth2_flow import (
    LocalOAuth2ImplementationWithPkce,
)

if TYPE_CHECKING:
    from aiohttp import ClientResponseError
    from homeassistant.core import HomeAssistant

from .const import (
    AUTH0_CLIENT,
    DOMAIN,
    MOBILE_REDIRECT_URI,
    OAUTH2_AUTHORIZE,
    OAUTH2_CLIENT_ID,
    OAUTH2_SCOPES,
    OAUTH2_TOKEN,
)

_LOGGER = logging.getLogger(__name__)


def is_rejected_refresh(err: ClientResponseError) -> bool:
    """
    Return whether a failed token refresh means the sign-in is no longer valid.

    A 4xx is Auth0 rejecting the refresh token: reauth. The exceptions are
    408 and 429, which describe a busy endpoint rather than a bad token; they
    and a 5xx are worth retrying. Setup and polling both decide by this.
    """
    return (
        HTTPStatus.BAD_REQUEST <= err.status < HTTPStatus.INTERNAL_SERVER_ERROR
        and err.status not in (HTTPStatus.REQUEST_TIMEOUT, HTTPStatus.TOO_MANY_REQUESTS)
    )


class InvalidIdTokenError(ValueError):
    """
    A token response's id_token is missing or unusable.

    A ValueError, so setup and api.py treat it as an auth failure (reauth);
    the config flow catches it to abort instead of failing unhandled.
    """


class DukeEnergyOAuth2Implementation(LocalOAuth2ImplementationWithPkce):
    """Duke Energy OAuth2 implementation using mobile app credentials."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the Duke Energy OAuth2 implementation."""
        super().__init__(
            hass,
            domain=DOMAIN,
            client_id=OAUTH2_CLIENT_ID,
            client_secret="",  # PKCE flow doesn't need a client secret
            authorize_url=OAUTH2_AUTHORIZE,
            token_url=OAUTH2_TOKEN,
        )
        # One per instance, like the PKCE verifier: a sign-in flow keeps its
        # instance from the authorize URL to the code exchange, where the
        # id_token must carry this nonce back (_check_nonce).
        self._nonce = secrets.token_urlsafe(32)

    @property
    def name(self) -> str:
        """Return the name of the implementation."""
        return "Duke Energy"

    @property
    def redirect_uri(self) -> str:
        """Return the redirect URI for Duke Energy mobile app OAuth flow."""
        return MOBILE_REDIRECT_URI

    @property
    def extra_authorize_data(self) -> dict:
        """Extra data for the authorize request."""
        data = {
            "scope": " ".join(OAUTH2_SCOPES),
            "auth0Client": AUTH0_CLIENT,
            "nonce": self._nonce,
        }
        data.update(super().extra_authorize_data)
        return data

    async def async_resolve_external_data(self, external_data: Any) -> dict:
        """Resolve external data to tokens, checking and adjusting the id_token."""
        token = self._adjust_token_expiry(
            await super().async_resolve_external_data(external_data)
        )
        self._check_nonce(token["id_token"])
        return token

    async def async_refresh_token(self, token: dict) -> dict:
        """Refresh tokens, adjusting expiry for id_token."""
        new_token = await super().async_refresh_token(token)
        return self._adjust_token_expiry(new_token)

    def _check_nonce(self, id_token: str) -> None:
        """
        Reject an id_token not issued for this sign-in's authorize request.

        Auth0 echoes the authorize request's nonce in the id_token from the
        code exchange. Refreshed id_tokens do not carry it, so refreshes are
        not checked.

        Raises:
            InvalidIdTokenError: If the nonce is missing or does not match.

        """
        nonce = jwt.decode(id_token, options={"verify_signature": False}).get("nonce")
        if not isinstance(nonce, str) or not secrets.compare_digest(
            nonce.encode(), self._nonce.encode()
        ):
            msg = "id_token nonce does not match this sign-in"
            raise InvalidIdTokenError(msg)

    def _adjust_token_expiry(self, token: dict) -> dict:
        """
        Adjust expires_at/expires_in based on id_token's exp claim.

        Duke Energy's id_token expires much sooner (30 min) than the access_token
        (24 hours). Since we need the id_token to exchange for Duke Energy API
        tokens, we must refresh before the id_token expires.

        Raises:
            InvalidIdTokenError: If id_token is missing or cannot be decoded.

        """
        id_token = token.get("id_token")
        if not id_token:
            msg = "No id_token in token response"
            raise InvalidIdTokenError(msg)

        try:
            payload = jwt.decode(id_token, options={"verify_signature": False})
        except jwt.DecodeError as err:
            msg = f"Failed to decode id_token: {err}"
            raise InvalidIdTokenError(msg) from err

        exp = payload.get("exp")
        if not exp:
            msg = "No exp claim in id_token"
            raise InvalidIdTokenError(msg)

        # Set expires_at to the id_token's expiry time
        token["expires_at"] = float(exp)
        # Compute expires_in from current time
        token["expires_in"] = int(exp - time.time())

        _LOGGER.debug(
            "Adjusted token expiry to id_token exp: expires_in=%s seconds",
            token["expires_in"],
        )

        return token
