# BlueLink for eisy / IoX

**Version:** 0.1.12  
**Platform:** Universal Devices eisy / IoX  
**Supported service:** Hyundai Bluelink (USA)

BlueLink integrates your Hyundai Bluelink account with your eisy home automation system. Monitor vehicle status, track vehicle location, and optionally control supported vehicle functions directly through IoX. The plugin automatically creates an individual node for each vehicle associated with your account, allowing vehicle information to be used in automation programs.

## Features

| Category | Available information |
| --- | --- |
| Security | Lock status, individual doors, trunk, hood, and any open window |
| Vehicle status | Engine running, climate control, defrost, odometer |
| Fuel and battery | Fuel level, low-fuel warning, remaining fuel range, 12V battery percentage |
| Warnings | Tire, washer fluid, brake fluid, and smart key battery warnings |
| Location | GPS latitude and longitude; optional street address, city, state, and named places |
| Diagnostics | Age of vehicle data in minutes and last command result |

Available values depend on the information returned by Hyundai for your vehicle.

## Getting Started

1. Install the BlueLink plugin on your eisy.
2. Open the plugin configuration page.
3. Enter your Hyundai Bluelink email address, password, and PIN.
4. Save the configuration.
5. After successful authentication, the plugin discovers the vehicles associated with your account and creates their IoX nodes.
6. Optionally configure vehicle names, remote commands, location features, and polling intervals.

If authentication is rejected, the plugin displays a notice and stops retrying to reduce the risk of an account lockout. Correct your credentials and use **Discover Vehicles** to retry. If Hyundai's login service is unreachable at startup, the plugin retries at the next short poll.

## Vehicle Names

Each discovered vehicle has a configuration parameter in the following format:

`name_<model>_<last 6 of VIN>`

For example, `name_tucson_000001`.

By default, the plugin uses the name supplied by Hyundai. Enter a custom name, such as `Joe Car` or `Mary Car`, and save the configuration.

- Renaming changes only the display name. The node address remains unchanged, preserving existing program and scene references.
- Leaving the name blank restores the Hyundai name.
- IoX removes unsupported punctuation and special characters from node names.
- Names saved in the plugin configuration take precedence over manual node renames after a restart.
- Use **Discover Vehicles** to add vehicles subsequently added to your Hyundai account. Name settings for vehicles no longer on the account may remain in the configuration.

## Remote Vehicle Commands

For safety, all remote vehicle-control commands are disabled by default. Enable only the functions you intend to use.

| Configuration parameter | Function |
| --- | --- |
| `all_commands` | Enable all remote vehicle-control commands |
| `cmd_lock` | Lock vehicle |
| `cmd_unlock` | Unlock vehicle |
| `cmd_climate_start` | Start climate control |
| `cmd_climate_stop` | Stop climate control |
| `cmd_hazard` | Activate hazard lights |
| `cmd_horn` | Activate horn and lights |
| `cmd_charge_start` | Start charging (EV only; untested) |
| `cmd_charge_stop` | Stop charging (EV only; untested) |

Enter `Yes` or `No` for each setting. The values `y`, `true`, and `1` are also accepted as Yes. Unrecognized values are treated as No and generate a log warning. Missing command settings are automatically added with a default of No.

A disabled command reports **Disabled** when invoked. **Refresh (Cached)** and **Force Refresh From Car** remain available regardless of these settings.

Remote commands operate a real vehicle. Use care when incorporating them into automated programs, particularly commands that unlock the vehicle or start climate control.

## Polling and Vehicle Refresh

The plugin uses the short and long poll intervals configured on the hub.

| Poll type | Default | Behavior |
| --- | --- | --- |
| Short poll | 900 seconds (15 minutes) | Reads cached information from Hyundai; minimum interval of 60 seconds |
| Long poll | 14,400 seconds (4 hours) | Requests updated information directly from the vehicle; minimum scheduled interval of 30 minutes |

**Refresh (Cached)** retrieves the latest cached information without requesting a forced vehicle refresh. **Force Refresh From Car** requests fresh vehicle data and bypasses the scheduled minimum interval.

Forced refreshes wake the vehicle's modem, consume some 12V battery power, and count toward Hyundai's daily request limit. Remote commands do not automatically trigger a forced refresh.

Saved polling intervals persist across plugin restarts and hub power cycles. Persistence across registration updates has not been verified.

### Hyundai Request Limits

Hyundai does not publish the exact daily request limit. Forced refreshes always request location information; cached reads request location at startup or when the odometer changes.

If Hyundai reports that the request limit has been reached, the plugin displays a notice and pauses scheduled forced refreshes for three hours. This is a plugin-defined recovery interval, not an official Hyundai reset period.

## Optional Location Features

GPS latitude and longitude are available independently of the optional location features. Street address lookup and named-place tracking are disabled by default and can be enabled separately.

| Configuration parameter | Description |
| --- | --- |
| `geocode` | Enable Street Address, City, and State |
| `places` | Enable Current Place |
| `place1_name`, `place1_lat`, `place1_lon` | First named location |
| `place2_name`, `place2_lat`, `place2_lon` | Second named location |
| `place3_name`, `place3_lat`, `place3_lon` | Third named location |
| `radius_unit` | Meters or Feet |
| `place_radius` | Distance used to determine whether the vehicle is at a named location; default 150 meters, supported range equivalent to 25–5,000 meters |

### Named Places

