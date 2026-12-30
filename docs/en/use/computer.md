# Computer Use

Computer Use controls whether an Agent can execute code, access files, run Shell commands.

## Mode Selection

In WebUI, open:

- `Config -> select a profile -> AI -> Capabilities -> Agent Computer Use`

The key option is `Computer Use Runtime`:

- `none`: disables Computer Use; Shell, Python, filesystem, and related tools are not mounted. Skill manuals still load through `read_skill` and do not require Computer Use.
- `local`: executes on the host machine where AstrBot is running. Use this when the Agent needs local files, command-line tools, or local dependencies.

Use `local` only when direct host access is required. Legacy configurations with a removed runtime value are treated as `none`.

## Local Mode

`local` mode mounts Computer Use tools into the host environment where AstrBot runs. The Agent can call the host Shell, host Python, and host filesystem tools.

This means the Agent's boundary is close to the AstrBot process itself. What it can access depends on the system permissions, runtime user, working directory, and operating-system restrictions of the AstrBot process.

### Workspace

In `local` mode, AstrBot prepares a workspace for each session:

```text
data/workspaces/{normalized_umo}
```

`{normalized_umo}` is derived from the current session's `unified_msg_origin`; characters unsuitable for filenames are replaced with `_`.

Relative paths passed to local filesystem tools are resolved under this workspace. For example:

```text
notes/todo.txt
```

is resolved as:

```text
data/workspaces/{normalized_umo}/notes/todo.txt
```

The local Shell tool also runs with this workspace as its current working directory.

> [!NOTE]
> The local Python tool executes code through AstrBot's current Python environment. When Python code reads or writes files, use explicit absolute paths or prepare files through filesystem tools in the workspace first.

### Local Tools

`local` mode mainly provides:

- `Shell`: executes host shell commands. Windows uses PowerShell (`pwsh` when installed, otherwise Windows PowerShell 5.1); Linux/macOS follow Unix-like shell semantics.
- `Python`: executes Python code in AstrBot's current Python environment.
- `File read`: reads text, image, spreadsheet, and other supported files.
- `File write`: writes UTF-8 text files; relative paths default to the current workspace.
- `File edit`: replaces exact text in files.
- `Grep search`: searches file contents through ripgrep.

`local` mode does not mount remote upload/download or browser automation tools.

Each role has a Shell command filter in the local permission table. **Blocklist** (the default) blocks commands containing any listed pattern as a case-insensitive substring, ignoring repeated whitespace; an empty list blocks nothing. **Allowlist** allows only exact, case-sensitive command lines; an empty list blocks all Shell commands. **Unrestricted** disables filtering. Filter edits apply to commands started after saving without invalidating existing sessions. Invalid saved filter values fail closed. Commands run inside the OS sandbox skip the built-in default blocklist; custom blocklist entries and allowlists still apply there. This filter is not a complete security sandbox and should not be treated as one.

### Permission Model

In the local permission table, open the **File access scope** menu to read each option's description. **Workspace** restricts access to the session workspace, temporary directories, and skill files. **Entire environment** (formerly **Host files**) allows access to files permitted by the account running AstrBot. In Docker, this means files inside the container and mounted files, not all files on the Docker host. **Disabled** prevents file access through local Computer Use tools. These descriptions now appear under the corresponding menu options instead of below the table. Hover over or tap the question mark after “All files in the environment where AstrBot runs.” for details about account permissions and Docker file access.

> [!IMPORTANT]
> **File access scope** applies only to AstrBot's built-in local file and code-execution tools. Plugin and MCP tools can access files according to the permissions of the environment where they run:
>
> - **Plugins:** After the per-tool permission check, AstrBot calls the plugin's `@filter.llm_tool` handler in AstrBot's Python environment.
> - **Local MCP (stdio):** AstrBot starts the server as a child process in its local environment.
> - **Remote MCP (Streamable HTTP or SSE):** AstrBot connects to an existing server. The tools run in that server's environment, which may be on another machine.
>
> This fork provides only the **local** runtime for Agent Computer Use. It does **not** automatically isolate plugin handlers or MCP servers.
>
> Under **Extensions → Handlers → Function Tools**, disable plugin and MCP tools you do not need and restrict who can use each remaining tool. These permissions control who can call a tool, not which files it can access.

