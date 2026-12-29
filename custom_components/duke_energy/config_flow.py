"""Config flow for Duke Energy integration."""

from __future__ import annotations

import logging
from math import isfinite
from typing import TYPE_CHECKING, Any

import jwt
import voluptuous as vol
from homeassistant.components.recorder import (
    get_instance,  # pyright: ignore[reportPrivateImportUsage]
)
from homeassistant.components.recorder.statistics import list_statistic_ids
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntryState,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from yarl import URL

from .const import (
    DEFAULT_POLL_TIMES,
    DOMAIN,
    MOBILE_REDIRECT_URI,
    POLL_TIME_CHOICES,
    SERVICE_TYPES,
)
from .coordinator import parse_poll_times, poll_times_option
from .oauth import DukeEnergyOAuth2Implementation, InvalidIdTokenError

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Mapping

    from .coordinator import DukeEnergyConfigEntry, DukeEnergyCoordinator

_LOGGER = logging.getLogger(__name__)

CONF_CALLBACK_URL = "callback_url"

# Translation keys under `config.error` in strings.json.
ERROR_AUTHORIZE_REJECTED = "authorize_rejected"
ERROR_INVALID_CALLBACK_URL = "invalid_callback_url"
ERROR_STATE_MISMATCH = "state_mismatch"

# Duke's public website. A pasted address on one of these hosts means Duke
# sent the browser back to the site instead of to the callback, which is how
# a sign-in without an iPhone User-Agent can end, like an `error` callback.
PUBLIC_SITE_HOSTS = frozenset({"duke-energy.com", "www.duke-energy.com"})

STEP_AUTH_MANUAL_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_CALLBACK_URL): TextSelector(
            TextSelectorConfig(type=TextSelectorType.URL)
        )
    }
)


# From this local-part length on, the mask also shows how the address ends.
_SHOW_END_LENGTH = 9


def mask_email(email: str) -> str:
    """
    Mask an email address, leaving enough to tell two accounts apart.

    The local part shows its first 2 characters (none if it has only 1), and from
    9 characters also its last 2, for plus-addresses. The dots are always the
    same, so they do not reveal its length. The domain shows only its first 2
    characters and its ending: a personal domain can identify its owner. Returns
    "" for anything that is not an email address.
    """
    local, _, domain = email.strip().rpartition("@")
    name, _, ending = domain.rpartition(".")
    if not local or not name:
        return ""
    head = local[:2] if len(local) > 1 else ""
    end = local[-2:] if len(local) >= _SHOW_END_LENGTH else ""
    return f"{head}•••{end}@{name[:2]}•••.{ending}"


class InvalidCallbackURLError(Exception):
    """Raised when the pasted callback URL cannot be used."""

    def __init__(self, error_key: str) -> None:
        """Initialize with the translation key describing the problem."""
        super().__init__(error_key)
        self.error_key = error_key


