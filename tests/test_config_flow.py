"""Test the Duke Energy config flow."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
import voluptuous_serialize
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import config_validation as cv
from pytest_homeassistant_custom_component.common import MockConfigEntry
from yarl import URL

# Importing the flow handler registers it in config_entries.HANDLERS["duke_energy"].
from custom_components.duke_energy.config_flow import (
    DukeEnergyOAuth2FlowHandler,
    mask_email,
)
from custom_components.duke_energy.const import (
    DEFAULT_POLL_TIMES,
    DOMAIN,
    MOBILE_REDIRECT_URI,
)
from custom_components.duke_energy.coordinator import MeterInfo

from .conftest import run_inline

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from homeassistant.core import HomeAssistant


def _make_id_token(claims: dict[str, Any] | None = None) -> str:
    """Build a minimal unsigned JWT."""
    header = (
        base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
        .rstrip(b"=")
        .decode()
    )
    default_claims = {
        "internal_identifier": "test-user-id",
        "email": "test@example.com",
        "exp": int(time.time()) + 3600,
    }
    if claims:
        default_claims.update(claims)
    payload = (
        base64.urlsafe_b64encode(json.dumps(default_claims).encode())
        .rstrip(b"=")
        .decode()
    )
    return f"{header}.{payload}.fakesig"


def _make_oauth_data(id_token: str | None = None) -> dict[str, Any]:
    """Build a token dict as HA OAuth2 flow would deliver it."""
    return {
        "auth_implementation": DOMAIN,
        "token": {
            "access_token": "test-access-token",
            "id_token": id_token or _make_id_token(),
            "refresh_token": "test-refresh-token",
            "token_type": "Bearer",
            "expires_in": 3600,
            "expires_at": time.time() + 3600,
        },
    }


_RESOLVE_EXTERNAL_DATA = (
    "custom_components.duke_energy.oauth.DukeEnergyOAuth2Implementation"
    ".async_resolve_external_data"
)


def _callback_url(authorize_url: str, **query: str) -> str:
    """Build Duke's callback URL using the state issued for this flow."""
    return str(
        URL(MOBILE_REDIRECT_URI).with_query(
            {"state": URL(authorize_url).query["state"], **query}
        )
    )


def _make_flow(
    hass: HomeAssistant, source: str = config_entries.SOURCE_USER
) -> DukeEnergyOAuth2FlowHandler:
    """
    Instantiate a flow handler with hass, handler, and context pre-filled.

    The flow manager normally sets ``flow.handler = domain`` when creating a
    flow via ``async_init``.  We set it manually here so that helper methods
    like ``_abort_if_unique_id_configured`` can look up existing entries.
    """
    flow = DukeEnergyOAuth2FlowHandler()
    flow.hass = hass
    flow.handler = DOMAIN
    flow.context = {"source": source}
    return flow


# ---------------------------------------------------------------------------
# Entry title masking
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("email", "expected"),
    [
        ("a@example.com", "•••@ex•••.com"),
        # 2 to 8 characters look the same.
        ("al@example.com", "al•••@ex•••.com"),
        ("abc@example.com", "ab•••@ex•••.com"),
        ("alex@example.com", "al•••@ex•••.com"),
        ("alexande@example.com", "al•••@ex•••.com"),
        ("alexander@example.com", "al•••er@ex•••.com"),
        # Two plus-addresses of one mailbox stay distinguishable.
        ("alex+power@example.com", "al•••er@ex•••.com"),
        ("alex+home@example.com", "al•••me@ex•••.com"),
        (" alex@example.com ", "al•••@ex•••.com"),
        # A personal domain can identify its owner, so it is masked too.
        ("alex@12345678.xyz", "al•••@12•••.xyz"),
        ("alex@mail.example.co.uk", "al•••@ma•••.uk"),
        ("alex@alexandersmith.com", "al•••@al•••.com"),
        ("alex@gmail.com", "al•••@gm•••.com"),
        ("alex@x.org", "al•••@x•••.org"),
        ("alex@localhost", ""),
        ("alex@.com", ""),
        ("not-an-email", ""),
        ("@example.com", ""),
        ("alex@", ""),
        ("", ""),
    ],
)
def test_mask_email(email: str, expected: str) -> None:
    """Local part and domain are masked; anything but an address gives nothing."""
    assert mask_email(email) == expected


