# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What This Is

A custom Home Assistant integration for Duke Energy. It uses the `aiodukeenergy-co` library (published to PyPI, import name `aiodukeenergy_co`) for all API communication. It is declared in `manifest.json` `requirements` (so HA installs it) and pinned in `pyproject.toml`'s dev group for tests — keep the two on the same version. The library's dev source lives at `../aiodukeenergy` (sibling of this repo).

The repo follows the standard GitHub/HACS layout: the integration lives under `custom_components/duke_energy/`. Filenames referenced below (`coordinator.py`, `oauth.py`, `api.py`, etc.) are all relative to `custom_components/duke_energy/`. `docs/` is gitignored: it holds local-only scratch material (example scripts, CSVs, handoff notes) that is not in a fresh clone.

## Architecture

### Two-layer auth

Duke Energy requires **two token exchanges** before any API call:

1. **Auth0 → HA OAuth session** (`oauth.py` + `config_flow.py`): Uses `LocalOAuth2ImplementationWithPkce` with Duke Energy's Auth0 tenant (`login.duke-energy.com`), posing as the Duke mobile app (its client ID and iOS callback URL). The `id_token` expires in 30 minutes (much sooner than the `access_token`), so `oauth.py:_adjust_token_expiry` overrides the token's `expires_at` to match the `id_token`'s `exp` claim, ensuring HA refreshes before the id_token expires. A missing or unreadable id_token raises `InvalidIdTokenError` (a `ConfigEntryAuthFailed`, so setup starts reauth without mapping it), which polling turns into reauth (`api.py`) and the sign-in flow into an `oauth_error` abort. At the code exchange the id_token must also carry the nonce of that sign-in's authorize request (`_check_nonce`; refreshed id_tokens don't include it, so refreshes aren't checked). Each sign-in flow creates one implementation instance, which holds its PKCE verifier and nonce; `__init__.py:async_setup` registers a separate instance once, which entries refresh with (`CONFIG_SCHEMA` is config-entry only).

2. **Auth0 id_token → Duke Energy API token** (`aiodukeenergy_co/duke_auth.py:AbstractDukeEnergyAuth._exchange_for_duke_token`): Every API request to `api-v2.cma.duke-energy.app` requires a separate Duke Energy bearer token obtained by POSTing the Auth0 id_token to `/login/auth-token`. This token is cached in `AbstractDukeEnergyAuth`.

The HA-specific bridge is `api.py:DukeEnergyAuth`, which subclasses `AbstractDukeEnergyAuth` and implements `async_get_id_token()` by delegating to the HA `OAuth2Session`.

### Sign-in flow