New installations use the same nested defaults on Windows, Linux, and macOS. Members get workspace files without execution, network mode `off`, and Unix socket mode `deny`. Administrators get entire-environment execution, network mode `unrestricted`, both private-network and loopback flags enabled, no filesystem deny rules, and Unix socket mode `allow_all`. Existing saved permissions are preserved, including a member file access scope that was explicitly set to **Disabled**. The legacy Windows member default has the same saved value as a deliberate opt-out, so the fork does not rewrite it during upgrade; choose **Workspace** in the permission table when member file access is wanted.

### Windows sandbox

On Windows 10/11, including Home editions, AstrBot isolates restricted code execution with AppContainer:

1. Open **Config → AI → Capabilities → Agent Computer Use** and set **Computer Use Runtime** to **Local machine**.
2. Under **Local Permission Policies**, select **Workspace** for the role that needs computer access.
3. Check **Allow code execution** and, if the code needs network access, **Allow execution network access**. Leave execution unchecked when only file access is needed.
4. Save the configuration and restart AstrBot. If Windows asks for approval during startup, allow it to finish sandbox setup.

Windows isolation supports workspace file access only. Selecting **Entire environment** keeps execution networking on and shows a locked networking badge; switch back to **Workspace** to control networking yourself. If execution is marked **Inactive** or a sandbox setup message appears, expand **View diagnostic details** for the cause. Approving a previously declined Windows prompt requires a restart.

Native execution is exactly the administrator tuple `host` / `unrestricted` / both address flags enabled / no deny rules / socket `allow_all`. It runs directly under the AstrBot account without process isolation and provides none of the sandbox guarantees described below. Any deviation, including a workspace scope, a domain rule, a disabled address flag, a filesystem deny rule, or a socket deny mode, requires a real sandbox backend. If that backend is unavailable, code execution is disabled without widening file access or rewriting the saved policy. The permission matrix marks unavailable execution as **Inactive**; hover over or select the adjacent help icon to see the cause. When local isolation is unavailable, all permission columns stay visible: workspace code execution cannot be enabled and is labeled **Requires isolation**, full-environment execution remains available through the native tuple, network controls are locked with a hint when networking is still effectively enabled, and a warning banner explains why isolation is unavailable with an expandable **View diagnostic details** section when a startup probe error is reported. Restoring isolation and restarting AstrBot makes the saved policy effective again.

### Nested sandbox policy

Each role stores this shape under `provider_settings.computer_use_local_permissions.<role>`:

```json
{
  "allow_execution": true,
  "filesystem_scope": "workspace",
  "shell_command_mode": "blocklist",
  "shell_command_blocklist": ["rm -rf", "sudo", "shutdown"],
  "shell_command_allowlist": [],
  "network": {
    "mode": "allowlist",
    "allowed_domains": ["example.com", "*.example.org:8443"],
    "denied_domains": ["blocked.example.com"],
    "allow_private_network": false,
    "allow_loopback": false
  },
  "filesystem": {
    "deny_read": ["~/.ssh", "/srv/private-secret.env"],
    "deny_write": ["/srv/shared"]
  },
  "unix_sockets": {
    "mode": "deny",
    "allowed_paths": []
  }
}
```

`filesystem_scope=none` forces execution off and network off. Execution off forces network off. Network mode `off` forces socket mode `deny` with no allowed paths. `shell_command_mode` selects `blocklist`, `allowlist`, or `none`; both lists are kept when switching modes so the other mode's entries survive. The old flat `allow_network` key is migrated once, then never read at runtime. A legacy `allow_network=true` becomes `unrestricted` with both address flags enabled so its previous reachability is preserved; `false` or a missing value becomes `off`.