# ---------------------------------------------------------------------------
# Business-logic tests for async_oauth_create_entry
# These call the method directly to test JWT parsing and abort conditions
# without needing to drive the full OAuth redirect machinery.
# ---------------------------------------------------------------------------


async def test_oauth_create_entry(
    hass: HomeAssistant,
    mock_setup_entry: AsyncMock,
) -> None:
    """async_oauth_create_entry takes user_id/email from the id_token and creates it."""
    flow = _make_flow(hass)
    result = await flow.async_oauth_create_entry(_make_oauth_data())

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "te•••@ex•••.com"
    # Unique ID is internal_identifier, not email — drives deduplication logic.
    assert flow.unique_id == "test-user-id"


@pytest.mark.parametrize("email", ["", "not-an-email"])
async def test_oauth_create_entry_title_without_usable_email(
    hass: HomeAssistant,
    mock_setup_entry: AsyncMock,
    email: str,
) -> None:
    """A claim that cannot be masked never reaches the title, nor does the user ID."""
    id_token = _make_id_token({"email": email})

    result = await _make_flow(hass).async_oauth_create_entry(_make_oauth_data(id_token))

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Duke Energy"


async def test_oauth_create_entry_aborts_on_missing_id_token(
    hass: HomeAssistant,
) -> None:
    """Missing id_token results in an oauth_error abort."""
    data = _make_oauth_data()
    del data["token"]["id_token"]

    result = await _make_flow(hass).async_oauth_create_entry(data)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "oauth_error"


async def test_oauth_create_entry_aborts_on_missing_user_id(
    hass: HomeAssistant,
) -> None:
    """id_token without internal_identifier results in oauth_error abort."""
    id_token = _make_id_token({"internal_identifier": ""})
    result = await _make_flow(hass).async_oauth_create_entry(_make_oauth_data(id_token))

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "oauth_error"


@pytest.mark.parametrize(
    "id_token",
    [
        "not-a-jwt",
        _make_id_token({"internal_identifier": 12345}),
        _make_id_token({"internal_identifier": None}),
    ],
    ids=["undecodable", "numeric_user_id", "null_user_id"],
)
async def test_oauth_create_entry_aborts_on_unusable_claims(
    hass: HomeAssistant,
    id_token: str,
) -> None:
    """An undecodable token or a non-string user ID aborts, not crashes."""
    result = await _make_flow(hass).async_oauth_create_entry(_make_oauth_data(id_token))

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "oauth_error"


async def test_oauth_create_entry_ignores_non_string_email(
    hass: HomeAssistant,
    mock_setup_entry: AsyncMock,
) -> None:
    """A non-string email claim falls back to the generic title."""
    id_token = _make_id_token({"email": None})

    result = await _make_flow(hass).async_oauth_create_entry(_make_oauth_data(id_token))

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Duke Energy"


async def test_unusable_id_token_from_exchange_aborts(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
) -> None:
    """A token response without an id_token aborts instead of 'Unknown error'."""
    token = _make_oauth_data()["token"]
    del token["id_token"]

    # Patch the base exchange so the implementation's own id_token check runs.
    with patch(
        "homeassistant.helpers.config_entry_oauth2_flow"
        ".LocalOAuth2ImplementationWithPkce.async_resolve_external_data",
        return_value=token,
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "auth"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"code": "auth-code", "state": "state"}
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"])

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "oauth_error"


# ---------------------------------------------------------------------------
# Flow-manager tests — drive the full async_init / async_configure path so
# deduplication, result-dict shape, and the reauth success path are covered.
# ---------------------------------------------------------------------------


