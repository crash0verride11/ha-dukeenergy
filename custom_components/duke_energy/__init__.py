"""The Duke Energy integration."""

from __future__ import annotations

import logging
import re
from http import HTTPStatus
from typing import TYPE_CHECKING

from aiodukeenergy_co import DukeEnergy
from aiohttp import ClientError, ClientResponseError
from homeassistant.components.recorder import (
    get_instance,  # pyright: ignore[reportPrivateImportUsage]
)
from homeassistant.components.recorder.statistics import list_statistic_ids
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import aiohttp_client, config_entry_oauth2_flow
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr

from .api import DukeEnergyAuth
from .config_flow import mask_email
from .const import DOMAIN, PLATFORMS
from .coordinator import DukeEnergyConfigEntry, DukeEnergyCoordinator
from .oauth import DukeEnergyOAuth2Implementation

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.typing import ConfigType

_LOGGER = logging.getLogger(__name__)

# The title this integration set itself: the bare account email. A masked
# address contains "•" and does not match.
_EMAIL_TITLE = re.compile(r"[^\s()@•]+@[^\s()@•]+")


# Set up from config entries only; there is no YAML configuration.
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, _config: ConfigType) -> bool:
    """
    Register the OAuth implementation, once per integration load.

    Entries use it to refresh their tokens. Sign-in flows create their own
    instance instead (see config_flow.py: async_step_pick_implementation),
    since it holds the PKCE verifier and nonce for that one sign-in.
    """
    config_entry_oauth2_flow.async_register_implementation(
        hass,
        DOMAIN,
        DukeEnergyOAuth2Implementation(hass),
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: DukeEnergyConfigEntry) -> bool:
    """Set up Duke Energy from a config entry."""
    # Check if this is an old entry that needs reauth
    if not entry.data.get("token"):
        msg = "Authentication method has changed. Please reauthenticate."
        raise ConfigEntryAuthFailed(msg)

    implementation = (
        await config_entry_oauth2_flow.async_get_config_entry_implementation(
            hass, entry
        )
    )
    session = config_entry_oauth2_flow.OAuth2Session(hass, entry, implementation)

    # Only a rejected refresh (4xx) or an unusable id_token is an auth
    # failure; a network or Auth0 outage should retry setup, not prompt reauth.
    # 408 and 429 are 4xx but describe a busy endpoint, not a bad token.
    try:
        await session.async_ensure_token_valid()
    except ClientResponseError as err:
        if (
            HTTPStatus.BAD_REQUEST <= err.status < HTTPStatus.INTERNAL_SERVER_ERROR
            and err.status
            not in (HTTPStatus.REQUEST_TIMEOUT, HTTPStatus.TOO_MANY_REQUESTS)
        ):
            raise ConfigEntryAuthFailed from err
        raise ConfigEntryNotReady from err
    except (ClientError, TimeoutError) as err:
        raise ConfigEntryNotReady from err
    except ValueError as err:
        # oauth.py:_adjust_token_expiry — id_token missing or undecodable.
        raise ConfigEntryAuthFailed from err

    auth = DukeEnergyAuth(aiohttp_client.async_get_clientsession(hass), session)
    client = DukeEnergy(auth)

    # Only meter discovery blocks setup: the first refresh can be a 3-year
    # backfill, so it runs in the background (cancelled on unload) and the
    # Status sensor reports its progress.
    coordinator = DukeEnergyCoordinator(hass, client, entry)
    await coordinator.async_discover_meters()
    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    entry.async_create_background_task(
        hass, coordinator.async_refresh(), name="duke_energy_first_refresh"
    )

    return True


async def async_migrate_entry(
    hass: HomeAssistant, entry: DukeEnergyConfigEntry
) -> bool:
    """Migrate an older config entry to the current version."""
    if entry.version == 1:
        # Cannot migrate the sign-in: clearing the data makes setup start reauth.
        hass.config_entries.async_update_entry(
            entry, data={}, minor_version=1, version=2
        )

    # A fresh `if`, so a version 1 entry is masked in the same pass.
    if entry.version == 2 and entry.minor_version < 2:  # noqa: PLR2004
        # minor_version 2: mask the account email in the entry title, which HA
        # core repeats in its log messages. Titles the user changed are kept.
        title = entry.title
        if _EMAIL_TITLE.fullmatch(title) and (masked := mask_email(title)):
            title = masked
        hass.config_entries.async_update_entry(entry, title=title, minor_version=2)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: DukeEnergyConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_config_entry_device(
    _hass: HomeAssistant,
    entry: DukeEnergyConfigEntry,
    device_entry: dr.DeviceEntry,
) -> bool:
    """
    Allow deleting a meter or account device Duke no longer reports.

    Meters are discovered at setup, so one Duke has dropped (a meter swap, a
    closed account) leaves its device behind. Devices still in use are
    refused, as setup would recreate them, and so is every device while the
    entry is not loaded and the current meters are unknown. Statistics are
    not tied to devices and are kept.
    """
    if entry.state is not ConfigEntryState.LOADED:
        return False
    coordinator = entry.runtime_data
    in_use = {(DOMAIN, serial) for serial in coordinator.meter_info}
    in_use |= {(DOMAIN, f"account_{src}") for src in coordinator.account_info}
    return not device_entry.identifiers & in_use


async def async_remove_entry(hass: HomeAssistant, entry: DukeEnergyConfigEntry) -> None:
    """
    Clear external statistics when the last Duke Energy entry is removed.

    Statistics persist across reloads and restarts (see the coordinator's
    _on_unload); they are only removed here, when the user deletes the last
    remaining entry.
    """
    # Statistic IDs are keyed by meter serial and account, with nothing that
    # records which entry wrote them, so a second login's history cannot be
    # told apart from this one's. Keep it until the final entry is removed.
    if any(
        other.entry_id != entry.entry_id
        for other in hass.config_entries.async_entries(DOMAIN)
    ):
        return

    instance = get_instance(hass)
    all_stats = await instance.async_add_executor_job(list_statistic_ids, hass)
    stat_ids = [
        stat["statistic_id"] for stat in all_stats if stat.get("source") == DOMAIN
    ]
    if stat_ids:
        instance.async_clear_statistics(stat_ids)
