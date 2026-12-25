# Configuration Guide (`config.toml`)

All apps, patch sources, versions, and patch settings are declaratively defined in [`config.toml`](config.toml).

---

## 1. Quick Start: Adding a New App

Adding an app is as simple as defining its section, package name, and at least one download source:

```toml
[Twitch]
id = "tv.twitch.android.app"
apkmirror_url = "https://www.apkmirror.com/apk/twitch-interactive-inc/twitch/"
patches_source = "arandomhooman/hoomans-morphe-patches"
included_patches = [
  "7TV and BTTV emotes",
  "Block live ads",
  "Fix login"
]
```

---

## 2. Global Settings (`[general]`)

The `[general]` table defines fallback defaults for all apps:

| Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `keystore` | `string` | `"keystore.keystore"` | Path to the keystore file used for signing release APKs. If missing, automatically generated, copied to `build/output/`, and uploaded with the release and as a workflow artifact. |
| `keystore_alias` | `string` | `"vietanhbui2000"` | Keystore entry alias. |
| `keystore_password` | `string` | `"1234567890"` | Keystore and key password. |
| `default_cli_source` | `string` | `"MorpheApp/morphe-desktop"` | Default GitHub repository for Morphe CLI. |
| `default_cli_version` | `string` | `"latest"` | Default Morphe CLI release strategy: `"latest"` (stable release), `"beta"` (pre-release), or a specific tag. |
| `default_patches_source` | `string` | `"MorpheApp/morphe-patches"` | Default GitHub repository for `.mpp` patch bundles. |
| `default_patches_version` | `string` | `"latest"` | Default patches release strategy: `"latest"` (stable release), `"beta"` (pre-release), or a specific tag. |

```toml
[general]
keystore = "keystore.keystore"
keystore_alias = "vietanhbui2000"
keystore_password = "1234567890"
default_cli_source = "MorpheApp/morphe-desktop"
default_cli_version = "latest"
default_patches_source = "MorpheApp/morphe-patches"
default_patches_version = "latest"
```

---

## 3. App Settings (`[AppName]`)

The section header (`[YouTube]`, `[YouTube-Music]`, etc.) directly defines the application's display name and output artifact base name (`build/output/{AppName}_v{version}_{arch}_{patch-maker}.apk`, where `{patch-maker}` is the GitHub owner of `patches_source`; universal builds omit `_{arch}` and combined archs are joined with `-`, e.g. `YouTube_v21.18.168_MorpheApp.apk`).

### Core Properties

| Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `enabled` | `boolean` | `true` | Set to `false` to temporarily skip building this app. |
| `id` | `string` | **Required** | The Android application package identifier (e.g. `com.google.android.youtube`). Used by Morphe CLI to query compatible versions and filter patches. |
| `version` | `string` | `"auto"` | Target version strategy:<br>• `"auto"`: Selects the version that the most patches support, and the newest one if several tie.<br>• `"latest"`: Always selects the newest version of the app from the patch bundle, even if it does not support all patches.<br>• `"beta"`: Like `"latest"`, but also counts versions the patch bundle marks as experimental.<br>• `"X.Y.Z"`: Pins an exact version (e.g. `"21.18.168"`). |
| `arch` | `string` or `list[string]` | `"auto"` | Target architectures to build. Supported values:<br>• `"auto"`: Builds one APK from the best package published for that version: universal if available, otherwise the package that covers the most architectures (`arm64-v8a + armeabi-v7a` beats `arm64-v8a` alone). When two packages cover the same number, the one with more common architectures wins, in this order: `arm64-v8a`, `armeabi-v7a`, `x86_64`, `x86`. Sources without an architecture list (APKPure, Internet Archive, direct) fall back to universal.<br>• `"all"`: Discovers, downloads, and builds all available architecture packages published for that version.<br>• `["universal"]`, `["arm64-v8a", "armeabi-v7a"]`, `["arm64-v8a", "x86_64"]`: Downloads and builds one APK per listed architecture. |
| `dpi` | `string` | `""` | Optional DPI selector for APKMirror (e.g. `"nodpi"`, `"anydpi"`, `"120-640dpi"`). |