async def test_abort_if_already_configured(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
    mock_setup_entry: AsyncMock,
) -> None:
    """Second setup for the same account aborts as already_configured."""
    existing = MockConfigEntry(
        domain=DOMAIN,
        unique_id="test-user-id",
        title="te•••@ex•••.com",
        version=2,
        minor_version=2,
        data=_make_oauth_data(),
    )
    existing.add_to_hass(hass)

    with patch(
        "custom_components.duke_energy.oauth.DukeEnergyOAuth2Implementation.async_resolve_external_data",
        return_value=_make_oauth_data()["token"],
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        assert result["type"] is FlowResultType.MENU
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "auth"}
        )
        assert result["type"] is FlowResultType.EXTERNAL_STEP

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"code": "auth-code", "state": "state"}
        )
        assert result["type"] is FlowResultType.EXTERNAL_STEP_DONE

        result = await hass.config_entries.flow.async_configure(result["flow_id"])

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reauth_success(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
    mock_setup_entry: AsyncMock,
) -> None:
    """Reauth with the matching account updates the entry: reauth_successful."""
    existing = MockConfigEntry(
        domain=DOMAIN,
        unique_id="test-user-id",
        title="te•••@ex•••.com",
        version=2,
        minor_version=2,
        data=_make_oauth_data(),
    )
    existing.add_to_hass(hass)

    with patch(
        "custom_components.duke_energy.oauth.DukeEnergyOAuth2Implementation.async_resolve_external_data",
        return_value=_make_oauth_data()["token"],
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={
                "source": config_entries.SOURCE_REAUTH,
                "entry_id": existing.entry_id,
            },
            data=existing.data,
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "reauth_confirm"

        # Submit the confirm form — advances to the sign-in menu.
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        assert result["type"] is FlowResultType.MENU
        assert result["step_id"] == "pick_method"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "auth"}
        )
        assert result["type"] is FlowResultType.EXTERNAL_STEP

        # Simulate the OAuth redirect callback.
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"code": "auth-code", "state": "state"}
        )
        assert result["type"] is FlowResultType.EXTERNAL_STEP_DONE

        # Final step: resolve token → async_oauth_create_entry → update entry.
        result = await hass.config_entries.flow.async_configure(result["flow_id"])

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"


# ---------------------------------------------------------------------------
# Manual sign-in — the user pastes Duke's callback URL into the form.
# ---------------------------------------------------------------------------


async def _start_manual(hass: HomeAssistant) -> dict:
    """Start a user flow and pick the manual sign-in from the menu."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["auth", "auth_manual"]
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "auth_manual"}
    )


async def test_manual_paste_creates_entry(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
    mock_setup_entry: AsyncMock,
) -> None:
    """Pasting the callback URL completes a fresh setup."""
    with patch(
        _RESOLVE_EXTERNAL_DATA, return_value=_make_oauth_data()["token"]
    ) as mock_resolve:
        result = await _start_manual(hass)
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "auth_manual"
        authorize_url = result["description_placeholders"]["authorize_url"]

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"callback_url": _callback_url(authorize_url, code="auth-code")},
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "te•••@ex•••.com"
    # Same shape the OAuth callback view would have handed the flow.
    external_data = mock_resolve.call_args.args[0]
    assert external_data["code"] == "auth-code"
    assert external_data["state"]["redirect_uri"] == MOBILE_REDIRECT_URI


async def test_manual_reuses_authorize_url_after_error(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
    mock_setup_entry: AsyncMock,
) -> None:
    """A rejected paste re-shows the same authorize URL (same PKCE challenge)."""
    result = await _start_manual(hass)
    authorize_url = result["description_placeholders"]["authorize_url"]

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"callback_url": "not a url"}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["description_placeholders"]["authorize_url"] == authorize_url


async def test_manual_paste_rejects_authorization_error(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
    mock_setup_entry: AsyncMock,
) -> None:
    """Duke returning access_denied is reported on the form, not a crash."""
    result = await _start_manual(hass)
    authorize_url = result["description_placeholders"]["authorize_url"]

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"callback_url": _callback_url(authorize_url, error="access_denied")},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "authorize_rejected"}


async def test_manual_paste_rejects_wrong_state(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
    mock_setup_entry: AsyncMock,
) -> None:
    """A URL from another sign-in attempt is rejected instead of exchanged."""
    result = await _start_manual(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            "callback_url": str(
                URL(MOBILE_REDIRECT_URI).with_query(
                    {"code": "auth-code", "state": "stale"}
                )
            )
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "state_mismatch"}


async def test_manual_paste_rejects_missing_code(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
    mock_setup_entry: AsyncMock,
) -> None:
    """A URL without a code is rejected with a copy-the-address message."""
    result = await _start_manual(hass)
    authorize_url = result["description_placeholders"]["authorize_url"]

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"callback_url": _callback_url(authorize_url)}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_callback_url"}


@pytest.mark.parametrize(
    "url", ["https://www.duke-energy.com/home", "https://duke-energy.com/home"]
)
async def test_manual_paste_rejects_public_site(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
    mock_setup_entry: AsyncMock,
    url: str,
) -> None:
    """Landing on Duke's public website is a rejected sign-in, not a bad paste."""
    result = await _start_manual(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"callback_url": url}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "authorize_rejected"}