### Network policy

- `off`: sandboxed workloads cannot use direct IP, host loopback, or Unix-socket egress. Only the isolated loopback inside the sandbox is available for its own IPC.
- `allowlist`: only approved destinations can leave through the authenticated AstrBot proxy. `allowed_domains` entries are exact names, `*.example.com` subdomain rules, canonical IP literals, or `*`, with an optional port. Deny rules always win.
- `unrestricted`: no domain allowlist, but traffic still goes through the proxy. It does not mean direct IP egress. Built-in metadata, link-local, multicast, unspecified, reserved, broadcast, and host-interface guards still apply.

`allow_private_network` and `allow_loopback` opt into RFC1918/ULA/CGNAT/site-local and loopback classes. Metadata, link-local, multicast, unspecified, reserved, broadcast, and host-interface addresses stay denied. A canonical IP literal in the allowlist explicitly permits that IP and port even when its class is otherwise blocked, unless a more specific deny rule wins. IPv4-mapped, 6to4, NAT64, and other embedded IPv4 forms only add denials.

The proxy performs host-side DNS once, pins the numeric address for the connection, and never asks the sandbox to resolve names. HTTPS uses `CONNECT`, so normal certificate verification succeeds with the host's system or certifi CA store. Plain `http://` absolute-form requests are supported; absolute-form `https://` is rejected because TLS termination/MITM is out of scope. A plain-HTTP proxy connection carries one request: the declared body is forwarded, then the connection is closed after the origin response, so client bytes such as a pipelined follow-up request are never relayed. `Proxy-Authorization` authenticates exactly one invocation lease and is consumed, never forwarded. Direct SSH, Git-over-SSH, and SOCKS-only workloads that bypass the configured HTTP/SOCKS proxy are not covered.

Proxy tokens are random per invocation and reach the sandbox only through inherited environment variables, never launcher argv or inline Python source. The following environment names are overridden after any caller values, in every case variant: `HTTP_PROXY`, `HTTPS_PROXY`, and `ALL_PROXY`; `NO_PROXY`/`no_proxy` are empty. Supported SOCKS clients use `socks5h` so the proxy, not the workload, resolves the hostname. Dynamic-loader and glibc module variables such as `LD_*`, `DYLD_*`, and `GCONV_PATH` are removed from the launcher environment so caller-provided `env` values cannot execute code in `bwrap` or `sandbox-exec` before isolation begins.

### Filesystem deny policy

`deny_read` and `deny_write` accept absolute or `~`-based host paths. `~` expands against the AstrBot OS account at configuration/load time, not the sandbox `HOME`. Paths and globs use `pathlib.PurePath.full_match` style `*`, `?`, `[]`, and `**` semantics with normalized separators, must have a literal existing traversal anchor, and reject trailing separators, NUL bytes, and platform-inappropriate drive or UNC forms. A relative or anchorless pattern such as `**/.env` is invalid instead of silently scanning `/`. When a glob matches a directory, the rule also covers that directory's descendants, matching the launch masks used inside the sandbox.

On Linux, deny masks are applied after every workspace, host, Python-prefix, and proxy grant. A write denial binds the target read-only; a read denial masks files with an empty file and directories with a writable tmpfs whose contents disappear when the process exits. Globs expand once at launch with at most 1,024 masks and 10,000 visited directories. A missing literal target, an unreadable traversal, or an overflow fails the whole launch; rules never create their targets. A glob cannot cover paths created after launch.

On macOS, the same bounded expansion produces literal Seatbelt deny rules ordered after every grant. File tools, document reads, image conversions, and grep use the same resolved policy in workspace and host scope. Read/write/edit checks run before opening a file or creating parents. A denied symlink or resolved target fails. macOS deny matching folds case and Unicode normalization because default volumes are case-insensitive; on a case-sensitive volume this can also deny a separately named case variant. These masks are launch-time path masks, not inode-level secret isolation: a preexisting hard-link alias can still reference the same inode outside a denied path. Read, write, and edit tools reject multiply linked files and symlinks. Grep runs inside the sandbox when deny rules apply, so it enforces path masks but cannot add the hard-link check; process-level hard-link aliases remain a documented limitation.

