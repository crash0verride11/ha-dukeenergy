"""The Duke Energy integration."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from aiodukeenergy_co import DukeEnergy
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
from .const import DEFAULT_POLL_TIMES, DOMAIN, PLATFORMS
from .coordinator import (
    DukeEnergyConfigEntry,
    DukeEnergyCoordinator,
    account_device_identifier,
    meter_device_identifier,
)
from .oauth import DukeEnergyOAuth2Implementation

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.typing import ConfigType

# The title this integration set itself: the bare account email. A masked
# address contains "•" and does not match.
_EMAIL_TITLE = re.compile(r"[^\s()@•]+@[^\s()@•]+")


# v2.3.0 stored all three daily poll times; later versions store two.
_V2_3_POLL_COUNT = 3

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

    # HA's OAuth2 errors already say what setup should do: a rejected refresh
    # starts reauth, an outage or busy endpoint retries. So does our
    # InvalidIdTokenError (a ConfigEntryAuthFailed). HA leaves a bare timeout
    # alone, so map that one here.
    try:
        await session.async_ensure_token_valid()
    except TimeoutError as err:
        raise ConfigEntryNotReady from err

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

    if entry.version == 2 and entry.minor_version < 3:  # noqa: PLR2004
        # minor_version 3: the day's last poll is fixed (FINAL_POLL_TIME), so
        # v2.3.0's three chosen times keep the first two. Those of any three
        # it accepted are a valid pair; the default isn't stored.
        options = dict(entry.options)
        times = options.get("poll_times")
        if (
            isinstance(times, list)
            and len(times) == _V2_3_POLL_COUNT
            and all(isinstance(value, str) for value in times)
        ):
            chosen = sorted(times)[:2]
            if tuple(chosen) == DEFAULT_POLL_TIMES:
                del options["poll_times"]
            else:
                options["poll_times"] = chosen
        hass.config_entries.async_update_entry(entry, options=options, minor_version=3)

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
    in_use = {meter_device_identifier(s) for s in coordinator.meter_info}
    in_use |= {account_device_identifier(a) for a in coordinator.account_info}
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