async def test_reauth_manual_paste(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
    mock_setup_entry: AsyncMock,
) -> None:
    """Reauth offers the same menu and completes through the manual path."""
    existing = MockConfigEntry(
        domain=DOMAIN,
        unique_id="test-user-id",
        title="te•••@ex•••.com",
        version=2,
        minor_version=2,
        data=_make_oauth_data(),
    )
    existing.add_to_hass(hass)

    with patch(_RESOLVE_EXTERNAL_DATA, return_value=_make_oauth_data()["token"]):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={
                "source": config_entries.SOURCE_REAUTH,
                "entry_id": existing.entry_id,
            },
            data=existing.data,
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        assert result["type"] is FlowResultType.MENU

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "auth_manual"}
        )
        authorize_url = result["description_placeholders"]["authorize_url"]
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"callback_url": _callback_url(authorize_url, code="auth-code")},
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"


# ---------------------------------------------------------------------------
# Options flow — per-meter cost-entity selection.
# ---------------------------------------------------------------------------


@contextmanager
def _patch_price_validation(*, has_lts: bool) -> Iterator[None]:
    """Patch the options flow's LTS lookup used by _entity_usable_for_price."""
    recorder = Mock()
    recorder.async_add_executor_job = AsyncMock(side_effect=run_inline)
    with (
        patch(
            "custom_components.duke_energy.config_flow.get_instance",
            return_value=recorder,
        ),
        patch(
            "custom_components.duke_energy.config_flow.list_statistic_ids",
            return_value=[{"statistic_id": "x"}] if has_lts else [],
        ),
    ):
        yield


def _entry_with_meters(hass: HomeAssistant, meters: dict) -> MockConfigEntry:
    """Add an entry whose runtime coordinator reports the given meters."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="test-user-id",
        title="te•••@ex•••.com",
        version=2,
        minor_version=2,
        data=_make_oauth_data(),
        state=ConfigEntryState.LOADED,
    )
    entry.add_to_hass(hass)
    entry.runtime_data = _mock_coordinator(meters)
    return entry


def _mock_coordinator(meters: dict) -> Mock:
    """Return a stand-in coordinator reporting the given meters."""
    coordinator = Mock()
    coordinator.meter_info = meters
    coordinator.async_rebuild_costs = AsyncMock()
    coordinator.async_update_costs = AsyncMock()
    return coordinator


def _mock_unloaded(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Put the entry in the state HA leaves it in after an unload."""
    entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
    del entry.runtime_data


_ELECTRIC_METER = {"123": MeterInfo("ELECTRIC", "src-1")}


async def _menu_select(
    hass: HomeAssistant,
    flow_id: str,
    value: str,
    *,
    poll_times: Sequence[str] = DEFAULT_POLL_TIMES,
) -> dict:
    """Submit the first form: the poll times and a meter (or Save)."""
    fields = ("first_poll", "second_poll", "third_poll")
    return await hass.config_entries.options.async_configure(
        flow_id,
        {
            "poll_schedule": dict(zip(fields, poll_times, strict=True)),
            "cost_tracking": {"meter": value},
        },
    )


async def _configure_meter(hass: HomeAssistant, flow_id: str, user_input: dict) -> dict:
    """Submit the per-meter cost-source sub-step."""
    return await hass.config_entries.options.async_configure(flow_id, user_input)


async def _save(
    hass: HomeAssistant,
    flow_id: str,
    *,
    backfill: bool = False,
    poll_times: Sequence[str] = DEFAULT_POLL_TIMES,
) -> dict:
    """Pick Save on the first form and submit the save sub-step."""
    result = await _menu_select(hass, flow_id, "save", poll_times=poll_times)
    assert result["step_id"] == "save"
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"backfill_cost": backfill}
    )


