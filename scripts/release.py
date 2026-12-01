# /// script
# requires-python = ">=3.11"
# dependencies = ["filelock>=3.13,<4", "keyring>=25,<26", "twine>=6,<8"]
# ///

"""Build and publish the Runner before deploying its website guide."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from getpass import getpass
from hashlib import file_digest
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

import tomllib
from keyring.backends.macOS import Keyring
from keyring.errors import KeyringError

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "SKILL.md"
WEB_GUIDE = ROOT.parent / "frevana-web/public/SKILL.md"
PROJECT = "frevana-agent-app-runner"
KEYCHAIN_SERVICE = f"{PROJECT}:pypi.org"
PYPI_INDEX = "https://pypi.org/simple/"
PYPI_UPLOAD = "https://upload.pypi.org/legacy/"
LIVE_GUIDE = "https://frevana.com/SKILL.md"


def configure_keychain():
    if sys.platform != "darwin":
        raise SystemExit("The publishing token is stored in macOS Keychain.")
    if not sys.stdin.isatty():
        raise SystemExit("Open this command in an interactive terminal.")
    token = getpass(f"New project-scoped PyPI token for {PROJECT}: ").strip()
    if not token.startswith("pypi-") or len(token) <= len("pypi-"):
        raise SystemExit("Expected a PyPI token beginning with pypi-.")
    keychain = Keyring()
    keychain.set_password(KEYCHAIN_SERVICE, "__token__", token)
    if keychain.get_password(KEYCHAIN_SERVICE, "__token__") != token:
        raise SystemExit("Could not verify the token in macOS Keychain.")
    print("PyPI token saved and verified in macOS Keychain.")


def version_and_filenames():
    with (ROOT / "pyproject.toml").open("rb") as file:
        version = tomllib.load(file)["project"]["version"]
    guide = GUIDE.read_text()
    pins = set(re.findall(rf"{PROJECT}==([^\s\"']+)", guide))
    env_versions = set(re.findall(r"""agent-app-runner/venvs/([^\s"'`]+)""", guide))
    if pins != {version} or env_versions != {version}:
        raise SystemExit(
            f"Update the package pins and environment paths in SKILL.md to {version}."
        )
    stem = f"{PROJECT.replace('-', '_')}-{version}"
    return version, (f"{stem}-py3-none-any.whl", f"{stem}.tar.gz")


def run(*args, **kwargs):
    subprocess.run(args, cwd=ROOT, check=True, **kwargs)


def smoke_install(requirement):
    with TemporaryDirectory(prefix="frevana-release-install-") as directory:
        env = Path(directory) / "venv"
        run("uv", "--no-config", "venv", "--python", sys.executable, str(env))
        run(
            "uv",
            "--no-config",
            "pip",
            "install",
            "--python",
            str(env / "bin/python"),
            "--default-index",
            PYPI_INDEX,
            "--refresh-package",
            PROJECT,
            str(requirement),
        )
        run("uv", "--no-config", "pip", "check", "--python", str(env / "bin/python"))
        subprocess.run(
            [env / "bin/frevana-runner", "--help"], cwd=directory, check=True
        )


def artifact_check(output, filenames):
    artifacts = [output / name for name in filenames]
    if not all(path.is_file() for path in artifacts):
        raise SystemExit(f"Expected the wheel and source distribution in {output}.")
    run(sys.executable, "-m", "twine", "check", "--strict", *artifacts)
    return artifacts


def pypi_files(version):
    url = f"https://pypi.org/pypi/{PROJECT}/{version}/json"
    for attempt in range(3):
        try:
            with urlopen(url, timeout=10) as response:
                return {
                    item["filename"]: item["digests"]["sha256"]
                    for item in json.load(response)["urls"]
                    if not item["yanked"]
                }
        except HTTPError as exc:
            if exc.code == 404:
                return {}
            if exc.code < 500 or attempt == 2:
                raise
        except (URLError, TimeoutError):
            if attempt == 2:
                raise
        sleep(attempt + 1)


def publish(artifacts, version):
    if sys.platform != "darwin":
        raise SystemExit("Publish from a Mac with the project token in macOS Keychain.")
    token = Keyring().get_password(KEYCHAIN_SERVICE, "__token__")
    if not token:
        raise SystemExit("Run the configure-keychain command first.")
    run(
        "uv",
        "--no-config",
        "publish",
        "--publish-url",
        PYPI_UPLOAD,
        "--check-url",
        PYPI_INDEX,
        "--trusted-publishing",
        "never",
        *artifacts,
        env={**os.environ, "UV_PUBLISH_TOKEN": token},
    )
    expected = {}
    for path in artifacts:
        with path.open("rb") as file:
            expected[path.name] = file_digest(file, "sha256").hexdigest()
    for delay in (0, 2, 4, 8, 16):
        sleep(delay)
        if pypi_files(version) == expected:
            break
    else:
        raise SystemExit("The two expected file hashes could not be confirmed on PyPI.")
    smoke_install(f"{PROJECT}=={version}")
    print(f"Verified https://pypi.org/project/{PROJECT}/{version}/")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("configure-keychain", help="store a project-scoped PyPI token")
    commands.add_parser("build", help="test, build and smoke-install a release locally")
    upload = commands.add_parser("publish", help="upload and verify a built release")
    upload.add_argument("artifact_directory", type=Path)
    commands.add_parser(
        "sync-guide", help="copy the guide after its pin is live on PyPI"
    )
    commands.add_parser(
        "verify-guide", help="compare the production guide with the local guide"
    )
    args = parser.parse_args()
    if args.command == "configure-keychain":
        configure_keychain()
        return

    version, filenames = version_and_filenames()
    if args.command == "build":
        run(sys.executable, "-m", "unittest", "discover", "-s", "tests")
        dist = ROOT / "dist"
        dist.mkdir(exist_ok=True)
        output = Path(mkdtemp(prefix=f"release-{version}-", dir=dist))
        run("uv", "--no-config", "build", "--out-dir", str(output))
        wheel, _ = artifact_check(output, filenames)
        smoke_install(wheel)
        print(f"Release files ready in {output.relative_to(ROOT)}")
    elif args.command == "publish":
        artifacts = artifact_check(args.artifact_directory.resolve(), filenames)
        publish(artifacts, version)
    elif args.command == "sync-guide":
        if not set(filenames) <= pypi_files(version).keys():
            raise SystemExit(
                f"Publish both files for {PROJECT}=={version} before syncing the guide."
            )
        if not WEB_GUIDE.parent.is_dir():
            raise SystemExit(
                "Expected the frevana-web checkout next to the Runner checkout."
            )
        shutil.copyfile(GUIDE, WEB_GUIDE)
        print(f"Updated {WEB_GUIDE}")
    elif args.command == "verify-guide":
        live = subprocess.check_output(
            [
                "curl",
                "--fail",
                "--silent",
                "--show-error",
                "--location",
                "--retry",
                "2",
                "--max-time",
                "15",
                LIVE_GUIDE,
            ]
        )
        if live != GUIDE.read_bytes():
            raise SystemExit("The production guide differs from the local SKILL.md.")
        print(f"Verified {LIVE_GUIDE}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, KeyringError, subprocess.CalledProcessError) as exc:
        raise SystemExit(str(exc)) from None