class DukeEnergyOAuth2FlowHandler(
    config_entry_oauth2_flow.AbstractOAuth2FlowHandler,
    domain=DOMAIN,
):
    """
    Handle a config flow for Duke Energy.

    Sign-in starts at a menu with two paths:

    - ``auth``: the stock external step, where the browser extension forwards
      the callback to HA's OAuth callback view, which resumes the flow;
    - ``auth_manual``: the user opens the authorize URL themselves and pastes
      back the callback address Duke redirects to.

    They must be separate steps chosen up front: an external step can only
    transition to another external step, so it cannot fall back to a form. Nor
    can the paste form also accept the forwarded callback, because only
    external steps notify the frontend when the flow advances.
    """

    VERSION = 2
    MINOR_VERSION = 3

    DOMAIN = DOMAIN

    def __init__(self) -> None:
        """Initialize the Duke Energy config flow."""
        super().__init__()
        self._authorize_url: str | None = None
        self._expected_state: str | None = None

    @property
    def logger(self) -> logging.Logger:
        """Return logger."""
        return _LOGGER

    @staticmethod
    @callback
    def async_get_options_flow(
        _config_entry: DukeEnergyConfigEntry,
    ) -> DukeEnergyOptionsFlow:
        """Return the options flow for per-meter cost tracking."""
        return DukeEnergyOptionsFlow()

    async def async_step_pick_implementation(
        self, _: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle picking implementation - directly use our implementation."""
        # Create the implementation once per flow: it holds the PKCE verifier
        # that the token exchange must send, so replacing it after an authorize
        # URL was issued would fail the exchange with invalid_grant.
        if self.flow_impl is None:
            self.flow_impl = DukeEnergyOAuth2Implementation(self.hass)
        return await self.async_step_pick_method()

    async def async_step_pick_method(
        self, _: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer the browser extension or the manual paste sign-in."""
        return self.async_show_menu(
            step_id="pick_method",
            menu_options=["auth", "auth_manual"],
        )

    async def async_step_auth_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the authorize URL and accept the pasted callback URL."""
        if self._authorize_url is None:
            self._authorize_url = await self.async_generate_authorize_url()
            self._expected_state = URL(self._authorize_url).query.get("state")

        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                self.external_data = self._parse_callback_url(
                    user_input[CONF_CALLBACK_URL]
                )
            except InvalidCallbackURLError as err:
                errors["base"] = err.error_key
            else:
                return await self.async_step_creation()

        return self.async_show_form(
            step_id="auth_manual",
            data_schema=STEP_AUTH_MANUAL_SCHEMA,
            description_placeholders={"authorize_url": self._authorize_url},
            errors=errors,
        )

    def _parse_callback_url(self, raw_url: str) -> dict[str, Any]:
        """
        Turn the pasted callback URL into OAuth2 external data.

        Returns a mapping shaped like the one the OAuth callback view hands the
        flow: the authorization code plus the decoded state.

        Raises:
            InvalidCallbackURLError: If the URL is unusable, is a page on
                Duke's public website or carries an authorization error (both
                a rejected sign-in), lacks a code, or does not match the state
                issued for this flow.

        """
        try:
            url = URL(raw_url.strip())
        except ValueError as err:
            raise InvalidCallbackURLError(ERROR_INVALID_CALLBACK_URL) from err

        # Duke either bounced the browser to its website or returned an error:
        # both mean the sign-in was rejected, not that the wrong address was
        # pasted.
        query = url.query
        if url.host in PUBLIC_SITE_HOSTS or "error" in query:
            raise InvalidCallbackURLError(ERROR_AUTHORIZE_REJECTED)

        if not (code := query.get("code")):
            raise InvalidCallbackURLError(ERROR_INVALID_CALLBACK_URL)

        if not self._expected_state or query.get("state") != self._expected_state:
            raise InvalidCallbackURLError(ERROR_STATE_MISMATCH)

        # The redirect URI our implementation sent with the authorize request
        # (DukeEnergyOAuth2Implementation.redirect_uri); the token exchange
        # must repeat it.
        return {
            "code": code,
            "state": {"flow_id": self.flow_id, "redirect_uri": MOBILE_REDIRECT_URI},
        }

    async def async_step_reauth(self, _: Mapping[str, Any]) -> ConfigFlowResult:
        """Perform reauth upon an API authentication error."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm reauth dialog."""
        if user_input is None:
            return self.async_show_form(step_id="reauth_confirm")
        return await self.async_step_user()

    async def async_step_creation(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """
        Exchange the code for tokens, aborting on an unusable id_token.

        Both sign-in paths end here. The base step only handles timeouts and
        HTTP errors; the implementation's id_token check would otherwise
        surface as an unhandled "Unknown error".
        """
        try:
            return await super().async_step_creation(user_input)
        except InvalidIdTokenError:
            _LOGGER.exception("Duke Energy returned an unusable ID token")
            return self.async_abort(reason="oauth_error")

    async def async_oauth_create_entry(self, data: dict[str, Any]) -> ConfigFlowResult:
        """Create an entry for the flow."""
        # Extract user info from id_token
        try:
            id_token = data["token"]["id_token"]
            claims = jwt.decode(id_token, options={"verify_signature": False})
        except (KeyError, jwt.PyJWTError):
            _LOGGER.exception("Failed to decode ID token")
            return self.async_abort(reason="oauth_error")

        user_id = claims.get("internal_identifier")
        if not isinstance(user_id, str) or not user_id:
            _LOGGER.error("No internal_identifier in ID token claims")
            return self.async_abort(reason="oauth_error")
        user_id = user_id.lower()
        email = claims.get("email")
        email = email.lower() if isinstance(email, str) else ""

        await self.async_set_unique_id(user_id)
        if self.source == SOURCE_REAUTH:
            self._abort_if_unique_id_mismatch(reason="wrong_account")
            return self.async_update_reload_and_abort(
                self._get_reauth_entry(),
                data_updates=data,
            )
        self._abort_if_unique_id_configured()

        # HA core puts the entry title in its log messages, so mask the address.
        # The user ID is the unique ID, which diagnostics redact: never use it.
        return self.async_create_entry(
            title=mask_email(email) or "Duke Energy", data=data
        )


# Expected price unit per meter service type, surfaced in the form so users
# enter (or pick a sensor for) a rate that multiplies cleanly against usage.
def _price_unit(service_type: str) -> str:
    """Return the unit a meter's price is entered in, e.g. "$/kWh"."""
    return f"$/{SERVICE_TYPES[service_type].unit}"


# Sections of the options form, and the meter list's sentinel that finishes
# the flow instead of routing to a meter.
_POLL_SCHEDULE = "poll_schedule"
_COST_TRACKING = "cost_tracking"
_SAVE = "save"

# Fields of the poll schedule section, one per chosen time. The day's last
# poll, FINAL_POLL_TIME, isn't offered.
_POLL_TIME_FIELDS = ("first_poll", "second_poll")


def _is_tracked(cost_config: dict[str, Any]) -> bool:
    """Return whether a meter's cost configuration records costs."""
    return cost_config.get("mode") in ("sensor", "static")


class DukeEnergyOptionsFlow(OptionsFlow):
    """
    Handle per-meter cost tracking and poll schedule options.

    The first form has two sections. Poll schedule holds the two daily poll
    times the user chooses. Cost tracking lists each supported meter; picking
    one opens a sub-step where its cost source is set to ``sensor`` (price
    from a sensor's statistics/state), ``static`` (a fixed rate), or ``off``
    (no cost tracking). Choosing "Save" writes the per-meter configuration to
    ``cost_meters`` and the poll times to ``poll_times`` and, if requested,
    rebuilds historical cost from the stored consumption.
    """

    config_entry: DukeEnergyConfigEntry
    # Serial number -> service type ("ELECTRIC" / "GAS").
    _meters: dict[str, str]
    _cost_meters: dict[str, dict[str, Any]]
    _current_serial: str
    # Sorted "HH:MM" poll times being edited.
    _poll_times: tuple[str, ...]
    _rebuild_task: asyncio.Task[None] | None = None
    # Error shown on the save form after a rebuild did not complete.
    _save_error: str | None = None

    def _coordinator(self) -> DukeEnergyCoordinator | None:
        """
        Return the entry's coordinator, or None while the entry is not loaded.

        HA drops runtime_data when the entry unloads, which includes the gap
        in a reload, so a dialog left open across one must check first.
        """
        if self.config_entry.state is not ConfigEntryState.LOADED:
            return None
        return self.config_entry.runtime_data

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the poll times and meter list; route to a meter or to Save."""
        if not hasattr(self, "_meters"):
            # Setup registers the meters before the entry loads, so this needs
            # no Duke request. meter_info holds supported meters only.
            coordinator = self._coordinator()
            if coordinator is None:
                return self.async_abort(reason="not_loaded")
            self._meters = {
                serial: info.service_type
                for serial, info in coordinator.meter_info.items()
            }
            if not self._meters:
                return self.async_abort(reason="no_meters")
            # Working copy so per-meter edits accumulate before a single save.
            self._cost_meters = {
                serial: dict(config)
                for serial, config in self.config_entry.options.get(
                    "cost_meters", {}
                ).items()
            }
            self._poll_times = poll_times_option(self.config_entry.options)

        errors: dict[str, str] = {}
        poll_times: list[str] | tuple[str, ...] = self._poll_times
        choice = _SAVE
        if user_input is not None:
            poll_times = [
                user_input[_POLL_SCHEDULE][field] for field in _POLL_TIME_FIELDS
            ]
            choice = user_input[_COST_TRACKING]["meter"]
            try:
                parse_poll_times(poll_times)
            except ValueError:
                errors["base"] = "poll_times_too_close"
            else:
                self._poll_times = tuple(sorted(poll_times))
                if choice == _SAVE:
                    return await self.async_step_save()
                self._current_serial = choice
                return await self.async_step_meter()

        poll_choices = SelectSelector(
            SelectSelectorConfig(
                options=list(POLL_TIME_CHOICES), mode=SelectSelectorMode.DROPDOWN
            )
        )
        meter_options = [
            SelectOptionDict(
                value=serial, label=self._meter_menu_label(serial, service_type)
            )
            for serial, service_type in self._meters.items()
        ]
        meter_options.append(SelectOptionDict(value=_SAVE, label="Save and apply"))
        schema = vol.Schema(
            {
                vol.Required(_POLL_SCHEDULE): section(
                    vol.Schema(
                        {
                            vol.Required(field, default=default): poll_choices
                            for field, default in zip(
                                _POLL_TIME_FIELDS, poll_times, strict=True
                            )
                        }
                    ),
                    {"collapsed": False},
                ),
                vol.Required(_COST_TRACKING): section(
                    vol.Schema(
                        {
                            vol.Required("meter", default=choice): SelectSelector(
                                SelectSelectorConfig(
                                    options=meter_options,
                                    mode=SelectSelectorMode.LIST,
                                )
                            )
                        }
                    ),
                    {"collapsed": False},
                ),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)

    def _meter_menu_label(self, serial: str, service_type: str) -> str:
        """Return a menu label summarizing a meter's current cost source."""
        service = service_type.capitalize()
        config = self._cost_meters.get(serial, {})
        mode = config.get("mode", "off")
        if mode == "sensor":
            detail = config.get("entity_id", "?")
        elif mode == "static":
            unit = _price_unit(service_type)
            detail = f"{config.get('price')} {unit}".strip()
        else:
            detail = "Off"
        return f"{service} meter {serial}: {detail}"

    async def async_step_meter(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set the cost source (sensor / static / off) for one meter."""
        serial = self._current_serial
        service_type = self._meters[serial]
        errors: dict[str, str] = {}

        if user_input is not None:
            mode = user_input["mode"]
            entity_id = user_input.get("entity_id")
            price = user_input.get("price")
            if mode == "sensor":
                if not entity_id:
                    errors["base"] = "entity_required"
                elif not await self._entity_usable_for_price(entity_id):
                    errors["base"] = "no_price_data"
                else:
                    self._cost_meters[serial] = {
                        "mode": "sensor",
                        "entity_id": entity_id,
                    }
                    return await self.async_step_init()
            elif mode == "static":
                if price is None:
                    errors["base"] = "price_required"
                elif not isfinite(price) or price <= 0:
                    errors["base"] = "invalid_price"
                else:
                    self._cost_meters[serial] = {"mode": "static", "price": price}
                    return await self.async_step_init()
            else:
                self._cost_meters[serial] = {"mode": "off"}
                return await self.async_step_init()

        defaults = (
            user_input if user_input is not None else self._cost_meters.get(serial, {})
        )
        schema = vol.Schema(
            {
                vol.Required(
                    "mode", default=defaults.get("mode", "off")
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=["off", "sensor", "static"],
                        translation_key="cost_mode",
                        mode=SelectSelectorMode.LIST,
                    )
                ),
                vol.Optional(
                    "entity_id",
                    description={"suggested_value": defaults.get("entity_id")},
                ): EntitySelector(
                    EntitySelectorConfig(domain=["sensor", "input_number", "number"])
                ),
                vol.Optional(
                    "price",
                    description={"suggested_value": defaults.get("price")},
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0,
                        step="any",
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement=_price_unit(service_type),
                    )
                ),
            }
        )
        return self.async_show_form(
            step_id="meter",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "meter": f"{service_type.capitalize()} meter {serial}",
                "unit": _price_unit(service_type),
            },
        )

    async def async_step_save(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Persist the per-meter configuration and optionally backfill."""
        if user_input is not None:
            # Save before any rebuild, so the settings it prices with are the
            # ones later polls use, even if the dialog is closed mid-rebuild.
            # No update listener is registered, so this does not reload: costs
            # are applied below and the poll schedule by re-arming the timer.
            self.hass.config_entries.async_update_entry(
                self.config_entry, options=self._options()
            )
            coordinator = self._coordinator()
            if coordinator is not None:
                # The next poll is already timed for the old schedule.
                coordinator.async_reschedule()
            if not user_input.get("backfill_cost", False):
                # Apply the new settings now rather than at the next poll,
                # which can be a day away. Needs only the recorder. While the
                # entry is not loaded, its first poll after setup applies them.
                if coordinator is not None:
                    self.config_entry.async_create_background_task(
                        self.hass,
                        coordinator.async_update_costs(),
                        name="duke_energy_cost_update",
                    )
                return await self.async_step_finish()
            if coordinator is None:
                # The settings are saved; offer the rebuild again once the
                # entry has loaded.
                self._save_error = "cost_rebuild_not_loaded"
            else:
                # Owned by the entry, so a reload cancels it rather than
                # leaving the old coordinator writing costs beside the new one.
                self._rebuild_task = self.config_entry.async_create_background_task(
                    self.hass,
                    coordinator.async_rebuild_costs(),
                    name="duke_energy_cost_rebuild",
                )
                # Always show progress first, even if the task already
                # finished: HA resubmits this step's input after a
                # progress-done result, so going straight to done would start
                # another rebuild. The flow manager advances to the rebuild
                # step once the task is done.
                return self.async_show_progress(
                    step_id="rebuild",
                    progress_action="rebuild_cost",
                    progress_task=self._rebuild_task,
                )

        # Backfill always defaults to off: it is a one-shot action, so it
        # should never persist as enabled.
        schema = vol.Schema(
            {vol.Optional("backfill_cost", default=False): BooleanSelector()}
        )
        return self.async_show_form(
            step_id="save",
            data_schema=schema,
            errors={"base": self._save_error} if self._save_error else None,
        )

    async def async_step_rebuild(
        self, _user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show progress while stored consumption is repriced."""
        task = self._rebuild_task
        if task is None:
            return await self.async_step_finish()
        if not task.done():
            return self.async_show_progress(
                step_id="rebuild",
                progress_action="rebuild_cost",
                progress_task=task,
            )
        self._rebuild_task = None
        if task.cancelled():
            # The entry unloaded mid-rebuild. result() would raise
            # CancelledError into this step; offer a retry instead.
            _LOGGER.warning("Duke Energy cost backfill was cancelled")
            self._save_error = "cost_rebuild_not_loaded"
            return self.async_show_progress_done(next_step_id="save")
        try:
            task.result()
        except Exception:
            # Report recorder and pricing failures in the dialog, which offers
            # a retry from the save step.
            _LOGGER.exception("Could not backfill Duke Energy costs")
            self._save_error = "cost_rebuild_failed"
            return self.async_show_progress_done(next_step_id="save")
        self._save_error = None
        return self.async_show_progress_done(next_step_id="finish")

    async def async_step_finish(
        self, _user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Close the flow with the saved settings."""
        return self.async_create_entry(data=self._options())

    def _options(self) -> dict[str, Any]:
        """
        Return the entry options for the edited configuration.

        Meters going from off to tracked are added to ``cost_reenabled`` so
        the coordinator restarts a flat-rate meter's costs at the current bill
        cycle instead of pricing the whole gap (see
        DukeEnergyCoordinator._async_add_cost_statistics). Earlier entries the
        coordinator has not yet settled are kept unless the meter is off again.
        """
        saved = self.config_entry.options
        old_meters = saved.get("cost_meters", {})
        reenabled = set(saved.get("cost_reenabled", []))
        for serial, config in self._cost_meters.items():
            if not _is_tracked(config):
                reenabled.discard(serial)
            elif not _is_tracked(old_meters.get(serial, {})):
                reenabled.add(serial)
        options: dict[str, Any] = {
            "cost_meters": self._cost_meters,
            "cost_reenabled": sorted(reenabled),
            "backfill_cost": False,
        }
        # The default is left unstored, so a later default reaches entries
        # that never changed it.
        if self._poll_times != DEFAULT_POLL_TIMES:
            options["poll_times"] = list(self._poll_times)
        return options

    async def _entity_usable_for_price(self, entity_id: str) -> bool:
        """
        Return whether the entity can price usage.

        Preferred: long-term statistics (per-interval historical price). Failing
        that, a numeric current state is enough — the coordinator falls back to
        it as a flat rate for ongoing usage.
        """
        result = await get_instance(self.hass).async_add_executor_job(
            list_statistic_ids, self.hass, {entity_id}
        )
        if result:
            return True
        state = self.hass.states.get(entity_id)
        if state is None:
            return False
        try:
            price = float(state.state)
        except (ValueError, TypeError):
            return False
        return isfinite(price)