async def _finish_progress(hass: HomeAssistant, result: dict) -> dict:
    """
    Let a rebuild's progress step finish and return the flow's next result.

    The mocked rebuild completes before the progress step is shown, which also
    guards against a done task restarting the rebuild in a loop.
    """
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    assert result["step_id"] == "rebuild"
    await hass.async_block_till_done()
    return await hass.config_entries.options.async_configure(result["flow_id"])


async def test_options_flow_saves_sensor_mode(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
) -> None:
    """Sensor mode with a usable price entity stores structured cost_meters."""
    entry = _entry_with_meters(hass, _ELECTRIC_METER)

    with _patch_price_validation(has_lts=True):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "init"

        result = await _menu_select(hass, result["flow_id"], "123")
        assert result["step_id"] == "meter"
        result = await _configure_meter(
            hass,
            result["flow_id"],
            {"mode": "sensor", "entity_id": "sensor.price"},
        )
        # Returns to the menu; now save.
        assert result["step_id"] == "init"
        result = await _save(hass, result["flow_id"])

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["cost_meters"] == {
        "123": {"mode": "sensor", "entity_id": "sensor.price"}
    }
    assert entry.options["backfill_cost"] is False


async def test_options_flow_saves_static_mode(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
) -> None:
    """Static mode stores the fixed rate; no price entity required."""
    entry = _entry_with_meters(hass, _ELECTRIC_METER)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await _menu_select(hass, result["flow_id"], "123")
    result = await _configure_meter(
        hass, result["flow_id"], {"mode": "static", "price": 0.1874}
    )
    assert result["step_id"] == "init"
    result = await _save(hass, result["flow_id"])

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["cost_meters"] == {"123": {"mode": "static", "price": 0.1874}}
    # Applied at once from stored usage, not at the next poll.
    await hass.async_block_till_done()
    entry.runtime_data.async_update_costs.assert_awaited_once()
    entry.runtime_data.async_rebuild_costs.assert_not_called()


async def test_options_flow_off_mode(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
) -> None:
    """Off mode records an explicit disable for the meter."""
    entry = _entry_with_meters(hass, _ELECTRIC_METER)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await _menu_select(hass, result["flow_id"], "123")
    result = await _configure_meter(hass, result["flow_id"], {"mode": "off"})
    result = await _save(hass, result["flow_id"])

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["cost_meters"] == {"123": {"mode": "off"}}


async def test_options_flow_sensor_mode_rejects_unusable_entity(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
) -> None:
    """Sensor mode with an unusable entity re-shows the meter form with an error."""
    entry = _entry_with_meters(hass, _ELECTRIC_METER)

    with _patch_price_validation(has_lts=False):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await _menu_select(hass, result["flow_id"], "123")
        result = await _configure_meter(
            hass,
            result["flow_id"],
            {"mode": "sensor", "entity_id": "sensor.price"},
        )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "meter"
    assert result["errors"] == {"base": "no_price_data"}


async def test_options_flow_sensor_mode_requires_entity(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
) -> None:
    """Sensor mode with no entity selected errors rather than saving."""
    entry = _entry_with_meters(hass, _ELECTRIC_METER)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await _menu_select(hass, result["flow_id"], "123")
    result = await _configure_meter(hass, result["flow_id"], {"mode": "sensor"})

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "entity_required"}


