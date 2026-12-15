# Credits

This integration builds on [@hunterjm](https://github.com/hunterjm)'s original Duke Energy integration ([hunterjm/ha-dukeenergy](https://github.com/hunterjm/ha-dukeenergy)) and his [aiodukeenergy](https://github.com/hunterjm/aiodukeenergy) library. See the README for the full story.

## Contributors

- [@sam2kb](https://github.com/sam2kb), for changes ported from [sam2kb/ha-dukeenergy](https://github.com/sam2kb/ha-dukeenergy): resilience fixes, the diagnostics download, cost catch-up after price gaps, and an extra check on pasted sign-in addresses.
- [@jdahmen](https://github.com/jdahmen) (Jordan Dahmen), for [hunterjm/ha-dukeenergy#57](https://github.com/hunterjm/ha-dukeenergy/pull/57), an early proposal for manual sign-in with Duke.

## Original Inspiration

- [ludeeus/integration_blueprint](https://github.com/ludeeus/integration_blueprint) by [@ludeeus](https://github.com/ludeeus): the template hunterjm/ha-dukeenergy was created from, and the source of the MIT license this repository still carries.
- Home Assistant's [Opower integration](https://www.home-assistant.io/integrations/opower/) by [@tronikos](https://github.com/tronikos): the model for inserting utility usage as long-term statistics for the Energy dashboard, as hunterjm noted when adding Duke Energy to core ([home-assistant/core#125489](https://github.com/home-assistant/core/pull/125489)).
