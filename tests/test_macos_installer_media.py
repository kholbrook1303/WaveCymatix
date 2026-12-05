import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).parents[1]
INSTALLER = ROOT / "bin" / "install-macos.sh"
sys.path.insert(0, str(ROOT / "bin"))
import installer_core


def bash_path():
    if sys.platform == "darwin" and Path("/bin/bash").is_file():
        return "/bin/bash"
    if os.name == "nt":
        git = shutil.which("git")
        if git:
            candidate = Path(git).parent.parent / "bin" / "bash.exe"
            if candidate.is_file():
                return str(candidate)
    return shutil.which("bash")


@unittest.skipUnless(bash_path(), "Bash is required")
class MacOSMediaInstallerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="media installer ")
        self.root = Path(self.temporary.name)
        self.script = INSTALLER.read_text(encoding="utf-8")
        self.functions = self.script.split("install_macos_media_plugin() {", 1)[1].split(
            "\nconfigure_wavecymatix() {", 1
        )[0]
        self.functions = "install_macos_media_plugin() {" + self.functions

    def tearDown(self):
        self.temporary.cleanup()

    def run_harness(self, commands):
        harness = r"""
set -euo pipefail
if command -v cygpath >/dev/null 2>&1; then
    INSTALLATION_PATH=$(cygpath -u "$TEST_ROOT")
else
    INSTALLATION_PATH="$TEST_ROOT"
fi
STAGE_DIR="$INSTALLATION_PATH/stage"
MEDIAREMOTE_ADAPTER_REPO="fake-repository"
MEDIAREMOTE_ADAPTER_COMMIT="pinned-commit"
PYTHON_BIN=python_for_test
log() { :; }
python_for_test() {
    case "$2" in
        *os.path.abspath*) printf '%s\n' "$3" ;;
        *'["path"]'*) cat >/dev/null; printf '%s\n' "$INSTALLATION_PATH/runtime/mediaremote-adapter-pinned-commit/source" ;;
        *'["commit"]'*) cat >/dev/null; printf '%s\n' "$MEDIAREMOTE_ADAPTER_COMMIT" ;;
        *) echo "Unexpected Python invocation" >&2; return 1 ;;
    esac
}
run_installer_core() {
    case "$1" in
        checkout)
            mkdir -p "$INSTALLATION_PATH/runtime/mediaremote-adapter-pinned-commit/source/bin"
            printf 'script' > "$INSTALLATION_PATH/runtime/mediaremote-adapter-pinned-commit/source/bin/mediaremote-adapter.pl"
            echo '{}'
            ;;
        configure-settings)
            printf '%s\n' "$@" > "$INSTALLATION_PATH/settings-args"
            ;;
        *) echo "Unexpected installer command: $1" >&2; return 1 ;;
    esac
}
sysctl() { echo 2; }
cmake() {
    if [ "$1" = "--build" ]; then
        echo build >> "$INSTALLATION_PATH/builds"
        mkdir -p "$2/MediaRemoteAdapter.framework"
        printf 'framework' > "$2/MediaRemoteAdapter.framework/MediaRemoteAdapter"
        [ "${FAIL_BUILD:-false}" != "true" ] || return 1
    fi
}
"""
        result = subprocess.run(
            [bash_path(), "--noprofile", "--norc", "-s"],
            input=harness + self.functions + "\n" + commands,
            text=True,
            capture_output=True,
            env={**os.environ, "TEST_ROOT": str(self.root)},
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_build_reuse_and_configuration_of_existing_settings(self):
        self.run_harness(
            "install_macos_media_plugin\nconfigure_macos_media_plugin\n"
            "install_macos_media_plugin\n"
        )
        self.assertEqual((self.root / "builds").read_text().splitlines(), ["build"])
        args = (self.root / "settings-args").read_text().splitlines()
        self.assertEqual(args[0], "configure-settings")
        assignments = [args[i + 1] for i, arg in enumerate(args) if arg == "--set"]
        config = self.root / "settings.toml"
        config.write_text(
            '[plugins]\nmacos_media = false\nvlc = true\n'
            '[macos_media]\nadapter_script = ""\nadapter_framework = ""\n'
            '[other]\nvalue = "preserved"\n', encoding="utf-8"
        )
        settings = {}
        for assignment in assignments:
            name, value = assignment.split("=", 1)
            section, key = name.split(".", 1)
            settings.setdefault(section, {})[key] = value
        installer_core.set_toml_values(config, settings)
        result = tomllib.loads(config.read_text(encoding="utf-8"))
        self.assertTrue(result["plugins"]["macos_media"])
        self.assertTrue(result["plugins"]["vlc"])
        self.assertEqual(result["other"]["value"], "preserved")
        self.assertTrue(result["macos_media"]["adapter_script"].endswith("/source/bin/mediaremote-adapter.pl"))
        self.assertTrue(result["macos_media"]["adapter_framework"].endswith("/build/MediaRemoteAdapter.framework"))
        self.assertIn("media installer ", result["macos_media"]["adapter_script"])

    def test_failed_build_with_partial_artifact_is_not_reused(self):
        self.run_harness(
            "FAIL_BUILD=true\n"
            "if install_macos_media_plugin; then exit 1; fi\n"
            "FAIL_BUILD=false\ninstall_macos_media_plugin\n"
        )
        self.assertEqual((self.root / "builds").read_text().splitlines(), ["build", "build"])

    def test_explicit_option_enables_plugin_on_an_existing_install(self):
        plugin_selection = self.script.split('INSTALL_VLC_PLUGIN="false"\n', 1)[1].split(
            '\nprogress "Checking macOS prerequisites"', 1
        )[0]
        media_phase = self.script.split(
            'if [ "$INSTALL_MACOS_MEDIA_PLUGIN" = "true" ]; then\n', 1
        )[1].split('\nprogress "Validating and applying staged application files"', 1)[0]
        self.run_harness(
            'INSTALLATION_PLUGINS="vlc,macos_media"\n' + plugin_selection +
            '\nmkdir -p "$STAGE_DIR/src/wavecymatix/core/plugins"\n'
            'touch "$STAGE_DIR/src/wavecymatix/core/plugins/MacOSMedia.py"\n'
            'progress() { :; }\nrecord_manifest_component() { :; }\n'
            'if [ "$INSTALL_MACOS_MEDIA_PLUGIN" = "true" ]; then\n' + media_phase + "\n"
        )
        self.assertIn("plugins.macos_media=true", (self.root / "settings-args").read_text())


@unittest.skipUnless(bash_path(), "Bash is required")
class MacOSInstallerShellTests(unittest.TestCase):
    def setUp(self):
        self.script = INSTALLER.read_text(encoding="utf-8")

    def run_bash(self, script):
        return subprocess.run(
            [bash_path(), "--noprofile", "--norc", "-s"],
            input="set -euo pipefail\n" + script,
            text=True,
            capture_output=True,
            timeout=30,
        )

    def test_macports_preserves_arguments_with_and_without_yes_and_sudo(self):
        function = "macports_run() {" + self.script.split("macports_run() {", 1)[1].split(
            "\nrequire_xcode_clt() {", 1
        )[0]
        for uid in ("0", "501"):
            for yes in ("true", "false"):
                with self.subTest(uid=uid, yes=yes):
                    result = self.run_bash(
                        function
                        + f'\nid() {{ echo {uid}; }}\n'
                        'sudo() { echo sudo; "$@"; }\n'
                        'port_fake() { printf "arg=<%s>\\n" "$@"; }\n'
                        f'PORT_BIN=port_fake\nYES={yes}\n'
                        'macports_run install "package with spaces"\n'
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    expected = (["sudo"] if uid != "0" else [])
                    if yes == "true":
                        expected.append("arg=<-y>")
                    expected.extend(["arg=<install>", "arg=<package with spaces>"])
                    self.assertEqual(result.stdout.splitlines(), expected)

    def test_projectm_cmake_arguments_with_and_without_macports_prefix(self):
        build = self.script.split('    read -r -a projectm_flags <<<', 1)[1].split(
            "\n    record_manifest_component projectm in_progress", 1
        )[0]
        for prefix in ("", "/opt/local"):
            with self.subTest(prefix=prefix):
                result = self.run_bash(
                    'PROJECTM_CMAKE_FLAGS_MACOS="-DENABLE_GLES=OFF"\n'
                    f'cmake_prefix="{prefix}"\n'
                    'source_dir="/source path"\nbuild_dir="/build path"\n'
                    'sysctl() { echo 4; }\n'
                    'cmake() { printf "arg=<%s>\\n" "$@"; }\n'
                    'read -r -a projectm_flags <<<' + build + "\n"
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                lines = result.stdout.splitlines()
                self.assertIn("arg=<-DENABLE_GLES=OFF>", lines)
                self.assertIn("arg=</source path>", lines)
                self.assertIn("arg=</build path>", lines)
                self.assertEqual(
                    "arg=<-DCMAKE_PREFIX_PATH=/opt/local>" in lines,
                    bool(prefix),
                )

    def test_whitespace_only_plugin_list(self):
        selection = self.script.split('INSTALL_VLC_PLUGIN="false"\n', 1)[1].split(
            '\nprogress "Checking macOS prerequisites"', 1
        )[0]
        result = self.run_bash(
            'INSTALLATION_PLUGINS="   "\nlog() { :; }\n' + selection
            + '\nprintf "%s\\n" "$INSTALL_MACOS_MEDIA_PLUGIN"\n'
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "false")
