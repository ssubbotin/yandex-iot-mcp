# yandex-iot-mcp

[![PyPI](https://img.shields.io/pypi/v/yandex-iot-mcp)](https://pypi.org/project/yandex-iot-mcp/)
[![CI](https://github.com/ssubbotin/yandex-iot-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/ssubbotin/yandex-iot-mcp/actions/workflows/ci.yml)

MCP ([Model Context Protocol](https://modelcontextprotocol.io)) server for the
[Yandex Smart Home IoT API](https://yandex.ru/dev/dialogs/smart-home/) ([API reference](https://yandex.ru/dev/dialogs/smart-home/doc/en/concepts/platform-user-info)).
Lets AI assistants (Claude Code, Claude Desktop, and any other MCP client)
inspect and control devices connected to Yandex Smart Home / Alice.

## Tools

| Tool | Description |
| --- | --- |
| `list_households` | Households (homes) of the account |
| `list_devices` | All devices with rooms, types, capabilities and sensor values; optional `household` filter (name or ID) |
| `list_groups` | Device groups from the Yandex Home app; optional `household` filter |
| `get_device` | Full state of one device, including online/offline |
| `turn_on` / `turn_off` | On/off for sockets, lights, switches |
| `get_group` | Devices, capabilities and state of one group |
| `group_turn_on` / `group_turn_off` | On/off for a whole group in one call |
| `group_action` | Any capability action for a whole group (brightness, curtains open…) |
| `power_cycle` | Off → wait N seconds → on. Hard-reset gear plugged into a smart socket |
| `device_action` | Any capability action (range, mode, toggle, color_setting…) |
| `list_scenarios` / `run_scenario` | Inspect and trigger scenarios |

### Tools of the web API

The official API can only list and run scenarios, knows no alarms and cannot
change how the home is set up. These tools use the API of the
[yandex.ru/iot](https://yandex.ru/iot) page and need an
[account login](#account-login-optional) in addition to the OAuth token.

| Tool | Description |
| --- | --- |
| `get_scenario` | A scenario in full: triggers, steps, settings, schedule in local time |
| `set_scenario_schedule` | Change the time and the weekdays, or add one more schedule; everything else in the scenario stays |
| `reschedule_scenario_once` | Move the nearest planned launch ("today at 10 instead of 9"); any edit of the scenario before the old time brings the old launch back |
| `remove_scenario_date_trigger` | Remove what `reschedule_scenario_once` added, after the time it gives as `cleanup_after` |
| `set_scenario_active` | Switch a scenario on or off |
| `create_scenario` / `update_scenario` / `delete_scenario` | Edit scenarios; `dry_run` only validates |
| `list_scenario_launches` / `cancel_scenario_launch` | The nearest planned launch of each scenario; an edit brings a cancelled one back |
| `get_scenario_history` | Past launches and their details |
| `list_alarms` / `create_alarm` / `update_alarm` / `delete_alarm` | Alarm clocks of Yandex Stations, weekly or for one date |
| `get_device_configuration` | Home, room, hub, model and firmware of a device |
| `rename_device` / `move_device` / `delete_device` | Name and room of a device; remove it from the home |
| `list_rooms` / `create_room` / `update_room` / `delete_room` | Rooms and their homes, including empty rooms |
| `create_group` / `update_group` / `delete_group` | Device groups |
| `list_skills` / `refresh_skill_devices` / `disconnect_skill` | Connected integrations; look for new devices |

Times are local. For scenarios, the time zone is the `timezone` argument, else
the `YANDEX_IOT_TIMEZONE` variable (e.g. `Europe/Moscow`), else the zone of the
computer. Yandex stores a weekly schedule in UTC, so in a zone with daylight
saving time it moves by an hour when the clocks change.

## Getting an OAuth token

1. Create an app at [oauth.yandex.ru](https://oauth.yandex.ru): platform
   **Web services**, redirect URI `https://oauth.yandex.ru/verification_code`.
2. Grant it the **iot:view** and **iot:control** permissions ("Умный дом").
3. Open
   `https://oauth.yandex.ru/authorize?response_type=token&client_id=<CLIENT_ID>`
   in a browser, authorize, and copy `access_token` from the address bar.

## Account login (optional)

Only the tools of the web API need it; without it everything else works.

```bash
uvx yandex-iot-mcp login            # QR code in the terminal; --png FILE for an image
uvx yandex-iot-mcp status
```

Scan the code with the Yandex app and confirm.

> [!WARNING]
> The login stores an **x-token, which gives access to your whole Yandex
> account**, not only to the smart home. It is kept in
> `~/.config/yandex-iot-mcp/account.json`, readable only by you (mode 0600);
> set `YANDEX_IOT_ACCOUNT` to use another path. Do not copy, publish or
> commit this file. To log out, delete it and end the session in the
> [security settings](https://id.yandex.ru/security) of your Yandex ID.

The web API is not documented by Yandex and may change without notice. The
login follows [AlexxIT/YandexStation](https://github.com/AlexxIT/YandexStation)
(MIT).

## Usage

The package is published on PyPI as
[`yandex-iot-mcp`](https://pypi.org/project/yandex-iot-mcp/); `uvx` fetches it.

### Claude Code

```bash
claude mcp add yandex-iot --env YANDEX_IOT_TOKEN=<token> -- uvx yandex-iot-mcp
```

### Claude Desktop

```json
{
  "mcpServers": {
    "yandex-iot": {
      "command": "uvx",
      "args": ["yandex-iot-mcp"],
      "env": { "YANDEX_IOT_TOKEN": "<token>" }
    }
  }
}
```

### Example

> "The server is frozen again — power-cycle the socket it's plugged into."

The assistant finds the socket via `list_devices` and calls
`power_cycle(device_id, off_seconds=10)`.

### From source

```bash
uvx --from git+https://github.com/ssubbotin/yandex-iot-mcp yandex-iot-mcp
```

## Development

```bash
uv sync
uv run pytest
YANDEX_IOT_TOKEN=<token> uv run yandex-iot-mcp
```

The checks CI runs on every pull request:

```bash
uv run --only-group lint ruff check .         # lint, including the Bandit security rules
uv run --only-group lint zizmor .github/workflows
```

CI also audits the locked and the freshly resolved dependencies with
`pip-audit`, and runs the tests weekly against the newest releases.

### Releasing

Bump `version` in `pyproject.toml`, commit, then push a matching tag:

```bash
git tag v0.2.1 && git push origin v0.2.1
```

The `Release` workflow tests, builds and publishes to PyPI through
Trusted Publishing (no API token), then creates the GitHub release.

## License

MIT
