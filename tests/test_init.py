"""Tests for Duke Energy async_setup_entry and async_unload_entry."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock, patch

import pytest
from aiodukeenergy_co import DukeEnergyAuthError
from aiohttp import ClientError, ClientResponseError
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    OAuth2TokenRequestConnectionError,
    OAuth2TokenRequestReauthError,
    OAuth2TokenRequestTransientError,
)
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.config_entry_oauth2_flow import OAuth2Session
from pytest_homeassistant.common import MockConfigEntry

from custom_components.duke_energy import (
    async_migrate_entry,
    async_remove_config_entry_device,
    async_remove_entry,
    async_setup,
    async_setup_entry,
)
from custom_components.duke_energy.api import DukeEnergyAuth
from custom_components.duke_energy.const import DOMAIN
from custom_components.duke_energy.coordinator import DukeEnergyCoordinator, MeterInfo
from custom_components.duke_energy.oauth import (
    DukeEnergyOAuth2Implementation,
    InvalidIdTokenError,
)

from .conftest import _make_id_token, run_inline

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


def _rejected_refresh(status: int = 401) -> OAuth2TokenRequestReauthError:
    """Return the error HA raises when Auth0 rejects the refresh token."""
    return OAuth2TokenRequestReauthError(
        request_info=Mock(), status=status, domain=DOMAIN
    )


def _transient_refresh(status: int) -> OAuth2TokenRequestTransientError:
    """Return the error HA raises for a busy or failing Auth0 endpoint."""
    return OAuth2TokenRequestTransientError(
        request_info=Mock(), status=status, domain=DOMAIN
    )


async def test_setup_entry(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_recorder: object,
) -> None:
    """async_setup_entry wires auth → client → coordinator and returns True."""
    mock_config_entry.add_to_hass(hass)
    mock_config_entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)

    with (
        patch(
            "custom_components.duke_energy.DukeEnergyAuth", autospec=True
        ) as mock_auth_cls,
        patch(
            "custom_components.duke_energy.DukeEnergy", autospec=True
        ) as mock_client_cls,
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.async_get_config_entry_implementation",
            return_value=AsyncMock(),
        ),
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.OAuth2Session.async_ensure_token_valid",
            return_value=None,
        ),
        patch(
            "custom_components.duke_energy.coordinator.DukeEnergyCoordinator.async_discover_meters",
            new_callable=AsyncMock,
        ) as mock_discover,
        patch(
            "custom_components.duke_energy.coordinator.DukeEnergyCoordinator.async_refresh",
            new_callable=AsyncMock,
        ) as mock_refresh,
    ):
        # Forwarding the sensor platform requires the setup lock, which the
        # config entries manager holds during a real setup.
        async with mock_config_entry.setup_lock:
            result = await async_setup_entry(hass, mock_config_entry)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert result is True

    # Setup blocks only on discovery; the first refresh runs in the background.
    mock_discover.assert_awaited_once()
    mock_refresh.assert_awaited_once()

    # DukeEnergyAuth receives the aiohttp ClientSession and an OAuth2Session
    mock_auth_cls.assert_called_once()
    _, oauth_session_arg = mock_auth_cls.call_args.args
    assert isinstance(oauth_session_arg, OAuth2Session)

    # DukeEnergy client receives the auth instance
    mock_client_cls.assert_called_once_with(mock_auth_cls.return_value)

    # Coordinator is stored on the entry
    assert isinstance(mock_config_entry.runtime_data, DukeEnergyCoordinator)


async def test_setup_entry_raises_on_missing_token(
    hass: HomeAssistant,
) -> None:
    """async_setup_entry raises ConfigEntryAuthFailed with no token (v1 entry)."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        minor_version=3,
        data={},  # no "token" key
    )
    entry.add_to_hass(hass)

    with pytest.raises(ConfigEntryAuthFailed):
        await async_setup_entry(hass, entry)


async def test_setup_entry_raises_on_token_validation_failure(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """async_setup_entry raises ConfigEntryAuthFailed when Auth0 rejects the refresh."""
    mock_config_entry.add_to_hass(hass)

    with (
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.async_get_config_entry_implementation",
            return_value=AsyncMock(),
        ),
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.OAuth2Session.async_ensure_token_valid",
            side_effect=_rejected_refresh(),
        ),
        pytest.raises(ConfigEntryAuthFailed),
    ):
        await async_setup_entry(hass, mock_config_entry)