Configure up to three locations, such as Home, Work, or a frequently visited destination. Enter coordinates in decimal degrees, using negative values for west longitude and south latitude.

The plugin calculates the distance locally on your eisy. If multiple places match, the nearest matching place is selected.

| Current Place value | Meaning |
| --- | --- |
| 0 | Away |
| 1–3 | Configured named places |
| 255 | Not Tracked (no valid place configured) |

Current Place can be used in IoX programs. For example, a program could respond when the vehicle's reported location changes to Home. Location updates depend on data received from Hyundai; this is not continuous GPS tracking.

### Street Address Lookup and Privacy

When `geocode` is enabled, the plugin sends vehicle coordinates to the public OpenStreetMap Nominatim service to determine the street address, city, and state. Requests are cached and made only when the rounded position changes (approximately 11 meters), with at least 1.2 seconds between requests. Failed lookups are retried after 15 minutes, or one hour if the service refuses the request.

The last address is stored in `persist/bluelink_geocode.json` and deleted when geocoding is disabled. Address results may differ from the Hyundai app or omit a house number.

Named-place tracking is calculated locally and does not send coordinates to an external geocoding service.

Address data © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright). See the [Nominatim usage policy](https://operations.osmfoundation.org/policies/nominatim/) for service restrictions.

### Location Display Compatibility

The optional location properties appear on the vehicle node in eisy-ui, UD Mobile, and the IoX program editor. They are not currently displayed on the Java Admin Console's node status page, although IoX holds the values.

Disabling a location feature removes its optional properties. Programs referencing removed properties will no longer work as intended. Lock status and GPS coordinates are not removed by these switches.

Street Address, City, and State use named numeric values rather than native text because of eisy-ui status-update limitations. IoX programs can access the numeric slot, not the address text itself. Each property retains up to seven recent distinct text values in the IoX profile. Renaming a configured place may not immediately update its displayed name until Current Place changes.

## Startup and Recovery

Version 0.1.12 introduces a startup launcher to address a timing issue when eisy boots before MQTT, PG3, and IoX are ready.

The launcher waits up to 10 minutes for the configured MQTT broker. It then runs `main.py` and retries early startup timeout or connection failures at 15-second intervals, up to 40 attempts. Other failures or exhausted retries cause the launcher to exit with an error rather than leave a partially initialized process running.

Startup activity is recorded in `logs/debug.log` with a `launcher:` prefix. Startup uses cached vehicle data only; it does not force a vehicle refresh.

## Troubleshooting

| Symptom | Suggested action |
| --- | --- |
| Login rejected | Verify credentials and PIN, then use Discover Vehicles |
| Vehicle missing | Run Discover Vehicles |
| Remote command reports Disabled | Check the corresponding command configuration setting |
| Vehicle information appears stale | Check the data age, polling settings, and request-limit notices |
| Optional location properties missing | Verify the relevant configuration switch and check eisy-ui or UD Mobile |
| Current Place shows Not Tracked | Verify that at least one valid named place is configured |
| Plugin does not initialize after reboot | Review launcher messages in the debug log |

**Credential security:** The password is stored as a plain-text custom parameter. PG3 may write saved parameters to the debug log at startup. Remove credentials, PINs, VINs, and location information before sharing logs or configuration files.

## Known Limitations

- Hyundai USA only; other regions and Kia are not documented as supported by this plugin.
- Uses the unofficial community library `hyundai_kia_connect_api`, pinned to version 4.23.0. Hyundai service changes may interrupt functionality.
- Hyundai USA one-time password (OTP) authentication is not supported by the pinned library.
- EV charging commands and Start Climate have not been confirmed against a live vehicle.
- Seat heating and ventilation values are not exposed.
- Any Window Open remains blank when Hyundai supplies no window data.
- On FreeBSD, the documented virtual environment setup uses `python3 -m venv --system-site-packages .venv` because `pycryptodome` cannot be compiled in an isolated virtual environment.

## Testing and Validation

Live-account testing on a 2023 Hyundai Tucson confirmed authentication, discovery, cached reads, forced refresh, Lock, Unlock, Hazard Lights, and Horn and Lights. Custom vehicle names and optional location properties were also confirmed on a real hub, including after plugin restart.

The 0.1.12 startup recovery fix has been tested using simulated services and an end-to-end late-opening port test. A physical eisy reboot has not yet been verified for this release. Automated tests do not make network calls.

## Release Highlights

| Version | Changes |
| --- | --- |
| 0.1.12 | Startup launcher and recovery from early service availability failures |
| 0.1.10–0.1.11 | Corrected address display after plugin restart; 1.5-second spacing between slot updates in 0.1.11 |
| 0.1.9 | Custom vehicle names with persistent configuration |
| 0.1.8 | Moved optional location properties onto vehicle nodes; removes legacy Location nodes at startup |
| 0.1.6–0.1.7 | Introduced optional address lookup and named places |
| 0.1.5 | Added configurable remote command permissions |

## Third-Party Software and License Notice

BlueLink uses the community Hyundai/Kia Connect API library and is not an official Hyundai integration.

Development referenced the [Hyundai-Kia-Connect repositories](https://github.com/orgs/Hyundai-Kia-Connect/repositories). The included LICENSE.md lists the referenced sources as MIT-licensed and contains the MIT license for this plugin. Upstream attribution and license compliance should be verified before redistribution. Review the applicable license terms before relying on or redistributing this plugin.

See `LICENSE.md` for full third-party attribution.