async def test_options_flow_static_mode_requires_positive_price(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
) -> None:
    """Static mode rejects a non-positive rate."""
    entry = _entry_with_meters(hass, _ELECTRIC_METER)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await _menu_select(hass, result["flow_id"], "123")
    result = await _configure_meter(
        hass, result["flow_id"], {"mode": "static", "price": 0}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_price"}


async def test_options_flow_state_only_entity_allowed(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
) -> None:
    """A sensor with no LTS but a numeric current state is accepted."""
    entry = _entry_with_meters(hass, _ELECTRIC_METER)
    hass.states.async_set("sensor.price", "0.12")

    with _patch_price_validation(has_lts=False):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await _menu_select(hass, result["flow_id"], "123")
        result = await _configure_meter(
            hass,
            result["flow_id"],
            {"mode": "sensor", "entity_id": "sensor.price"},
        )
        result = await _save(hass, result["flow_id"])

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["cost_meters"] == {
        "123": {"mode": "sensor", "entity_id": "sensor.price"}
    }


async def test_options_flow_backfill_rebuilds_costs(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
) -> None:
    """Backfill saves the settings, rebuilds in place, and needs no reload."""
    entry = _entry_with_meters(hass, _ELECTRIC_METER)
    rebuild = entry.runtime_data.async_rebuild_costs

    async def _check_saved_first() -> None:
        assert entry.options["cost_meters"] == {
            "123": {"mode": "static", "price": 0.15}
        }

    rebuild.side_effect = _check_saved_first

    with patch.object(hass.config_entries, "async_schedule_reload") as mock_reload:
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await _menu_select(hass, result["flow_id"], "123")
        result = await _configure_meter(
            hass, result["flow_id"], {"mode": "static", "price": 0.15}
        )
        result = await _save(hass, result["flow_id"], backfill=True)
        result = await _finish_progress(hass, result)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    rebuild.assert_awaited_once()
    entry.runtime_data.async_update_costs.assert_not_called()
    mock_reload.assert_not_called()
    assert entry.options["backfill_cost"] is False


async def test_options_flow_backfill_failure_reported(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
) -> None:
    """A failed rebuild returns to the save step with an error; retry works."""
    entry = _entry_with_meters(hass, _ELECTRIC_METER)
    rebuild = entry.runtime_data.async_rebuild_costs

    async def _fail() -> None:
        msg = "no price"
        raise ValueError(msg)

    rebuild.side_effect = _fail

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await _menu_select(hass, result["flow_id"], "123")
    result = await _configure_meter(
        hass, result["flow_id"], {"mode": "static", "price": 0.15}
    )
    result = await _save(hass, result["flow_id"], backfill=True)
    result = await _finish_progress(hass, result)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "save"
    assert result["errors"] == {"base": "cost_rebuild_failed"}
    # The settings were saved before the rebuild started.
    assert entry.options["cost_meters"] == {"123": {"mode": "static", "price": 0.15}}

    rebuild.side_effect = None
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"backfill_cost": True}
    )
    result = await _finish_progress(hass, result)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert rebuild.await_count == 2


async def test_options_flow_backfill_cancelled_by_unload(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
) -> None:
    """An unload cancels the rebuild; a retry waits for the entry to load."""
    entry = _entry_with_meters(hass, _ELECTRIC_METER)
    rebuild = entry.runtime_data.async_rebuild_costs

    async def _hang() -> None:
        await asyncio.Event().wait()

    rebuild.side_effect = _hang

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await _menu_select(hass, result["flow_id"], "123")
    result = await _configure_meter(
        hass, result["flow_id"], {"mode": "static", "price": 0.15}
    )
    result = await _save(hass, result["flow_id"], backfill=True)
    assert result["type"] is FlowResultType.SHOW_PROGRESS

    await entry._async_process_on_unload(hass)
    _mock_unloaded(hass, entry)
    result = await _finish_progress(hass, result)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "save"
    assert result["errors"] == {"base": "cost_rebuild_not_loaded"}

    # Retrying before the entry has loaded again reports the same.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"backfill_cost": True}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cost_rebuild_not_loaded"}

    # Once reloaded, the retry runs on the new coordinator.
    entry.runtime_data = _mock_coordinator(_ELECTRIC_METER)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"backfill_cost": True}
    )
    result = await _finish_progress(hass, result)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry.runtime_data.async_rebuild_costs.assert_awaited_once()


async def test_options_flow_save_while_not_loaded(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
) -> None:
    """Saving without backfill while unloaded keeps the settings for setup."""
    entry = _entry_with_meters(hass, _ELECTRIC_METER)
    coordinator = entry.runtime_data

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await _menu_select(hass, result["flow_id"], "123")
    result = await _configure_meter(
        hass, result["flow_id"], {"mode": "static", "price": 0.15}
    )
    _mock_unloaded(hass, entry)
    result = await _save(hass, result["flow_id"])

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["cost_meters"] == {"123": {"mode": "static", "price": 0.15}}
    coordinator.async_update_costs.assert_not_called()


async def test_options_flow_aborts_while_not_loaded(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
) -> None:
    """An entry that is not loaded has no meters to list: abort."""
    entry = _entry_with_meters(hass, _ELECTRIC_METER)
    _mock_unloaded(hass, entry)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_loaded"