async def test_setup_entry_unusable_id_token_starts_reauth(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A refreshed token without a usable id_token is an auth failure, not a retry."""
    mock_config_entry.add_to_hass(hass)

    with (
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.async_get_config_entry_implementation",
            return_value=AsyncMock(),
        ),
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.OAuth2Session.async_ensure_token_valid",
            side_effect=InvalidIdTokenError("No id_token in token response"),
        ),
        pytest.raises(ConfigEntryAuthFailed),
    ):
        await async_setup_entry(hass, mock_config_entry)


async def test_migrate_v1_entry_clears_data_for_reauth(
    hass: HomeAssistant,
) -> None:
    """A version 1 entry moves to version 2 with no token, so setup asks for reauth."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="alexander@example.com",
        version=1,
        data={"username": "old@example.com", "password": "old-password"},
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry) is True

    assert entry.version == 2
    assert entry.minor_version == 3
    assert entry.title == "al•••er@ex•••.com"
    assert entry.data == {}
    with pytest.raises(ConfigEntryAuthFailed):
        await async_setup_entry(hass, entry)


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("alexander@example.com", "al•••er@ex•••.com"),
        # Not set by this integration, or already free of an address.
        ("Home power", "Home power"),
        ("Duke alexander@example.com", "Duke alexander@example.com"),
        ("Duke (alexander@example.com)", "Duke (alexander@example.com)"),
        ("test-user-id", "test-user-id"),
        ("alexander@localhost", "alexander@localhost"),
        ("al•••er@ex•••.com", "al•••er@ex•••.com"),
        ("•••@ex•••.com", "•••@ex•••.com"),
    ],
)
async def test_migrate_v2_1_entry_masks_email_title(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    title: str,
    expected: str,
) -> None:
    """Minor version 2 masks the title this integration set and keeps any other."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=title,
        version=2,
        minor_version=1,
        data=dict(mock_config_entry.data),
        options={"cost_meters": {}},
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry) is True

    assert entry.minor_version == 3
    assert entry.title == expected
    assert entry.data == mock_config_entry.data
    assert entry.options == {"cost_meters": {}}


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        (["20:00", "06:00", "16:00"], {"poll_times": ["06:00", "16:00"]}),
        # The first two are the default, which isn't stored.
        (["20:00", "14:00", "09:00"], {}),
        # Already two, or hand-edited: left for the coordinator to judge.
        (["06:00", "16:00"], {"poll_times": ["06:00", "16:00"]}),
        (["06:00", "16:00", 5], {"poll_times": ["06:00", "16:00", 5]}),
    ],
    ids=["three", "three-default", "two", "invalid"],
)
async def test_migrate_v2_2_entry_keeps_two_poll_times(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    stored: list[object],
    expected: dict[str, object],
) -> None:
    """Minor version 3 keeps the first two of v2.3.0's three poll times."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=mock_config_entry.title,
        version=2,
        minor_version=2,
        data=dict(mock_config_entry.data),
        options={"cost_meters": {}, "poll_times": stored},
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry) is True

    assert entry.minor_version == 3
    assert entry.options == {"cost_meters": {}, **expected}


@pytest.mark.parametrize(
    "refresh_error",
    [
        _transient_refresh(503),
        _transient_refresh(429),
        OAuth2TokenRequestConnectionError(domain=DOMAIN),
        TimeoutError(),
    ],
    ids=["auth0_5xx", "too_many_requests", "network", "timeout"],
)
async def test_setup_entry_token_refresh_outage_not_ready(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    refresh_error: Exception,
) -> None:
    """A transient refresh failure retries setup rather than prompting reauth."""
    mock_config_entry.add_to_hass(hass)

    with (
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.async_get_config_entry_implementation",
            return_value=AsyncMock(),
        ),
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.OAuth2Session.async_ensure_token_valid",
            side_effect=refresh_error,
        ),
        pytest.raises(ConfigEntryNotReady) as exc_info,
    ):
        await async_setup_entry(hass, mock_config_entry)

    assert not isinstance(exc_info.value, ConfigEntryAuthFailed)


@pytest.mark.parametrize(
    ("refresh_error", "expected"),
    [
        (_rejected_refresh(), DukeEnergyAuthError),
        (InvalidIdTokenError("no id_token"), DukeEnergyAuthError),
        (_transient_refresh(429), ClientResponseError),
        (_transient_refresh(503), ClientResponseError),
        (OAuth2TokenRequestConnectionError(domain=DOMAIN), ClientError),
    ],
    ids=["rejected", "unusable_id_token", "too_many_requests", "auth0_5xx", "network"],
)
async def test_get_id_token_only_flags_rejected_refresh(
    refresh_error: Exception,
    expected: type[Exception],
) -> None:
    """
    Only a rejected refresh becomes the error that starts reauth.

    The rest reach the coordinator as the aiohttp errors they also are, which
    fail the poll.
    """
    oauth_session = Mock()
    oauth_session.token = {"id_token": _make_id_token()}
    oauth_session.async_ensure_token_valid = AsyncMock(side_effect=refresh_error)

    auth = DukeEnergyAuth(Mock(), oauth_session)

    with pytest.raises(expected) as exc_info:
        await auth.async_get_id_token()

    if expected is not DukeEnergyAuthError:
        assert exc_info.value is refresh_error