Because the redirect goes to the mobile app's callback URL, HA can't receive it directly. `config_flow.py` opens with a menu (`pick_method`):
- **Browser extension** (`auth`): the Chrome extension (source in `../aiodukeenergy/chrome-extension/`) catches the callback and hands it back to HA automatically.
- **Manual paste** (`auth_manual`): the user opens the authorize URL, signs in, and pastes the resulting callback URL. `_parse_callback_url` checks it for a rejected sign-in (an authorization error, or a page on Duke's public website, where Duke can also send it), a missing code, and a state that doesn't match the one this flow issued.

Reauth offers the same two paths.

### Setup

`__init__.py:async_setup_entry` validates the token, then blocks only on `DukeEnergyCoordinator.async_discover_meters()` (one `get_meters()` call) so the sensor platform can create devices. The first refresh — potentially a 3-year backfill — runs as a background task, and the account **Status** sensor reports its progress. Token-refresh errors are sorted by HA's OAuth2 helper (2026.10+): a 4xx other than 429 raises `OAuth2TokenRequestReauthError` (a `ConfigEntryAuthFailed`; the helper also starts reauth itself), and a 429, 5xx or network error raises a `ConfigEntryNotReady` subclass (retry). Setup lets them propagate and maps only a bare `TimeoutError`, which HA leaves alone. In polling, `api.py:DukeEnergyAuth.async_get_id_token` turns a rejected refresh or an unusable id_token into `DukeEnergyAuthError`. That translation is load-bearing: HA's errors are also `ClientResponseError`s, and the history walk would read a rejected refresh's 4xx as the end of history and record a partial backfill.

`__init__.py:async_remove_config_entry_device` lets the user delete a meter or account device that the coordinator no longer reports (a meter swap, a closed account). It refuses devices still in use and every device while the entry isn't loaded; statistics are kept. Stale devices are deliberately not removed automatically at setup: one partial meter list from Duke would delete devices along with the user's entity settings.

### Data flow

`coordinator.py:DukeEnergyCoordinator` is the heart of the integration. It:
- Uses `DataUpdateCoordinator` but with `update_interval=None` — scheduling is manual (`_schedule_next_check`). Each scheduled poll, like the first refresh, runs as a config-entry background task, so unloading cancels it and HA shutdown doesn't wait on a backfill.
- Polls at three daily slots in ET (all in `America/New_York`; `_DUKE_TZ` is a `ZoneInfo` built at import, which HA runs in an executor), 9am, 2pm and 10pm by default. The last slot is always `const.FINAL_POLL_TIME` (22:00), a catch-all for a late upload. The options flow's first form picks the other two in its Poll schedule section (beside the Cost tracking section's meter list): two whole hours from `const.POLL_TIME_CHOICES` (06:00–20:00, so they end 2 hours before the final slot), at least 2 hours apart (`parse_poll_times`), stored sorted in `options["poll_times"]` only when they differ from `DEFAULT_POLL_TIMES`. `poll_times_option` reads them back, falling back to the default (with a warning) for a hand-edited invalid value. Each slot gets a per-user ±1-hour random offset derived from the config entry ID + date via SHA-256 to spread load; all three slots in a day share it, so polls land between 05:00 and 23:00. A poll counts as up to date only when every supported meter returned a reading for yesterday; then the next poll is the first slot of the day after the poll's own date (not the clock's, so a poll that succeeds across midnight doesn't skip the new day), otherwise it retries at the next slot. Saving the options re-arms the pending poll for the new times (`async_reschedule`; skipped while a poll is fetching, whose finish re-arms it), keeping that rule: a day already up to date waits for tomorrow. Later same-day polls skip Duke ("already retrieved today") but still price any unpriced usage.
- Tracks an update phase in `status` (`const.STATUS_*`): fetching → recording (statistics queued but not yet committed by the recorder) → complete, or failed. The wait for the recorder to commit is capped by `_RECORDER_FLUSH_TIMEOUT` (30 minutes): a poll that hits it fails and retries at the next slot, and the status stays on recording until the next poll moves it on.
- A poll groups the supported meters by account (`srcAcctId`) and runs `_async_update_account` for each: the bill-cycle start is derived once, through the account's first meter, then each meter gets its bill-cycle summary (`_async_update_monthly_usage`) and consumption (`_async_update_consumption`, building on `_async_consumption_baseline`). Bill amounts come from the first summary that arrives, and temperature (`_async_update_temperature`) from the first meter with readings. `_finish_poll` sets the closing status and schedules the next poll.
- Writes **external statistics** directly into the HA recorder, only when there are rows to write (an empty write still queues a recorder job). The statistics have no backing entities (a carrier-entity redesign was built and abandoned — branch `entities-unknown`, kept for reference only).
- Statistic IDs follow the patterns `duke_energy:{type}_{serial}_energy_consumption`, `duke_energy:{type}_{serial}_energy_cost`, and `duke_energy:account_{srcAcctId}_temperature`. They key stored history, so they are built only by `_MeterSeries.for_meter()` (a meter's consumption ID, cost ID and name prefix) and `_temperature_statistic_id()`; the suffixes are constants that diagnostics counts by. A test pins the format.
- Per-service-type facts live in `const.py:SERVICE_TYPES` (`ServiceType`): the read interval and query period (electric hourly/day, gas daily/week), the usage unit and the statistic's unit class, and the usage sensors' device class and suggested unit (gas suggests CCF so HA keeps Duke's unit). The options flow's price unit is `$/` plus the usage unit. A meter type is supported exactly when it has an entry (`_SUPPORTED_METER_TYPES`).
- Separately, `sensor.py` creates one **account device** (Status, Last Duke poll, Next Duke poll, cost last bill cycle / last year, bill balance / due date / status) and one **meter device** per supported meter, linked via `via_device` (Last meter change, usage this bill cycle / last bill cycle / last year). These are ordinary state sensors fed by `get_monthly_usage()`, `get_billing_payment_info()` and the MONTHLY billing-cycle graph, unrelated to the statistics. Status and the two poll times are built from `POLL_SENSORS` descriptions; they and Last meter change stay available through a failed poll (`_PollHealthEntity`). Device identifiers come from `coordinator.py:meter_device_identifier()` / `account_device_identifier()`, shared with the device-removal hook.
- Statistics persist across unload/reload/restart. `__init__.py:async_remove_entry` clears all `source == DOMAIN` statistics only when the **last** Duke Energy entry is removed: statistic IDs don't record which login wrote them, so another remaining login's history is kept.

### Cost statistics

Configured per meter in the options flow (`config_flow.py:DukeEnergyOptionsFlow`, stored in `entry.options["cost_meters"]`), in one of three modes:
- **sensor**: a price entity. Prices come from its long-term statistics (hourly means, carried forward across gaps, never backward in time); with no statistics, its current numeric state is used. A state that isn't a finite number prices nothing.
- **static**: a fixed price per unit.
- **off**: no cost statistic.

`_async_update_costs()` runs after the account loop and prices the **stored** consumption statistics, not the usage a poll just fetched, so usage left unpriced (e.g. while the price entity was unavailable) is caught up once a price exists. A new or re-enabled flat-rate series (static, or an entity without price history) starts at the account's current bill-cycle start, capped at 30 days before the meter's newest consumption; an entity with price history fills back as far as that history goes. Meters switched from off back on are tracked in `options["cost_reenabled"]`. Saving the options applies costs immediately (`async_update_costs`); the optional backfill reprices all stored consumption (`async_rebuild_costs`) behind a progress step, as a config-entry background task that an unload cancels. The options flow checks the entry is loaded before using its coordinator (HA drops `runtime_data` while unloaded, including mid-reload, and the frontend still offers the options cog in setup retry/error): opening it then aborts with `not_loaded`; saving keeps the settings, leaving pricing to the first poll after setup, and a requested backfill (or one an unload cancelled) returns to the save form with `cost_rebuild_not_loaded`. Cost writes are serialized by `_cost_lock`. Cost stats are has_sum=True, `StatisticMeanType.NONE`, in the HA currency.

### Diagnostics

`diagnostics.py` reports the entry (data and options) and the coordinator state: status, poll times, account count, each meter's service type and last update, and statistic counts by type. Tokens, the title, the unique ID and price entity IDs are redacted. Meter serials are replaced by `meter_N` labels, used consistently in both options and coordinator. Statistic IDs and account numbers are left out, because they embed identifiers.

### aiodukeenergy-co library

External PyPI dependency (import name `aiodukeenergy_co`; dev source at `../aiodukeenergy`). Key modules:
- `dukeenergy.py` — `DukeEnergy` API client: `get_accounts()`, `get_meters()`, `get_energy_usage()`, `get_monthly_usage()`, `get_billing_payment_info()`, `get_invoices()`. Accounts and meters are cached in-memory; pass `fresh=True` to bypass.
- `duke_auth.py` — Abstract/concrete auth classes. The `AbstractDukeEnergyAuth.request()` method auto-injects the DE bearer token.
- `exceptions.py` — `DukeEnergyAuthError` (rejected token → reauth) and `DukeEnergyBlockedError` (CDN/WAF refusal before reaching Duke's API, including, since 1.5.2, a success status with a non-JSON body → failed poll, retried at the next slot, no reauth; on the optional bill-cycle and billing calls it is only logged and the previous values kept). The coordinator maps them in `_translate_auth_errors`; in the history walk, `_async_fetch_history_window` reports a blocked request like any other failed history request, naming the meter and window. It stays at error level, unlike an outage (see Key constraints). Since 1.5.5 the Duke token exchange raises `aiohttp.ClientResponseError` instead for a 408, 429, 502, 503 or 504, or a 500 saying login is disabled: setup retries and the poll fails without reauth. Any other JSON 500 is still a `DukeEnergyAuthError`, because Duke answers a bad id_token with the same generic 500.
- `auth0.py` — Standalone Auth0 PKCE client for non-HA contexts.

### Statistic details

- Electric meters: hourly intervals, `UnitOfEnergy.KILO_WATT_HOUR`, `StatisticMeanType.NONE`, has_sum=True.
- Gas meters: daily intervals, `UnitOfVolume.CENTUM_CUBIC_FEET`, `StatisticMeanType.NONE`, has_sum=True.
- Temperature: daily (noon), `UnitOfTemperature.FAHRENHEIT`, `StatisticMeanType.ARITHMETIC`, has_sum=False. One temperature stat per account (not per meter), written from the account's first meter that Duke returned readings for.
- Daily consumption stats are registered at noon (start + 12h) to better represent when usage occurred.
- Incremental polls refetch from 30 days before the last stored row. The oldest returned reading's stored row is the baseline: its sum is kept and every later reading is rewritten on top of it, so Duke's corrections replace stored values without restarting the sum. If no stored row overlaps what Duke returns, the sum resumes from the last stored row.
- The baseline is looked up with the `"hour"` period, which returns rows as stored, and readings are compared by their stored start (noon for gas). A `"day"` period would regroup gas's noon-ET rows by midnight in HA's own time zone and, with HA set to UTC, re-add the baseline day on every poll.
- Readings are summed oldest first: `_async_get_energy_usage` returns them sorted, whatever order Duke or the fetch windows produced.

## Development

### Running in HA

Copy or symlink `custom_components/duke_energy/` into your HA config's `custom_components/` directory and restart.

### Linting

```bash
uvx ruff check custom_components/ tests/
uvx ruff format custom_components/ tests/
```

`.ruff.toml` selects `ALL`, so a ruff upgrade can surface newly stabilized rules.

### Testing

Tests live in `tests/` and use `pytest-homeassistant` (published from HA core; helpers import from `pytest_homeassistant`) for HA fixtures (`hass`, `recorder_mock`, `MockConfigEntry`, etc.). It replaced the discontinued `pytest-homeassistant-custom-component`; never install both.

```bash
uv run pytest tests/
```

Or without a project venv (ephemeral):

```bash
uvx --python 3.14 --with "pytest-homeassistant==2026.12.2" --with "freezegun>=1.5" --with "PyJWT>=2.8" --with "aiodukeenergy-co==1.5.5" pytest tests/
```

Each `pytest-homeassistant` release pins the HA release of the same version, so the dev group's pin chooses the HA the tests run against (bump it and this command together). It matches the minimum HA, so tests catch use of anything newer.

Key fixtures (`tests/conftest.py`):
- `cancel_poll_timers` (autouse) — cancels the poll timers coordinators leave pending when a test ends, which the plugin otherwise fails as lingering timers (most tests never load the entry, so no unload cancels them).
- `stats_store` — an in-memory stand-in for the recorder's statistics tables. It records inserts and answers `get_last_statistics` / `statistics_during_period`, so tests exercise the real read-modify-write flow; `seed()` preloads rows. Prefer it over `mock_recorder`, which only patches the recorder calls. It does not emulate period bucketing (rows come back at their stored start), so behavior that depends on how the recorder regroups periods needs `recorder_mock` and the real statistics API (see `test_gas_baseline_kept_when_home_timezone_is_east_of_eastern`). The real recorder rejects statistic IDs containing `-`, such as the fixtures' `src-2`; give such tests a numeric `srcAcctId`.
- `mock_api`, `mock_api_with_meters` (electric `123`, account `src-1`), `mock_api_with_gas_meter` (gas `456`, account `src-2`) — the mocked `DukeEnergy` client. MONTHLY `get_energy_usage` calls are always answered with billing cycles; override the HOURLY/DAILY data via `return_value` or a per-serial `side_effect`.

Key mocking notes:
- `aiodukeenergy_co.DukeEnergy` is instantiated in `__init__.py:async_setup_entry` — mock it at `custom_components.duke_energy.DukeEnergy`.
- `OAuth2Session.async_ensure_token_valid` must be patched to avoid real token refresh in tests.
- The `mock_config_entry` fixture does **not** call `add_to_hass` — tests do this themselves.
- The `hass` fixture loads custom integrations by default, so tests don't request `enable_custom_integrations`.

## Key constraints

- Minimum Home Assistant is 2026.12.2 (`hacs.json`, matched by `requirements.txt`), which needs Python 3.14.2. It is the first release that replaces the vulnerable `orjson` with `meteorjson`. The OAuth2 error handling above depends on 2026.10.

- All service areas are `America/New_York`. If Duke Energy ever expands, timezone detection by service address would be needed.
- Duke Energy hourly data is available up to ~3 years back; `_async_get_energy_usage` fetches in 30-day windows walking backward.
- During pagination, a 4xx response (other than 401/403/408/429) is treated as "no more data" (normal termination). A 401, 403, 408, 429, 5xx, timeout, network error or `DukeEnergyBlockedError` fails the poll with `UpdateFailed`, and nothing is written for that meter, so a partial backfill is never recorded as complete. `_request_failed` picks the exception: a timeout, network error, 408 or 5xx is an outage and raises `UpdateFailedUnreachable`, which HA logs at info level (hidden by default); anything else raises `UpdateFailed`, logged as an error. HA logs only the first failure in a row, so `_async_update_data` itself logs an error that follows an outage. A 401/403 here does not start reauth: the Duke API token is re-exchanged once it expires, and a 403 may be a CDN refusal.
- Config entry version is 2, minor version 3. `async_migrate_entry` moves version 1 entries to version 2 with their data cleared, so setup finds no token and starts reauth. Minor version 3 keeps the first two of the three poll times v2.3.0 stored (removing them if they are the default), as the last slot is now fixed.
- The entry title is the account email masked by `config_flow.py:mask_email` ("Duke Energy" if there is no usable email), because HA core puts titles in its log messages. Minor version 2 masks titles that are a bare email and keeps any other title.