async def test_options_flow_records_reenabled_meter(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
) -> None:
    """Turning a meter back on is recorded; changing a tracked meter is not."""
    entry = _entry_with_meters(hass, _ELECTRIC_METER)
    hass.config_entries.async_update_entry(
        entry, options={"cost_meters": {"123": {"mode": "off"}}}
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await _menu_select(hass, result["flow_id"], "123")
    result = await _configure_meter(
        hass, result["flow_id"], {"mode": "static", "price": 0.15}
    )
    result = await _save(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["cost_reenabled"] == ["123"]

    # A price change on a tracked meter keeps the pending re-enable as is.
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "cost_reenabled": []}
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await _menu_select(hass, result["flow_id"], "123")
    result = await _configure_meter(
        hass, result["flow_id"], {"mode": "static", "price": 0.20}
    )
    result = await _save(hass, result["flow_id"])
    assert entry.options["cost_reenabled"] == []


async def test_options_flow_aborts_without_meters(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
) -> None:
    """An account with no supported meters has nothing to price: abort."""
    entry = _entry_with_meters(hass, {})

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_meters"


def _shown_poll_times(result: dict) -> list[str]:
    """Return the times the first form's poll schedule dropdowns show."""
    fields = voluptuous_serialize.convert(
        result["data_schema"], custom_serializer=cv.custom_serializer
    )
    poll_schedule = next(field for field in fields if field["name"] == "poll_schedule")
    return [field["default"] for field in poll_schedule["schema"]]


async def test_options_flow_saves_poll_times(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
) -> None:
    """Poll times are stored sorted and the next poll is re-armed."""
    entry = _entry_with_meters(hass, _ELECTRIC_METER)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert _shown_poll_times(result) == ["09:00", "14:00", "19:00"]
    result = await _save(
        hass, result["flow_id"], poll_times=["20:00", "06:00", "13:00"]
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["poll_times"] == ["06:00", "13:00", "20:00"]
    entry.runtime_data.async_reschedule.assert_called_once()


async def test_options_flow_poll_times_kept_across_meter_edit(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
) -> None:
    """Times submitted with a meter pick are shown again on return."""
    entry = _entry_with_meters(hass, _ELECTRIC_METER)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await _menu_select(
        hass, result["flow_id"], "123", poll_times=["20:00", "06:00", "13:00"]
    )
    assert result["step_id"] == "meter"
    result = await _configure_meter(hass, result["flow_id"], {"mode": "off"})

    assert result["step_id"] == "init"
    assert _shown_poll_times(result) == ["06:00", "13:00", "20:00"]


@pytest.mark.parametrize(
    "times",
    [["06:00", "07:00", "12:00"], ["12:00", "06:00", "12:00"]],
    ids=["too-close", "duplicate"],
)
async def test_options_flow_rejects_close_poll_times(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
    times: list[str],
) -> None:
    """Poll times under 2 hours apart are refused on the first form."""
    entry = _entry_with_meters(hass, _ELECTRIC_METER)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await _menu_select(hass, result["flow_id"], "123", poll_times=times)

    assert result["step_id"] == "init"
    assert result["errors"] == {"base": "poll_times_too_close"}
    # The form keeps the rejected picks so they can be corrected.
    assert _shown_poll_times(result) == times


async def test_options_flow_default_poll_times_not_stored(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
) -> None:
    """Going back to the default schedule drops the stored poll times."""
    entry = _entry_with_meters(hass, _ELECTRIC_METER)
    hass.config_entries.async_update_entry(
        entry, options={"poll_times": ["06:00", "12:00", "18:00"]}
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert _shown_poll_times(result) == ["06:00", "12:00", "18:00"]
    result = await _save(hass, result["flow_id"], poll_times=DEFAULT_POLL_TIMES)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert "poll_times" not in entry.options


@pytest.mark.parametrize(
    ("service_type", "unit"),
    [("ELECTRIC", "$/kWh"), ("GAS", "$/CCF")],
)
async def test_options_flow_price_unit_follows_service_type(
    recorder_mock: object,
    enable_custom_integrations: object,
    hass: HomeAssistant,
    service_type: str,
    unit: str,
) -> None:
    """A meter's price is asked for per its usage unit."""
    entry = _entry_with_meters(hass, {"123": MeterInfo(service_type, "src-1")})

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await _menu_select(hass, result["flow_id"], "123")

    assert result["step_id"] == "meter"
    assert result["description_placeholders"]["unit"] == unit