async def test_unload_entry_keeps_statistics(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_api: AsyncMock,
    mock_recorder: Mock,
) -> None:
    """Unload (which runs on every reload) must NOT clear statistics."""
    mock_config_entry.add_to_hass(hass)
    coordinator = DukeEnergyCoordinator(hass, mock_api, mock_config_entry)
    coordinator._statistic_ids = {
        "duke_energy:electric_123_energy_consumption",
    }

    await mock_config_entry._async_process_on_unload(hass)

    mock_recorder.async_clear_statistics.assert_not_called()


async def test_remove_entry_clears_statistics(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """async_remove_entry clears every statistic whose source is this domain."""
    mock_config_entry.add_to_hass(hass)

    recorder_instance = Mock()

    recorder_instance.async_add_executor_job = AsyncMock(side_effect=run_inline)
    recorder_instance.async_clear_statistics = Mock()

    all_stats = [
        {
            "statistic_id": "duke_energy:electric_123_energy_consumption",
            "source": DOMAIN,
        },
        {"statistic_id": "duke_energy:electric_123_energy_cost", "source": DOMAIN},
        {"statistic_id": "sensor.unrelated", "source": "recorder"},
    ]

    with (
        patch(
            "custom_components.duke_energy.get_instance",
            return_value=recorder_instance,
        ),
        patch(
            "custom_components.duke_energy.list_statistic_ids",
            return_value=all_stats,
        ),
    ):
        await async_remove_entry(hass, mock_config_entry)

    recorder_instance.async_clear_statistics.assert_called_once()
    cleared_ids = set(recorder_instance.async_clear_statistics.call_args.args[0])
    assert cleared_ids == {
        "duke_energy:electric_123_energy_consumption",
        "duke_energy:electric_123_energy_cost",
    }


async def test_remove_entry_keeps_statistics_while_another_login_remains(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Removing one of two logins must not clear the shared statistics."""
    mock_config_entry.add_to_hass(hass)
    second_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="other-user-id",
        title="ot•••@ex•••.com",
        version=2,
        minor_version=3,
        data=dict(mock_config_entry.data),
    )
    second_entry.add_to_hass(hass)

    recorder_instance = Mock()
    recorder_instance.async_clear_statistics = Mock()

    with (
        patch(
            "custom_components.duke_energy.get_instance",
            return_value=recorder_instance,
        ),
        patch("custom_components.duke_energy.list_statistic_ids") as mock_list,
    ):
        await async_remove_entry(hass, mock_config_entry)

    # Statistic IDs carry no entry ownership, so the other login's history
    # would be collateral damage; the recorder is not consulted at all.
    mock_list.assert_not_called()
    recorder_instance.async_clear_statistics.assert_not_called()


def _register_device(
    hass: HomeAssistant, entry: MockConfigEntry, identifier: str
) -> dr.DeviceEntry:
    """Create a device for the entry with a single Duke Energy identifier."""
    return dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, identifier)}
    )


@pytest.mark.parametrize(
    ("identifier", "removable"),
    [
        ("123", False),
        ("account_src-1", False),
        ("999", True),
        ("account_src-9", True),
    ],
    ids=["current_meter", "current_account", "stale_meter", "stale_account"],
)
async def test_remove_device_only_when_duke_no_longer_reports_it(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    identifier: str,
    removable: bool,
) -> None:
    """Devices for meters and accounts Duke still reports cannot be deleted."""
    mock_config_entry.add_to_hass(hass)
    mock_config_entry.mock_state(hass, ConfigEntryState.LOADED)
    coordinator = Mock()
    coordinator.meter_info = {"123": MeterInfo("ELECTRIC", "src-1")}
    coordinator.account_info = {"src-1": "acct-1"}
    mock_config_entry.runtime_data = coordinator
    device = _register_device(hass, mock_config_entry, identifier)

    assert (
        await async_remove_config_entry_device(hass, mock_config_entry, device)
        is removable
    )


async def test_remove_device_refused_while_not_loaded(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """With the entry not loaded the current meters are unknown: keep devices."""
    mock_config_entry.add_to_hass(hass)
    mock_config_entry.mock_state(hass, ConfigEntryState.SETUP_RETRY)
    device = _register_device(hass, mock_config_entry, "999")

    assert (
        await async_remove_config_entry_device(hass, mock_config_entry, device) is False
    )


async def test_setup_registers_oauth_implementation(hass: HomeAssistant) -> None:
    """The OAuth implementation is registered once, when the integration loads."""
    assert await async_setup(hass, {})

    implementations = await config_entry_oauth2_flow.async_get_implementations(
        hass, DOMAIN
    )
    assert isinstance(implementations[DOMAIN], DukeEnergyOAuth2Implementation)