`"auto"` and `"all"` replace any other entries in an `arch` list. Without a `dpi`, APKMirror downloads prefer `nodpi`.

A misspelled setting is reported as a warning. A missing `id`, `enabled` and `exclusive_patches` values in quotes, or an `arch` or `patcher_args` that cannot be read stop the build with an error.

If the patch bundle supports any version of the app, `"auto"`, `"latest"` and `"beta"` have nothing to choose from: pin an exact `version`.

On APKMirror, variants for Android 12L (listed as `Android 12L+`) are only used when no other variant matches the architecture.

### Download Sources (Fallback Chain)

The builder attempts downloaders in priority order based on which URLs are provided:

| Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `apkmirror_url` | `string` | `""` | APKMirror category/app URL. Automatically handles bundle merging and Cloudflare challenges. |
| `apkpure_url` | `string` | `""` | APKPure app URL. Downloads APK or `.xapk` bundles. |
| `ia_url` | `string` | `""` | Internet Archive directory URL containing pre-uploaded stock APKs. |
| `direct_url` | `string` | `""` | Direct download URL. Supports `{version}` and `{arch}` template variables. |

### Patcher & Prebuilts Overrides

| Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `cli_source` | `string` | `general.default_cli_source` | Override CLI GitHub repository for this specific app. |
| `cli_version` | `string` | `general.default_cli_version` | CLI release strategy (`"latest"`, `"beta"`, or specific tag e.g. `"v1.14.0"`). |
| `patches_source` | `string` | `general.default_patches_source` | Override patches GitHub repository for this specific app. |
| `patches_version` | `string` | `general.default_patches_version` | Patch release strategy (`"latest"`, `"beta"`, or specific tag e.g. `"v1.40.0"`). |

### Patch Rules

| Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `exclusive_patches` | `boolean` | `false` | If `true`, disables all default patches and only applies patches listed in `included_patches`. |
| `included_patches` | `list[string]` | `[]` | List of non-default patches to explicitly enable. |
| `excluded_patches` | `list[string]` | `[]` | List of default patches to explicitly disable. |
| `patcher_args` | `string` | `""` | Arbitrary additional flags passed directly to Morphe CLI. |

A patch that fails to apply is left out and listed in the build summary. The app fails if no patch was applied, if its MicroG patch (`MicroG support` or `GmsCore support`) failed, or if the stock APK turns out to be another app or version.

---

## 4. Inline Patch Options (`[AppName.options."Patch Name"]`)

Instead of managing separate JSON files, patch options can be defined directly in `config.toml`. The engine dynamically synthesizes them into Morphe's options format during the build step.

```toml
[YouTube]
id = "com.google.android.youtube"
included_patches = [
  "Custom branding name for YouTube",
  "Custom speed"
]

# Configure options for 'Custom branding name for YouTube' patch:
[YouTube.options."Custom branding name for YouTube"]
appName = "Morphe YouTube"

# Configure options for 'Custom speed' patch:
[YouTube.options."Custom speed"]
speedList = "0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0"
```

---

## 5. Full Reference Example

```toml
[general]
keystore = "keystore.keystore"
keystore_alias = "vietanhbui2000"
keystore_password = "1234567890"
default_cli_source = "MorpheApp/morphe-desktop"
default_cli_version = "latest"
default_patches_source = "MorpheApp/morphe-patches"
default_patches_version = "latest"

[YouTube]
enabled = true
id = "com.google.android.youtube"
version = "auto"
arch = "auto"
apkmirror_url = "https://www.apkmirror.com/apk/google-inc/youtube/"
apkpure_url = "https://apkpure.com/youtube-app/com.google.android.youtube"
ia_url = "https://archive.org/download/jhc-apks/apks/com.google.android.youtube"
cli_source = "MorpheApp/morphe-desktop"
cli_version = "latest"
patches_source = "MorpheApp/morphe-patches"
patches_version = "latest"
exclusive_patches = false
included_patches = [
  "Add to queue",
  "MicroG support",
  "Hide ads",
  "Return YouTube Dislike",
  "SponsorBlock"
]
excluded_patches = [
  "Custom branding",
  "Theme"
]
```
