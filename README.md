# Morphe App Builder

A modern, modular, and automated APK builder for [Morphe](https://github.com/MorpheApp) patch bundles.

Built with a modular Python 3 engine, resilient multi-source downloaders (with transparent Cloudflare bypass), and clean inline configuration.

---

## Features

- Supports all official and community Morphe `.mpp` patch bundles.
- Builds standalone, signed non-root APKs, one per architecture or universal.
- Checks every stock APK (package, version and architecture) and never releases an APK without applied patches.
- Resolves compatible stock APK versions automatically from patch bundles.
- Fallback downloader chain: APKMirror (with invisible-playwright fallback), APKPure, Internet Archive, and Direct URLs.
- Automated weekly CI/CD builds with GitHub Releases publishing and changelog tracking.
- Fully declarative configuration in `config.toml` with inline patch options.

---

## Usage

### 1. GitHub Actions (Recommended)

The builder is designed for zero-maintenance CI/CD automation:

1. **Fork or clone** this repository.
2. Customize [`config.toml`](config.toml) with your preferred apps, patches, and architectures.
3. Push changes to `main`:
   - **Automatic Trigger on Config Update**: Pushing edits to `config.toml` builds the apps whose own settings changed, and new apps. Changes under `[general]` count for every app that uses them, except the keystore settings: start a manual build after changing those.
   - **Weekly Scheduled Check (`ci.yml`)**: Runs every Thursday at 05:00 UTC+7. It compares each app against its recipe from the last successful build (`BUILD.json` on the `releaselog` branch) and rebuilds only the apps with a new CLI or patches release or changed settings. Apps that failed last time are retried.
   - **Manual Build (`build.yml`)**: Go to **Actions** $\rightarrow$ **Build APKs** $\rightarrow$ **Run workflow**. It builds every enabled app, or only the ones you name.
4. Download your patched and signed APKs directly from GitHub **Releases**. The **Latest** release always links to the most recent successful build of each app. An app you turn off stays there until its release is cleaned up (the 10 most recent are kept).

### 2. Local CLI Usage

If you want to build APKs locally:

#### Requirements & Setup
You need Python 3.11+ and Java 21+. Java is found through `JAVA_HOME`, `PATH`, or on macOS a Homebrew `openjdk@21`, even if it is not linked.

```bash
pip install -r requirements.txt
```

With [uv](https://docs.astral.sh/uv/) there is nothing to install first. Use this in place of `python build.py` below:
```bash
uv run --with-requirements requirements.txt build.py
```

APKMirror and APKPure sit behind Cloudflare. When a page is challenged, the builder renders it through [invisible-playwright](https://github.com/oss-invisible/playwright), a patched Firefox that clicks through the "Verify you are human" check. It supports Linux x86_64 and Windows x86_64, not macOS; CI starts it automatically. On Linux x86_64, set it up once and keep the server running while you build:
```bash
sudo apt-get install -y xvfb libgtk-3-0t64 libasound2t64 || sudo apt-get install -y xvfb libgtk-3-0 libasound2
uv venv /tmp/invpw-venv
PY=/tmp/invpw-venv/bin/python
uv pip install --python "$PY" "invisible-playwright[remote]"
PW_PIN="$("$PY" -c "from invisible_core.seal import active_seal; s=active_seal(); print(s.playwright_max or s.playwright_min or '')" 2>/dev/null)"
[ -n "$PW_PIN" ] && uv pip install --python "$PY" "playwright==$PW_PIN" || uv pip install --python "$PY" playwright
"$PY" -m invisible_playwright fetch
"$PY" core/invpw_server.py
```
Open a second terminal for the build. `ia_url` and `direct_url` sources work without the invisible-playwright server.

Optional environment variables:

| Variable | Use |
| :--- | :--- |
| `GITHUB_TOKEN` or `GH_TOKEN` | Raises the GitHub API limit from 60 to 5000 requests per hour, e.g. `GH_TOKEN=$(gh auth token) python build.py`. |
| `INVPW_WS` | invisible-playwright WebSocket endpoint. Default: `ws://127.0.0.1:9229/invisible`. |
| `INVPW_PYTHON` | Python with Playwright installed for the render helper. Default: `/tmp/invpw-venv/bin/python` when it exists, else the build Python. |
| `INVPW_PROXY` | Optional proxy for `core/invpw_server.py`, such as `socks5://127.0.0.1:9099` for Cloudflare WARP. |
| `NO_COLOR` | Turns colors off. They are already off when the output goes to a file. |

Everything goes into `build/`, which is safe to delete:

```text
build/
├── download_targets.json      # What to download, and the result of each download
├── downloads/
│   ├── apks/                  # Stock APKs, reused by the next run
│   ├── cli/                   # Morphe CLI
│   └── patches/               # Patch bundles
├── build_targets.json         # What to build and with what, and the result of each app
└── output/                    # Finished APKs
```

#### Commands
- **Build all enabled apps**:
  ```bash
  python build.py
  ```

- **Build specific app(s)**:
  ```bash
  python build.py --app YouTube
  python build.py --app "YouTube,1.1.1.1"
  ```

- **Download stock APKs & prebuilts only**:
  ```bash
  python build.py --download-only
  ```

- **Patch & sign pre-downloaded APKs offline**:
  ```bash
  python build.py --patch-only
  ```

- **Inspect build plan without downloading or patching (Dry Run)**:
  ```bash
  python build.py --dry-run
  ```

- **Check which apps need a rebuild**. This compares against `BUILD.json`, which only GitHub writes, so get it first:
  ```bash
  git fetch origin releaselog && git show origin/releaselog:BUILD.json > BUILD.json
  python build.py --check-updates   # new releases, changed settings and failed apps
  python build.py --check-config    # changed settings and new apps only
  ```

- **Custom config path**:
  ```bash
  python build.py -c custom_config.toml
  ```

- **Remove `build/` and release files**:
  ```bash
  python build.py --clean
  ```

---

## Configuration Guide (`config.toml`)

See [CONFIG.md](CONFIG.md) for configuration schema and [KEYSTORE.md](KEYSTORE.md) for signing details.

### General Settings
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

### Defining an App
```toml
[YouTube]
enabled = true
id = "com.google.android.youtube"
version = "auto"                         # "auto" (most patches), "latest", "beta", or pinned (e.g. "21.34.243")
arch = "auto"                            # "auto" (universal, else the widest package published), "all", or e.g. ["arm64-v8a", "armeabi-v7a"]
apkmirror_url = "https://www.apkmirror.com/apk/google-inc/youtube/"
apkpure_url = "https://apkpure.com/youtube-app/com.google.android.youtube"
ia_url = "https://archive.org/download/jhc-apks/apks/com.google.android.youtube"
included_patches = [
  "Hide ads",
  "SponsorBlock",
  "Return YouTube Dislike",
  "GmsCore support"
]
excluded_patches = [
  "Custom branding"
]
```

---

## Project Structure

```text
morphe-app-builder/
├── config.toml                 # Declarative app and patch definitions
├── CONFIG.md                   # Detailed configuration reference and schema
├── keystore.keystore           # Release signing keystore (alias: vietanhbui2000)
├── KEYSTORE.md                 # Keystore management, PKCS12 format & signing guide
├── requirements.txt            # Python dependencies (requests, beautifulsoup4)
├── build.py                    # Main CLI orchestrator (check, download, patch and summaries)
│
├── .github/                    # CI/CD automation
│   └── workflows/
│       ├── build.yml           # Automated build and GitHub Release workflow
│       └── ci.yml              # Weekly update check workflow
│
├── bin/                        # Binary tools
│   ├── apksigner.jar           # APK signing tool
│   └── APKEditor.jar           # Split APK merger (auto-downloaded)
│
├── core/                       # Core engine utilities
│   ├── config.py               # TOML parser with dotted table flattening
│   ├── apk.py                  # Split APK merging, stock APK checks & apksigner
│   ├── github.py               # GitHub API client (releases, .mpp/jar downloads)
│   ├── http.py                 # HTTP client with invisible-playwright fallback
│   ├── invpw_render.py         # Renders a challenged page through invisible-playwright
│   ├── invpw_server.py         # Runs the invisible-playwright browser server
│   ├── java.py                 # Java lookup and clean environment for Java subprocesses
│   ├── logger.py               # Structured console & GitHub Actions group logger
│   ├── models.py               # Data structures (GeneralConfig, AppConfig, PatchOutcome)
│   ├── release.py              # GitHub only: BUILD.json, RELEASE.md and LATEST.md
│   └── targets.py              # download_targets.json and build_targets.json: recipes and status
│
├── downloaders/                # Downloader provider implementations (by fallback priority)
│   ├── __init__.py             # Downloader registry & fallback dispatcher
│   ├── base.py                 # Abstract BaseDownloader interface
│   ├── apkmirror.py            # APKMirror scraper (bundles & APKs, DPI/arch matching)
│   ├── apkpure.py              # APKPure downloader
│   ├── ia.py                   # Internet Archive downloader (ia_url)
│   └── direct.py               # Direct URL template downloader
│
├── patchers/                   # Patcher provider implementations
│   ├── base.py                 # Abstract BasePatcher interface
│   └── morphe.py               # Morphe engine (version query, options synthesis, patching)
│
├── tests/                      # Unit tests (python -m unittest discover tests)
│
└── LICENSE                     # GNU General Public License v3.0
```

---

## Credits

- **[Morphe](https://github.com/MorpheApp)**: For the Morphe CLI, patch framework, and ecosystem.
- **[j-hc/revanced-magisk-module](https://github.com/j-hc/revanced-magisk-module)** by [j-hc](https://github.com/j-hc): Original concepts for automated APK downloading and CI automation.
- **[Revanced-And-Revanced-Extended-Non-Root](https://github.com/FiorenMas/Revanced-And-Revanced-Extended-Non-Root)** by [FiorenMas](https://github.com/FiorenMas): For the invisible-playwright Cloudflare bypass approach.
- **[invisible-playwright](https://github.com/oss-invisible/playwright)**: Patched Firefox used to solve Cloudflare challenges.
- **[usque](https://github.com/Diniboy1123/usque)** by [Diniboy1123](https://github.com/Diniboy1123): Cloudflare WARP SOCKS5 proxy used in CI.
- **[REAndroid/APKEditor](https://github.com/REAndroid/APKEditor)**: For the split APK merging utility.
- **Patch Developers**: For maintaining the patches across various applications.

---

## License

GPL-3.0 License.
