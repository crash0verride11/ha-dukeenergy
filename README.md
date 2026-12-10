# Duke Energy Custom Integration

A custom component to sync historical electricity usage for Duke Energy customers.

## Crash0verride Edition
This is a fork of [hunterjm](https://github.com/hunterjm/ha-dukeenergy)'s work with my own improvements, in order of addition: 
- Gas meter readings
- Average temperature readings — 1 per Duke account, as meters at the same location have the same temperature reading.
- Polling timing improvements — up to three semi-random polls a day at times you can choose, see FAQ
- Cost statistics — configure a price and the integration calculates a running total, see configuration below
- Account and meter entities:
  - Account entities: Update progress (`Status`), when the integration last polled (`Last updated`) and will next poll (`Next scheduled update`), `Cost last bill cycle`, `Cost this time last year`, `Bill balance`, `Bill due date`, `Bill status`
  - Meter entities: When each meter last received new data (`Last changed`), `Usage last bill cycle`, `Usage this bill cycle`,  `Usage this time last year`
- Authentication: both manual sign-in without an extension, and a new generic extension, OAuth Assist for HA, for Chrome and Firefox
- Background first usage history retrieval — devices appear right away and the `Status` entity tracks the download
- Privacy — the entry title is a masked email and logs no longer show your email, address, or sign-in tokens

### AI Transparency
Within the last year I've more heavily used AI to work on this integration. I'm a code-savvy, Python-literate amateur who knows enough to spot when Claude is being a complete idiot, writing some convoluted insanity, or, typically, just making bad judgment calls not based in reality. I review the code committed and consistently find areas to improve, challenge, or completely re-consider. I try to add a human touch to the release notes for changes or features I considered, investigated, tested, captured traffic for, and generally spent time on. I let AI write some of the more tedious fix notes and backports from other forks, making sure appropriate credit is added. AI is not where I started, but I wouldn't have had the time to get past adding gas support without it.

## Why?

Duke Energy was a Home Assistant core integration maintained by @hunterjm until 2026.3, when he removed it ([home-assistant/core#164282](https://github.com/home-assistant/core/pull/164282)) after Duke's November 2025 switch to Auth0 broke the integration. This fork continues his custom integration, and is built on [aiodukeenergy-co](https://github.com/crash0verride11/aiodukeenergy), my fork of the underlying API library, which adds gas, billing and privacy features while keeping up with Duke's frequent API changes. It isn't affiliated with Home Assistant, so please report issues here, not to Home Assistant.

## Install
> [!IMPORTANT]
> A browser extension is recommended for easy authentication with Duke Energy, but a manual option is now available, instructions below.

<!-- ha-marketplace:exclude-start -->
### Add the Integration

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=crash0verride11&repository=ha-dukeenergy&category=integration)
<!-- ha-marketplace:exclude-end -->

### OAuth Assist for HA Browser Extensions

This extension is effectively the same as the original Duke Energy extension, but generic, designed for use across multiple authentication platforms. It's published in the Chrome Web Store and Firefox Add-Ons; the Safari version you build yourself. Future extension development will be focused here.

#### Chrome and Firefox

1. Install the extension
  - Chrome / Edge / other Chromium browsers:
    - Install [OAuth Assist for HA](https://chromewebstore.google.com/detail/oauth-assist-for-ha/mdoleppdlojmeeogmmocmjnkemecaofh) from the Chrome Web Store
  - Firefox:
    - Install [OAuth Assist for HA](https://addons.mozilla.org/en-US/firefox/addon/oauth-assist-for-ha/) from Firefox Add-Ons
2. In a new tab, click the extension's icon to open its popup
3. Select `Manage providers...`
4. Download and import the [duke_ha-oauth-assist.json](https://github.com/crash0verride11/ha-dukeenergy/releases/latest/download/duke_ha-oauth-assist.json) provider profile
5. Enable the Duke provider profile
6. Start the authentication process in Home Assistant

#### Safari Desktop

A Safari version of OAuth Assist for HA is now available, but there are no plans to publish it to the App Store.

> [!NOTE]
> Requires Xcode 27 or later and a free Apple developer account. 

1. Download the [latest oauth-assist-for-ha-safari.zip](https://github.com/crash0verride11/ha-oauth-assist/releases/latest/download/oauth-assist-for-ha-safari.zip)
   from the latest release and unzip it, or clone [the ha-oauth-assist repository](https://github.com/crash0verride11/ha-oauth-assist).
2. Download the [duke_ha-oauth-assist.json](https://github.com/crash0verride11/ha-dukeenergy/releases/latest/download/duke_ha-oauth-assist.json) provider profile.
3. Copy the provider profile (.json) into the `extension/profiles/` folder. The Duke profile only works if it's in this folder when you build. See [why](https://github.com/crash0verride11/ha-oauth-assist#why-safari-needs-the-app).
4. Open the OAuth Assist for HA Xcode project file in `safari/`.
5. Go to project settings and set your free developer account as the 'Team' for both targets (`OAuth Assist for HA (macOS)` and `OAuth Assist for HA Extension (macOS)`) and change the `Bundle Identifier` below it to something unique to you. Also ensure `Signing Certificate` is set to `Development`.
6. Quit Safari if open and build the `OAuth Assist for HA (macOS)` scheme.
7. Open Safari and enable the extension in Safari → Settings → Extensions.
8. Run the app again from Xcode. The app window should indicate the extension is 'On'.
9. In a new tab, click the extension's icon to open its popup.
10. Select `Manage providers...` and ensure the Duke provider profile is enabled.
11. Start the authentication process in Home Assistant and choose **Browser extension (OAuth Assist for HA)**.
12. **First sign-in:** Safari only applies User-Agent changes when Content Blockers are on for the site. With the Duke sign-in page open, turn Content Blockers on for it from the address bar, or in Safari → Settings → Websites → Content Blockers. You will likely need to click the `Open Website` button in Home Assistant again or restart the first sign-in.

### Legacy Chrome Extension
The previous Duke Energy-specific extension will continue to work for the time being and is available for [download here](https://github.com/crash0verride11/aiodukeenergy/releases/download/latest/chrome-extension.zip), however I will no longer be maintaining it.

### Manual Authentication
> On non-iOS devices, manually configuring the browser's user agent is required.

1. Make the integration identify as an iPhone. Duke rejects desktop browsers after authentication:
   - **Chrome/Edge:** DevTools (`F12`) → device toolbar (`Ctrl+Shift+M`) →
     iPhone.
   - **Firefox:** Responsive Design Mode (`Opt+Cmd+M` on Mac,
     `Ctrl+Shift+M` on Windows/Linux) → change the **Responsive** device
     dropdown to an iPhone, then load the sign-in link in that tab.
   - **Safari Desktop:** enable the Develop menu, then
     **Develop → User Agent → Safari — iOS 18 — iPhone**.

   In Chrome/Edge and Firefox, if the sign-in page was already open before you
   turned on device emulation, reload it so Duke sees the iPhone User-Agent.
2. Start the integration (or reauthentication), choose **Guided manual
   sign-in**, and open the sign-in link in that tab. Sign in.
3. Duke lands on a "Not Found" page whose address ends in `?code=…&state=…`.
4. Copy the **entire** address and paste it into **Callback URL**.
5. If the page says `access_denied`, the browser still looked like a desktop;
   repeat from step 1 with a fresh sign-in link.

Keep the setup form open until you submit the URL. Treat that URL as a sign-in credential and keep it out of issue reports and screenshots. You can reset your User-Agent when you are done.

#### If the sign-in fails

| What you see | Cause | What to do |
| --- | --- | --- |
| `access_denied` / "An error has occurred" instead of a code | Duke's login still saw a desktop browser | Apply the mobile User-Agent, then start a fresh sign-in |
| Duke Energy's home page instead of a code | Duke's login still saw a desktop browser | Apply the mobile User-Agent, then start a fresh sign-in |
| "Not Found" page with `code` and `state` in the address | This is the expected landing page | Copy the whole address into **Callback URL** |
| No `code` in the address | Sign-in did not complete | Reopen the current setup form's sign-in link with the mobile User-Agent applied |
| "That URL belongs to a different sign-in attempt" | The pasted URL came from a previous sign-in attempt | Open the sign-in link from the current form again and paste the new address |

## Configuration

### Per meter cost statistics

For external statistics, such as those the integration makes, Home Assistant only allows adding a running total of costs to the Energy dashboard. I've added a configuration window, available after setup, to select an entity tracking price or static price that the integration can use to calculate a running total cost statistic for you.

#### Setup

- On the integration page click the gear icon to open the configuration window
- Select each meter you want to track and select a price source
- Select `Save and apply`
- Backfilling historical data
    - Enabling recalculates cost for all stored usage of enabled meters, with a waiting screen, no reload needed. Usage before your price sensor's first recorded price gets the earliest price. A static price (or a `number`/`input_number`) reprices everything at the current rate, replacing any earlier rates
    - Disabled keeps existing costs. New costs are filled in as far back as your price sensor's history goes, or from the start of the current bill cycle (up to 30 days) with a static price
- Turning a meter's cost off keeps its history. Turning it back on fills the gap from a price sensor's history, or picks up at the current bill cycle with a static price
- If your price sensor is unavailable for a while, costs catch up once it's back

## FAQ

### I successfully added the integration, where is my data?

The integration downloads three years of data from Duke and Home Assistant needs time to calculate statistics based on your data. You can check the `Status` entity on any of your account devices to see if the integration is 'Fetching', 'Recording', or if data addition is 'Finished'.

### I don't see any usage or cost entities?

Only external statistics are created with a name such as `duke_energy:gas_333333_energy_consumption`. Since we only know historical data, we are not able to set a known current state. While it is possible to create entities with permanent `unknown` states this does not allow cost calculation (which is calculated from a current state) nor are they usable by additional dashboard card types.

### A meter was replaced. How do I remove its old device?

Once Duke stops reporting a meter (or an account), its device can be deleted from its device page. Its statistics are kept, so past usage stays in the energy dashboard. Devices Duke still reports can't be deleted.

### When is new data retrieved?

#### 09:00, 14:00, and 19:00 Eastern by default
* Change them under the integration's options → **Poll schedule**: any three whole hours from 06:00 to 22:00 Eastern, at least 2 hours apart
* +/- a random interval up to 1 hour
  * The integration SHA-256 hashes "{entry_id}:{YYYY-MM-DD}", takes the first 8 hex chars as an integer, maps it into [-1hr, +1hr] in milliseconds, and stores it as a timedelta.
* Stops polling after data retrieved successfully for all meters
* Consistent timing across restarts, different for every user, different every day
* Consistent offsets across intervals
