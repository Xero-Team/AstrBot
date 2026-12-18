# Plugins

AstrBot calls plugins Stars. A Star can register commands, tools, event listeners, and optional Dashboard pages.

Open **Extensions → AstrBot Plugins**. The per-profile plugin set is under **Config → select a profile → Plugin**. Development is in the [plugin guide](/en/dev/star/plugin-new).

## Manage in WebUI

The **AstrBot Plugins** tab enables, disables, reloads, and uninstalls plugins, and shows load errors.

Plugins with an available update are listed first so you can handle them before anything else; they return to their original position once updated.

Updating a plugin opens a confirmation dialog. The confirm button shows progress while the update runs, and **Update All Plugins** keeps any failure listed inside its own dialog. When the selected marketplace record provides a `changelog_url`, the dialog shows the target version's changelog before you confirm; if it fails to load, you can still continue the update. When a plugin has no detected update, the same dialog asks you to confirm a forced update instead.

After load, unload, reload, enable, or disable, AstrBot immediately rebuilds the command catalog and refreshes enabled Telegram / Discord native command surfaces. You do not wait for the next message.

Failed plugins also appear as cards under **Installed** marked **Failed to load**, with the error on the card and a **Failed to Load Plugins** panel at the top of the tab. You can update a failed plugin to a newer version from the card or panel; if the new version fails to load, the previous files are restored. Fix the environment or code, then reload without restarting the process.

In the detail page's **Info** section, **Contributors** shows the people credited on the plugin and any public email addresses or homepages they provide. If no contributors are listed, **Author** shows the publisher. The section also shows links to the plugin homepage, issue tracker, documentation, community, and funding pages when available.

The bottom-right **+** installs from a repository URL or a local file. Quote URLs that contain `&` or `#`. The same quoting applies to the command installer.

Enable and disable require `extension.manage`. URL installs require `extension.plugin_install` and a Dashboard step-up. See [Authorization](./authorization).

## Marketplace

The **AstrBot Plugin Market** tab uses an upstream compatibility source, not an official market for this fork:

1. It requests the upstream `cloud.astrbot.app` market JSON first;
2. On failure it falls back to `AstrBotDevs/AstrBot_Plugins_Collection` and its CDN.

Appearing in that list does not mean the plugin runs on this branch. This fork requires Python 3.15+ and does not support the old plugin API.

Category filters come from the selected market source. Select a chip above the plugin list to filter; each chip shows its plugin count. When the current market source has no usable categories, the row shows only **All** and the total plugin count. An overflowing row scrolls horizontally or expands with the arrow.

AstrBot checks the `astrbot_version` range in the plugin metadata before installing. If the range excludes the current version, the marketplace disables the install button, and repository URL or ZIP upload installs are rejected and removed without leaving a plugin record. There is no override.

Plugins that need a Dashboard page must declare both:

- `requires.dashboard_extension: 1`
- an Extension Protocol v1 `assets.v1.json` manifest

Neither this fork nor upstream guarantees third-party plugin safety. The protocol is in [Dashboard extensions](/en/dev/star/plugin-dashboard-extension).

## Per-profile plugin set

Profile field `plugin_set` defaults to `["*"]`: every plugin that is **not disabled on the plugin page**. An empty list means this profile uses no plugins.

Priority:

1. Global disable on the plugin page: profile checkboxes do not load it.
2. Profile `plugin_set`: limits plugins for that profile.
3. [Custom rules](./custom-rules) session plugin lists: narrow further per UMO.

Different profiles can enable different sets. Saving rebuilds that profile's command catalog.

## Commands

- `/plugin list`: list loaded plugins.
- `/plugin show <plugin-name>`: version, author, and registered commands.
- `/plugin disable <plugin-name>`: disable; needs `extension.manage`.
- `/plugin enable <plugin-name>`: enable; needs `extension.manage`.
- `/plugin install <repository-url>`: install; needs `extension.plugin_install` and Dashboard step-up.

`/plugin` alone prints the subcommand tree. Example:

```text
/plugin install 'https://example.com/plugin.git?ref=main&source=manual#install'
```

The old short name `/plugin ls` is not an alias. See [Built-in commands](./command).

## Common misconfigurations

1. Marketplace install succeeds, then startup logs a Python or API incompatibility.
2. The plugin is disabled on the plugin page, but you keep ticking it in `plugin_set`.
3. The plugin ships a Dashboard page without `requires.dashboard_extension: 1`, so the page never appears.
4. Installing from an IM message without step-up rights.
