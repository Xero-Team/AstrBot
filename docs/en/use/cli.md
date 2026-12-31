# CLI Commands

The AstrBot CLI initializes runtime roots, starts AstrBot, updates common settings, and manages plugins. This fork does not publish an independent PyPI package, so this page assumes you completed the [source deployment](/en/deploy/astrbot/cli), ran `uv sync`, and execute commands from the repository root.

Tables below use `astrbot` as the command name. In a source checkout, use the complete prefix:

```bash
uv run astrbot --help
```

## Top-Level Commands

| Command                   | Purpose                                                                            |
| ------------------------- | ---------------------------------------------------------------------------------- |
| `astrbot init`            | Initialize the CLI runtime root; defaults to cwd, overridable with `ASTRBOT_ROOT`. |
| `astrbot run`             | Start AstrBot in the foreground.                                                   |
| `astrbot install-browser` | Install Playwright Chromium for local text-to-image rendering.                     |
| `astrbot conf`            | Read or update common config values.                                               |
| `astrbot password`        | Change the WebUI login password interactively.                                     |
| `astrbot plug`            | Create, install, update, remove, or search plugins.                                |
| `astrbot client`          | Query the running AstrBot Dashboard API read-only.                                 |
| `astrbot help`            | Show CLI help.                                                                     |
| `astrbot --version`       | Show the CLI version.                                                              |

## Initialize and Start

For the first CLI-mode run:

```bash
uv run astrbot init
uv run astrbot run
```

`init` creates the `.astrbot` marker and `data/` subdirectories, then checks Dashboard assets. Use `astrbot init --yes` (or `-y`) only to skip its first-install directory confirmation; it does not bypass the lock, initial-password setup, or any other confirmation. The direct source entry point, `uv run main.py`, does not require this marker.

The CLI resolves its runtime root from `ASTRBOT_ROOT` when set, otherwise the current working directory. That matches `main.py`. The CLI does not use the packaged Desktop home-directory default.

`astrbot run`, `uv run main.py`, and the image `CMD` share `data/astrbot.lock`. One process may own a given `data/` directory; a second instance fails before opening the database. The lock is advisory: the operating system releases it when the process exits, and a leftover lock file does not hold the lock. On POSIX the helper also `flock`s `data/`, so unlinking a held `astrbot.lock` cannot admit a second process. The former `<root>/astrbot.lock` is unused. `astrbot init` uses the same lock after the install-directory confirmation.

Common `run` options:

| Option              | Purpose                                                                |
| ------------------- | ---------------------------------------------------------------------- |
| `-p, --port <PORT>` | Temporarily override the WebUI port.                                   |
| `-r, --reload`      | Enable plugin auto-reload.                                             |
| `--reset-password`  | Reset the random initial password and show it on an attached terminal. |

```bash
uv run astrbot run --port 6185
uv run astrbot run --reload
uv run astrbot run --reset-password
```

The CLI has no remote-bind shortcut. Remote access still requires `dashboard.host` or `ASTRBOT_DASHBOARD_HOST`; see [WebUI](/en/use/webui).

The source entry point also supports password reset:

```bash
uv run main.py --reset-password
```

You can also set `ASTRBOT_RESET_DASHBOARD_PASSWORD=1` for a single launch of `astrbot run` or `python main.py`. Restarting from the WebUI will not reset the password again.

> [!WARNING]
> If your shell or container configuration keeps this variable set, each new launch from that environment will reset the password again. Remove it from the launch environment after the reset.

## Local T2I Browser

Run this once before enabling T2I or plugin HTML rendering:

```bash
uv run astrbot install-browser
```

The command asks Playwright in the current Python environment to install Chromium. It does not start AstrBot.

## Query the Running Instance Read-Only

`astrbot client` is a thin wrapper over the existing loopback `/api/v1` HTTP API. It adds no new entry boundary or separate authentication. Create an API Key in WebUI **Settings** and place it in `ASTRBOT_API_KEY` (or pass `--api-key`); the key is never logged or echoed in error output.

| Command                          | Purpose                                 | Required scope |
| -------------------------------- | --------------------------------------- | -------------- |
| `astrbot client stats`           | Show usage and runtime statistics       | `stats`        |
| `astrbot client provider-tokens` | Show provider token usage               | `stats`        |
| `astrbot client bots`            | List available bots and platforms       | `im`           |
| `astrbot client sessions`        | List chat sessions with pagination      | `chat`         |
| `astrbot client status`          | Show the running version and start time | none           |

```bash
export ASTRBOT_API_KEY="<your-api-key>"
uv run astrbot client --port 6185 stats --sections daily_usage
uv run astrbot client bots --json
```

`--host` accepts loopback addresses only (`127.0.0.1`, `::1`, or `localhost`) and defaults to `127.0.0.1:6185`. `--json` prints the raw JSON response for piping; otherwise output is readable key/value lines. 401, 403, timeouts, non-JSON responses, and responses above 4 MiB produce generic errors without printing server text, URLs, or the key.

## Configuration

```bash
uv run astrbot conf get
uv run astrbot conf get dashboard.port
uv run astrbot conf set dashboard.port 6185
```

Supported common keys include `timezone`, `log.level`, `dashboard.port`, `dashboard.username`, `dashboard.password`, and `callback_api_base`. Password updates write a PBKDF2 hash to `pbkdf2_password` and clear the legacy `password` field. Do not generate a hash manually. `conf set dashboard.password` never accepts the password as an argument: omit the value for a hidden prompt or pass `-` to read it from standard input.

The dedicated interactive command is also available:

```bash
uv run astrbot password
uv run astrbot password --username admin
```

## Plugins

```bash
uv run astrbot plug list
uv run astrbot plug list --all
uv run astrbot plug search <QUERY>
uv run astrbot plug install <MARKET_NAME>
uv run astrbot plug update [NAME]
uv run astrbot plug remove <NAME>
uv run astrbot plug new <NAME>
```

### Install from a Local Directory

Since v4.26.3, the CLI can copy a local plugin directory directly:

```bash
uv run astrbot plug install ../my-plugin
```

The directory must contain `metadata.yaml`; its `name` must be a valid single-directory name, and `data/plugins/<name>` must not already exist.

For development, editable mode creates a directory link so source changes are visible immediately:

```bash
uv run astrbot plug install --editable ../my-plugin
# Short form
uv run astrbot plug install -e ../my-plugin
```

Editable mode depends on operating-system symlink support and permissions. Do not treat the link as a complete plugin copy when publishing or moving an instance. Editable installs cannot be updated in place with `astrbot plug update`; the command refuses and asks you to reinstall instead.

### Update a Plugin

`astrbot plug update` creates a hidden temporary backup beside the plugin directory and removes it after a successful update. If the update fails, the backup restores the original directory. Do not move or delete that backup directory during the update, and do not treat it as a long-term backup.

### Proxy

Marketplace installs and updates accept a GitHub URL-prefix mirror. It must be a validated public HTTPS origin, not a generic HTTP forward proxy:

```bash
uv run astrbot plug install example-plugin --proxy https://gh-proxy.example.com
uv run astrbot plug update --proxy https://gh-proxy.example.com
```

## Help

```bash
uv run astrbot help
uv run astrbot help run
uv run astrbot plug --help
uv run astrbot --version
```
