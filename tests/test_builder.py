"""Tests for the parts that read other people's output: Morphe CLI, its report, APKMirror pages and config.toml."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from dataclasses import replace
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import build
from core import http, release
from core.apk import check_stock_architecture
from core.config import ConfigError, load_config
from core.java import java_env
from core.models import AppConfig, GeneralConfig, PatchOutcome
from core.targets import get_recipe, load_app
from downloaders.apkmirror import APKMirrorDownloader
from downloaders.base import SourceError, mentions_version
from patchers.base import VersionResolutionError
from patchers.morphe import morphe_patcher

NO_VERSIONS = "INFO: Morphe data root: /tmp/cli/morphe-data (JAR-adjacent)\nWARN: No compatible versions found in: /tmp/patches_v0.34.0.mpp\n"
VERSIONS = """INFO: Morphe data root: /tmp/cli-2.7.0/morphe-data (JAR-adjacent)
INFO: Package name: com.example.app
Most common compatible versions:
\t5.2 build 7 [versionCodes: ARM64_V8A=70, X86=71] (3 patches)
\t5.1 [versionCodes: ARM64_V8A=60] (3 patches)
\t6.0.1 (1 patch)

Package name: com.example.other
Most common compatible versions:
\t99.0 (9 patches)
"""


def resolve(*outputs: str, mode: str = "auto") -> str:
    runs = [subprocess.CompletedProcess([], 0, stdout=output, stderr="") for output in outputs]
    with mock.patch("patchers.morphe.run_jar", side_effect=runs):
        return morphe_patcher.get_compatible_version(Path("cli.jar"), Path("patches_v0.34.0.mpp"), "com.example.app", mode)


class VersionResolution(unittest.TestCase):
    def test_auto_takes_newest_version_with_most_patches(self):
        self.assertEqual(resolve(VERSIONS), "5.2 build 7")

    def test_latest_ignores_patch_counts_and_other_apps(self):
        self.assertEqual(resolve(VERSIONS, mode="latest"), "6.0.1")

    def test_version_in_bundle_file_name_is_not_an_app_version(self):
        with self.assertRaisesRegex(VersionResolutionError, "has no patches for com.example.app"):
            resolve(NO_VERSIONS, NO_VERSIONS)

    def test_any_version_needs_a_pinned_one(self):
        with self.assertRaisesRegex(VersionResolutionError, "supports any version"):
            resolve("INFO: Package name: com.example.app\nMost common compatible versions:\n\tAny\n")

    def test_patches_that_are_all_off_by_default_still_resolve(self):
        self.assertEqual(resolve(NO_VERSIONS, VERSIONS), "5.2 build 7")


class PatchReport(unittest.TestCase):
    def read(self, **changes):
        report = {"packageName": "com.example.app", "packageVersion": "1.2", "appliedPatches": ["A"], "failedPatches": [], **changes}
        return morphe_patcher._read_report(report, "com.example.app", "1.2")

    def test_failed_patches_are_reported_but_do_not_fail_the_app(self):
        outcome = self.read(failedPatches=[{"name": "B", "error": "boom"}])
        self.assertIsNone(outcome.error_message)
        self.assertEqual(outcome.failed_patches, ["B"])

    def test_failed_microg_patch_fails_the_app(self):
        for name in ("MicroG support", "GmsCore support"):
            with self.subTest(name):
                outcome = self.read(failedPatches=[{"name": "B", "error": "boom"}, {"name": name, "error": "boom"}])
                self.assertEqual(outcome.error_message, f"required patch '{name}' failed")

    def test_unpatched_or_wrong_apk_is_an_error(self):
        self.assertIn("no patch was applied", self.read(appliedPatches=[]).error_message)
        self.assertIn("com.example.app 1.3", self.read(packageVersion="1.3").error_message)
        self.assertIn("com.evil", self.read(packageName="com.evil").error_message)


class StockApk(unittest.TestCase):
    def test_architecture_must_cover_the_requested_one(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            apk_path = Path(temp_dir) / "app.apk"
            with zipfile.ZipFile(apk_path, "w") as z:
                z.writestr("lib/armeabi-v7a/libx.so", "")
            self.assertIsNone(check_stock_architecture(apk_path, "armeabi-v7a"))
            self.assertIsNone(check_stock_architecture(apk_path, "universal"))
            self.assertIn("not arm64-v8a", check_stock_architecture(apk_path, "arm64-v8a"))


class APKMirror(unittest.TestCase):
    def test_version_match_is_exact(self):
        self.assertTrue(mentions_version("App 1.2.3 (Android 9+)", "1.2.3"))
        for text in ("App 11.2.3", "App 1.2.34", "App 1.2.3.4", "App 0.1.2.3"):
            self.assertFalse(mentions_version(text, "1.2.3"), text)

    def pick(self, arch: str, rows: list[tuple[str, str]]) -> str:
        """Return the link of the variant that is chosen from (type, architecture) rows."""
        page = "downloadButton" + "".join(
            f'<div class="table-row"><div class="table-cell"><a class="accent_color" href="/v{i}">1.0</a><span class="apkm-badge">{kind}</span></div>'
            f'<div class="table-cell">{row_arch}</div><div class="table-cell">nodpi</div></div>' for i, (kind, row_arch) in enumerate(rows)
        )
        opened: list[str] = []
        def get_html(url):
            opened.append(url)
            return page if url.endswith("-release/") else None
        with mock.patch.object(http.http_client, "get_html", side_effect=get_html):
            APKMirrorDownloader().download("https://www.apkmirror.com/apk/dev/app/", "1.0", arch, "", Path("out"))
        return opened[-1].rsplit("/", 1)[-1]

    def test_never_picks_a_bundle_for_another_architecture(self):
        self.assertEqual(self.pick("arm64-v8a", [("BUNDLE", "armeabi-v7a")]), "")

    def test_prefers_exact_then_wider_then_universal(self):
        rows = [("APK", "universal"), ("BUNDLE", "arm64-v8a + armeabi-v7a"), ("APK", "arm64-v8a")]
        self.assertEqual(self.pick("arm64-v8a", rows), "v2")
        self.assertEqual(self.pick("arm64-v8a", rows[:2]), "v1")
        self.assertEqual(self.pick("arm64-v8a", rows[:1]), "v0")


class FindingVersionPages(unittest.TestCase):
    def count_requests(self, page_exists: bool) -> int:
        page = '<a class="downloadButton" href="/get">APK</a>' if page_exists else ""
        get_html = mock.Mock(side_effect=lambda url: page if url.endswith("-release/") else "")
        downloader, url = APKMirrorDownloader(), "https://www.apkmirror.com/apk/dev/app/"
        with mock.patch.object(http.http_client, "get_html", get_html):
            archs = downloader.get_available_architectures(url, "1.0")
            first = get_html.call_count
            self.assertEqual(archs, ["universal"] if page_exists else [])
            self.assertEqual(downloader.get_available_architectures(url, "1.0"), archs)
        self.assertEqual(get_html.call_count, first, "the second lookup must not load anything")
        return first

    def test_found_page_is_loaded_once(self):
        self.assertEqual(self.count_requests(page_exists=True), 1)

    def test_missing_version_is_remembered(self):
        self.count_requests(page_exists=False)

    def test_blocked_site_is_not_reported_as_a_missing_version(self):
        with mock.patch.object(http.http_client, "get_html", return_value=None) as get_html:
            downloader = APKMirrorDownloader()
            counts = []
            for _ in range(2):
                with self.assertRaisesRegex(SourceError, "could not be loaded"):
                    downloader.get_available_architectures("https://www.apkmirror.com/apk/dev/app/", "1.0")
                counts.append(get_html.call_count)
            self.assertEqual(counts[0], counts[1], "the second lookup must not load anything")


def make_output(version: str, tag: str, **result: str) -> dict:
    return {"version": version, "arch": "universal", "cli_tag": tag, "patches_tag": tag, **result}


class Targets(unittest.TestCase):
    app = AppConfig(name="A", id="a", arch=["arm64-v8a", "x86"], cli_source="c/c", patches_source="p/p", excluded_patches=["X"])
    downloads = {
        "cli": [{"source": "c/c", "version": "latest", "apps": ["A"], "output": {"tag": "v1", "status": "success - ok", "file": "c.jar"}}],
        "patches": [{"source": "p/p", "version": "latest", "apps": ["A"], "output": {"tag": "v2", "status": "success - ok", "file": "p.mpp"}}],
        "apks": {"A": {"id": "a", "version": "auto", "arch": ["arm64-v8a", "x86"], "output": [
            {"version": "1.0", "arch": "arm64-v8a", "status": "success - ok", "file": "a.apk"},
            {"version": "1.0", "arch": "x86", "status": "failed - not found"},
        ]}},
    }

    def test_targets_are_written_before_the_work_and_updated_after_each_item(self):
        seen: list[dict] = []
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "download_targets.json"
            def fake_prebuilt(*_):
                seen.append(json.loads(path.read_text()))
                return {"tag": "v1", "status": "success - ok", "file": "f"}
            def fake_apks(*_):
                seen.append(json.loads(path.read_text()))
                return self.downloads["apks"]["A"]["output"]
            with mock.patch.object(build, "DOWNLOAD_TARGETS_PATH", path), mock.patch.object(build, "download_apk_editor"), \
                    mock.patch.object(build, "download_prebuilt", fake_prebuilt), mock.patch.object(build, "download_stock_apks", fake_apks), \
                    mock.patch("builtins.print"):
                result = build.download_phase([self.app, AppConfig(name="B", id="b", cli_source="c/c", patches_source="p/p")])
            self.assertEqual(json.loads(path.read_text()), result)
        todo = seen[0]
        self.assertEqual([(t["source"], t["apps"], t["output"]) for t in todo["cli"] + todo["patches"]], [("c/c", ["A", "B"], {}), ("p/p", ["A", "B"], {})])
        self.assertEqual({name: t["output"] for name, t in todo["apks"].items()}, {"A": [], "B": []})
        self.assertEqual([bool(t["output"]) for t in seen[-1]["apks"].values()], [True, False])

    def test_download_step_gets_everything_it_needs_from_its_list(self):
        app = AppConfig(name="A", id="a", version="1.0", dpi="nodpi", apkmirror_url="m", ia_url="i", patches_source="p/p", excluded_patches=["X"])
        target = build.plan_downloads([app])["apks"]["A"]
        self.assertEqual(target, {"id": "a", "version": "1.0", "arch": ["auto"], "dpi": "nodpi", "apkmirror_url": "m", "ia_url": "i", "output": []})
        loaded = load_app("A", target)
        self.assertEqual((loaded.id, loaded.version, loaded.dpi, loaded.apkmirror_url, loaded.apkpure_url), ("a", "1.0", "nodpi", "m", None))

    def test_build_step_gets_everything_it_needs_from_its_list(self):
        target = build.plan_build([self.app], self.downloads)["A"]
        with mock.patch.object(build, "plan_build", return_value={"A": target}), mock.patch.object(build, "_prepare_keystore"), \
                mock.patch.object(build, "save_json"), mock.patch("builtins.print"), \
                mock.patch.object(build, "patch_stock_apk", return_value=PatchOutcome(applied_patches=["Y"])) as patch:
            build.patch_phase([], GeneralConfig(), {})
        app, _, stock_apk, cli, patches, version, _ = patch.call_args.args
        self.assertEqual((app, version), (self.app, "1.0"))
        self.assertEqual([path.name for path in (stock_apk, cli, patches)], ["a.apk", "c.jar", "p.mpp"])

    def test_failed_downloads_stay_in_the_plan(self):
        target = build.plan_build([self.app], self.downloads)["A"]
        self.assertEqual(target["excluded_patches"], ["X"])
        self.assertNotIn("dpi", target)
        materials = {"cli_tag": "v1", "cli_file": "c.jar", "patches_tag": "v2", "patches_file": "p.mpp"}
        self.assertEqual(target["output"], [
            {"version": "1.0", "arch": "arm64-v8a", **materials, "stock_apk": "a.apk"},
            {"version": "1.0", "arch": "x86", **materials, "status": "failed - not found"},
        ])
        self.assertEqual({key for key in target if key.endswith(("_tag", "_file"))}, set(), "what was used belongs in output")

    def test_unfinished_download_is_a_failed_output(self):
        apks = {"A": {**self.downloads["apks"]["A"], "output": []}}
        for prebuilt_output in ({}, self.downloads["patches"][0]["output"]):
            downloads = {**self.downloads, "patches": [{**self.downloads["patches"][0], "output": prebuilt_output}], "apks": apks}
            outputs = build.plan_build([self.app], downloads)["A"]["output"]
            self.assertEqual([o["arch"] for o in outputs], ["arm64-v8a", "x86"])
            self.assertTrue(all("did not finish" in o["status"] for o in outputs))

    def test_download_settings_changed_after_the_download_are_not_patched(self):
        for change in ({"patches_source": "other/p"}, {"cli_version": "v0"}, {"version": "2.0"}, {"arch": ["universal"]}, {"dpi": "nodpi"}):
            output = build.plan_build([replace(self.app, **change)], self.downloads)["A"]["output"][0]
            self.assertIn("download settings changed", output.get("status", ""), change)
        output = build.plan_build([replace(self.app, included_patches=["Y"])], self.downloads)["A"]["output"][0]
        self.assertEqual(output["stock_apk"], "a.apk", "patch settings do not need a new download")

    def test_recipe_follows_the_config_order(self):
        app = replace(self.app, dpi="nodpi", cli_version="v1", patches_version="v2")
        self.assertEqual(list(get_recipe(app)), ["id", "version", "arch", "dpi", "cli_source", "cli_version", "patches_source", "patches_version", "excluded_patches"])

    def test_prebuilt_that_failed_to_download_has_no_file(self):
        failed = {"tag": "v3", "status": "failed - gone"}
        apks = {"A": {**self.downloads["apks"]["A"], "output": [{"version": "unknown", "arch": "x86", "status": "failed - gone"}]}}
        target = build.plan_build([self.app], {**self.downloads, "patches": [{**self.downloads["patches"][0], "output": failed}], "apks": apks})["A"]
        output = target["output"][0]
        self.assertEqual((output["patches_tag"], output.get("patches_file"), output["status"]), ("v3", None, "failed - gone"))

    def test_only_apps_with_changed_settings_are_rebuilt_on_a_config_push(self):
        config = '[Same]\nid = "s"\n[Changed]\nid = "c"\nexcluded_patches = ["X"]\n[New]\nid = "n"\n[Failed]\nid = "f"\n[Off]\nid = "o"\nenabled = false\n'
        recipe = {"version": "auto", "arch": ["auto"], "cli_source": "MorpheApp/morphe-desktop", "patches_source": "MorpheApp/morphe-patches"}
        built = [make_output("1", "v1", release="1", file="a.apk")]
        recipes = {"Same": {"id": "s", **recipe, "output": built}, "Changed": {"id": "c", **recipe, "output": built}, "Failed": {"id": "f", **recipe, "output": []}}
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path, build_json = Path(temp_dir) / "config.toml", Path(temp_dir) / "BUILD.json"
            config_path.write_text(config)
            build_json.write_text(json.dumps(recipes))
            for config_only, expected in ((True, "Changed,New"), (False, "Changed,New,Failed")):
                with mock.patch("build.BUILD_JSON_PATH", build_json), mock.patch("builtins.print") as printed, \
                        mock.patch.object(build.github_client, "get_release", return_value={"tag_name": "v1"}):
                    build.check_updates(config_path, config_only=config_only)
                self.assertEqual(printed.call_args.args[0], f"APPS_TO_BUILD={expected}")


class Release(unittest.TestCase):
    def write(self, recent_releases: str) -> tuple[dict, str, str]:
        """Build app On in release 12, with earlier builds of Failing (01), Off (05) and Removed (05). Returns BUILD.json, RELEASE.md and LATEST.md."""
        def recipe(*outputs: dict) -> dict:
            return {"id": "x", "version": "auto", "arch": ["auto"], "cli_source": "c/c", "patches_source": "p/p", "output": list(outputs)}
        def old(tag: str) -> dict:
            return recipe(make_output("1.0", "v1", release=tag, file="a.apk"))
        apps = [AppConfig(name=name, id="x", enabled=name != "Off") for name in ("On", "Failing", "New", "Off")]
        good = make_output("2.0", "v2", cli_file="c.jar", patches_file="p.mpp", stock_apk="s.apk", status="success - ok", file="b.apk")
        bad = make_output("2.0", "v2", status="failed - no")
        targets = {"On": recipe(good), "Failing": recipe(good, bad), "New": recipe(bad)}
        with tempfile.TemporaryDirectory() as temp_dir:
            paths = [Path(temp_dir) / name for name in ("BUILD.json", "RELEASE.md", "LATEST.md")]
            paths[0].write_text(json.dumps({"Failing": old("01"), "Off": old("05"), "Removed": old("05")}))
            env = {"RECENT_RELEASES": recent_releases, "GITHUB_REPOSITORY": "me/repo"}
            with mock.patch.dict("os.environ", env), mock.patch("builtins.print"), mock.patch.multiple(
                release, BUILD_JSON_PATH=paths[0], RELEASE_MD_PATH=paths[1], LATEST_MD_PATH=paths[2]
            ):
                release.write_release_files(targets, apps, "12")
            return json.loads(paths[0].read_text()), paths[1].read_text(), paths[2].read_text()

    def test_failed_apps_keep_their_last_good_build(self):
        recipes, notes, latest = self.write("")
        self.assertEqual(recipes["On"]["output"], [make_output("2.0", "v2", release="12", file="b.apk")])
        self.assertEqual(recipes["Failing"]["output"][0]["release"], "01")
        self.assertEqual(recipes["New"], {"id": "x", "version": "auto", "arch": ["auto"], "cli_source": "c/c", "patches_source": "p/p", "output": []})
        self.assertIn("Failing: v2.0 [`p`] [↓](https://github.com/me/repo/releases/download/12/b.apk)", notes)
        self.assertIn("Failing: v1.0 [`p`] [↓](https://github.com/me/repo/releases/download/01/a.apk)", latest)
        self.assertIn("p/p: [v2]", latest)

    def test_turned_off_apps_stay_while_their_release_exists(self):
        self.assertEqual(list(self.write("11 10 09 08 07 06 05 04 03")[0]), ["On", "Failing", "New", "Off", "Removed"])

    def test_turned_off_apps_leave_with_their_release_but_enabled_apps_stay(self):
        self.assertEqual(list(self.write("11 10 09 08 07 06 04 03 02")[0]), ["On", "Failing", "New"])


class Config(unittest.TestCase):
    def load(self, text: str):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "config.toml"
            path.write_text(text, encoding="utf-8")
            return load_config(path)

    def test_rejects_values_that_would_be_misread(self):
        for text in ('[A]\nversion = "auto"', '[A]\nid = "a"\nenabled = "false"', '[A]\nid = "a"\narch = 64', '[A]\nid = "a"\npatcher_args = "\\"x"', "[A"):
            with self.assertRaises(ConfigError, msg=text):
                self.load(text)

    def test_warns_about_misspelled_settings(self):
        with mock.patch("core.config.log_warn") as warn:
            self.load('[A]\nid = "a"\nexclude_patches = ["X"]')
        self.assertIn("did you mean 'excluded_patches'", warn.call_args.args[0])


class InvisiblePlaywrightFallback(unittest.TestCase):
    def make_client(self) -> http.HttpClient:
        client = http.HttpClient()
        client.invpw_python = sys.executable
        client._invpw_available = True
        return client

    def test_verify_page_is_solved_by_invisible_playwright(self):
        client = self.make_client()
        client.session.cookies.set("session_id", "abc", domain="example.com", path="/")
        client.session.cookies.set("cf_clearance", "old", domain="example.com", path="/")
        challenge = mock.Mock(status_code=200, text="<title>Verify you are human</title>")
        rendered = {
            "html": "<html>loaded</html>",
            "cookies": [{"name": "cf_clearance", "value": "token", "domain": ".example.com", "path": "/"}],
            "user_agent": "Mozilla/5.0 rendered",
            "status": 200,
            "title": "Example",
        }
        completed = subprocess.CompletedProcess([], 0, stdout=json.dumps(rendered), stderr="")
        with mock.patch.object(client.session, "get", return_value=challenge), \
                mock.patch("core.http.subprocess.run", return_value=completed) as run, \
                mock.patch.dict("os.environ", {"GITHUB_TOKEN": "secret"}):
            html = client.get_html("https://www.example.com/page")
        self.assertEqual(html, "<html>loaded</html>")
        self.assertEqual(client.user_agent, "Mozilla/5.0 rendered")
        cookies = {cookie.name: (cookie.value, cookie.domain) for cookie in client.session.cookies}
        self.assertEqual(cookies["cf_clearance"], ("token", ".example.com"))
        self.assertEqual(run.call_args.args[0], [sys.executable, str(http.INVPW_RENDER), client.invpw_ws, "https://www.example.com/page"])
        self.assertEqual(run.call_args.kwargs["input"], "session_id=abc; cf_clearance=old")
        self.assertNotIn("GITHUB_TOKEN", run.call_args.kwargs["env"])

    def test_duplicate_cookies_serialize_once(self):
        client = http.HttpClient()
        client.session.cookies.set("cf_clearance", "old", domain="example.com", path="/")
        client.session.cookies.set("cf_clearance", "new", domain=".example.com", path="/")
        self.assertEqual(client._cookie_header("https://www.example.com/page"), "cf_clearance=new")

    def test_missing_server_fails_before_spawning_helper(self):
        client = self.make_client()
        client._invpw_available = None
        with mock.patch("core.http.socket.create_connection", side_effect=OSError("refused")), \
                mock.patch("core.http.subprocess.run") as run, \
                mock.patch("core.http.log_warn") as warn:
            self.assertIsNone(client._solve_with_invpw("https://www.example.com/page"))
        run.assert_not_called()
        self.assertIn("not running", warn.call_args.args[0])

    def test_missing_server_skips_solving_log(self):
        client = self.make_client()
        client._invpw_available = None
        challenge = mock.Mock(status_code=403, text="Just a moment...")
        with mock.patch.object(client.session, "get", return_value=challenge), \
                mock.patch("core.http.socket.create_connection", side_effect=OSError("refused")), \
                mock.patch("core.http.log_info") as info, \
                mock.patch("core.http.log_warn"):
            self.assertIsNone(client.get_html("https://www.example.com/page"))
        info.assert_not_called()

    def test_missing_server_skips_renewal_log(self):
        client = self.make_client()
        client._invpw_available = None
        with mock.patch("core.http.socket.create_connection", side_effect=OSError("refused")), \
                mock.patch("core.http.log_info") as info, \
                mock.patch("core.http.log_warn"):
            self.assertFalse(client._refresh_session("https://www.example.com/page"))
        info.assert_not_called()

    def test_failed_render_does_not_return_challenge_html(self):
        client = self.make_client()
        challenge = mock.Mock(status_code=403, text="Just a moment...")
        rendered = {"html": "Just a moment...", "status": 403, "title": "Just a moment...", "cookies": [], "user_agent": ""}
        completed = subprocess.CompletedProcess([], 0, stdout=json.dumps(rendered), stderr="")
        with mock.patch.object(client.session, "get", return_value=challenge), \
                mock.patch("core.http.subprocess.run", return_value=completed), \
                mock.patch("core.http.log_warn"):
            self.assertIsNone(client.get_html("https://www.example.com/page"))

    def test_render_404_is_treated_as_missing(self):
        client = self.make_client()
        challenge = mock.Mock(status_code=403, text="Just a moment...")
        rendered = {"html": "Page Not Found", "status": 404, "title": "Page Not Found - APKMirror", "cookies": [], "user_agent": ""}
        completed = subprocess.CompletedProcess([], 0, stdout=json.dumps(rendered), stderr="")
        with mock.patch.object(client.session, "get", return_value=challenge), \
                mock.patch("core.http.subprocess.run", return_value=completed), \
                mock.patch("core.http.log_warn") as warn:
            self.assertEqual(client.get_html("https://www.example.com/missing"), "")
            self.assertFalse(client._refresh_session("https://www.example.com/missing"))
        warn.assert_not_called()

    def test_helper_scripts_do_not_shadow_stdlib_http(self):
        root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            (tmp_path / "invisible_playwright.py").write_text(
                "import http.client\n"
                "def launch_server(**kwargs):\n"
                "    raise SystemExit(0)\n"
            )
            fake_playwright = tmp_path / "playwright"
            fake_playwright.mkdir()
            (fake_playwright / "__init__.py").write_text("")
            (fake_playwright / "sync_api.py").write_text(
                "import http.client\n"
                "def sync_playwright():\n"
                "    raise SystemExit(0)\n"
            )
            env = {**os.environ, "PYTHONPATH": str(tmp_path)}
            server = subprocess.run(
                [sys.executable, str(root / "core" / "invpw_server.py")],
                env=env, capture_output=True, text=True,
            )
            render = subprocess.run(
                [sys.executable, str(root / "core" / "invpw_render.py")],
                env=env, capture_output=True, text=True,
            )
        self.assertEqual((server.returncode, server.stderr), (0, ""))
        self.assertEqual((render.returncode, render.stderr), (2, ""))


class JavaEnvironment(unittest.TestCase):
    def test_patch_code_does_not_see_the_github_token(self):
        with mock.patch.dict("os.environ", {"GITHUB_TOKEN": "secret", "PATH": "/bin"}):
            self.assertNotIn("GITHUB_TOKEN", java_env())


if __name__ == "__main__":
    unittest.main()