Local grep applies deny masks through the sandbox backend. If the required `rg` executable or backend is unavailable, the tool fails closed with a generic error; it never falls back to direct host execution.

### Unix sockets

- Linux `deny` blocks `socket(AF_UNIX)`, `socket(AF_VSOCK)`, and `io_uring_setup` with `EACCES` in the workload branch. Anonymous `socketpair(AF_UNIX)` stays allowed because it has no path or abstract name and `asyncio` needs it for its self-pipe. The unfiltered bridge is forked first and keeps working through the proxy Unix sockets; the workload inherits no Unix, ring, or bridge descriptor. `allow_all` installs no deny filter.
- macOS `deny` blocks Unix socket family creation and pathname/abstract connections. `allowed_paths` is macOS-only and accepts normalized literal socket paths, not globs. Linux rejects nonempty `allowed_paths` instead of ignoring them. `allow_all` on macOS reopens outbound Unix sockets as a whole rather than per path.
- Network mode `off` always uses socket mode `deny`. Windows does not support process isolation; its native file security remains separate from these settings.

When any sandbox component fails, a required backend or filter is missing, or the kernel/architecture is unsupported, execution fails closed. There is no native fallback. Active tunnels close, leases are revoked, and tools receive a bounded generic error. Denial logs and results contain only bounded reason and redacted target metadata; tokens, credentials, and host paths are not returned to the model.

Windows supports workspace-scoped file reading, writing, and editing through native file handles. File operations reject symbolic links, directory junctions, and multiply linked files. Local process isolation is still unsupported on native Windows; administrators can execute code with entire-environment access and networking.

Computer Use uses the unified authorization service. There is no “Require AstrBot admin permission” switch. Typical actions include:

- `tool.local_exec`
- `tool.python_exec`
- `tool.file_read`
- `tool.file_write`

`tool.computer_use` is reserved for third-party computer-use tools; no built-in tool currently declares it. It stays in the high-risk and WebChat hard-strip sets so such tools cannot bypass authorization.

`tool.file_read` is available to current-session members and above, still subject to path limits. `tool.local_exec`, `tool.python_exec`, `tool.file_write`, `tool.mcp_write`, and `tool.computer_use` are instance-scoped high-risk actions: an authenticated Dashboard-driven WebChat may use them only in its current session/config after the WebChat one-time step-up. An IM sender bound as `instance_operator` on that config may use the same set without step-up. Global control-plane actions remain Dashboard-only; anonymous WebChat, plugins, agents, API keys, and unbound IM members do not inherit Dashboard roles. Path, Prompt, and declared-tool restrictions still apply.

In `local` mode, ordinary session members may read:

- `data/skills`
- `data/plugins/*/skills` (read-only, for plugin-provided Skills)
- the current session's `data/workspaces/{normalized_umo}`
- AstrBot temporary directories
- `.astrbot` under the system temporary directory

Writes and edits remain limited to the current session workspace and temporary directories. Bind the IM sender as `instance_operator` on that config from the Dashboard [authorization page](/en/use/authorization). `/admin grant` only creates current-session `session_admin`; it does not turn an IM user into a global operator. See [Architecture](/en/dev/architecture#unified-authorization) for the developer model.

## Skills

Skills are reusable instruction bundles for Agents. They are usually stored under `data/skills`, and each Skill contains a `SKILL.md`.

The relationship between Skills and Computer Use is:

- Skills tell the Agent what to do.
- Computer Use decides whether the Agent can execute those steps.

For example, a Skill may ask the Agent to read files, run scripts, and generate a report. If `Computer Use Runtime` is `none`, the Agent may see the Skill instructions, but it cannot call Shell or Python to execute them.

In `local` mode, the Agent reads local Skills.

For more details, see [Anthropic Skills](/en/use/skills).
