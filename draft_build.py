"""Run this validation without printing private workflow output or uploading Actions artifacts."""

import argparse
import base64
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from urllib.parse import urlencode

import yaml


PACKAGE_COUNTS = {"windows": 2, "macos": 2, "android": 1, "ios": 1}
REPOSITORY_NAME = r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+"
TEMP = Path(os.environ.get("RUNNER_TEMP", "."))
SOURCE = TEMP / "private-build-source"
MANIFEST = TEMP / "private-package-manifest.json"
EXPRESSION = re.compile(r"\$\{\{\s*(.*?)\s*\}\}", re.DOTALL)


class PilotError(Exception):
    """An error safe to report in a public log."""


def secret(name, pattern=r"[!-~]+"):
    value = os.environ.pop(name, "")
    if not re.fullmatch(pattern, value):
        raise PilotError("A required validation setting is invalid or unavailable.")
    return value


def settings(**patterns):
    values = json.loads(os.environ.pop("VALIDATION_SETTINGS", ""))
    result = [values[key] for key in patterns]
    if any(not re.fullmatch(pattern, value) for pattern, value in zip(patterns.values(), result)):
        raise PilotError("A required validation setting is invalid.")
    return result


def private_command(command, directory, environment, output):
    result = subprocess.run(
        command,
        cwd=directory,
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=output,
        stderr=subprocess.STDOUT,
        check=False,
    )
    if result.returncode:
        raise PilotError(f"A private command exited with code {result.returncode}. Command output was withheld.")


def checkout():
    repository, revision = settings(source=REPOSITORY_NAME, revision=r"[a-f0-9]{40}")
    token = secret("SOURCE_CREDENTIAL")
    auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    git_env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_CONFIG_COUNT="2")
    git_env.update(
        GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
        GIT_CONFIG_VALUE_0=f"Authorization: Basic {auth}",
        GIT_CONFIG_KEY_1="credential.helper",
        GIT_CONFIG_VALUE_1="",
    )
    SOURCE.mkdir()
    with (TEMP / "checkout-output.log").open("wb") as output:
        private_command(["git", "init", "--quiet"], SOURCE, os.environ, output)
        private_command(
            ["git", "fetch", "--no-tags", "--depth=1", f"https://github.com/{repository}.git", revision],
            SOURCE,
            git_env,
            output,
        )
        private_command(["git", "checkout", "--quiet", "--detach", "FETCH_HEAD"], SOURCE, os.environ, output)
    actual = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=SOURCE, stderr=subprocess.DEVNULL)
    if actual.decode().strip() != revision:
        raise PilotError("The private snapshot could not be verified.")
    print("Private snapshot verified.")


def render(value, expressions):
    def replace(match):
        key = match.group(1)
        if key.endswith("&& secrets.RELEASE_READ_TOKEN || ''") or (
            "&& secrets.ANDROID_" in key and key.endswith(" || ''")
        ):
            return ""
        return expressions[key]

    return EXPRESSION.sub(replace, str(value))


def finish_windows_dependency(directory, environment, output):
    # The private workflow has already downloaded the archive. Extract its one
    # executable to the package path without depending on Expand-Archive.
    target = directory / "bin/mihomo/mihomo.exe"
    with zipfile.ZipFile(directory / "m.zip") as archive:
        executables = [entry for entry in archive.infolist() if not entry.is_dir() and entry.filename.endswith(".exe")]
        if len(executables) != 1:
            raise PilotError("The Windows dependency archive did not contain exactly one executable.")
        with archive.open(executables[0]) as source, target.open("wb") as output_file:
            shutil.copyfileobj(source, output_file)
    private_command([str(target), "-v"], directory, environment, output)


def build(platform):
    (version,) = settings(version=r"\d+\.\d+\.\d+")
    document = yaml.safe_load((SOURCE / ".github/workflows/build-release.yml").read_text(encoding="utf-8"))
    steps = document["jobs"][platform]["steps"]
    configuration = document["env"]
    expressions = {
        "needs.meta.outputs.version": version,
        "needs.meta.outputs.build": "1",
        "env.MIHOMO_REPO": str(configuration["MIHOMO_REPO"]),
        "env.MIHOMO_VERSION": str(configuration["MIHOMO_VERSION"]),
    }
    if not re.fullmatch(REPOSITORY_NAME, expressions["env.MIHOMO_REPO"]) or not re.fullmatch(
        r"v\d+\.\d+\.\d+", expressions["env.MIHOMO_VERSION"]
    ):
        raise PilotError("The source build settings are unsupported.")

    bash = "bash"
    if os.name == "nt":
        git_bash = Path(os.environ["ProgramFiles"]) / "Git/bin/bash.exe"
        if not git_bash.is_file():
            raise PilotError("The Windows runner is missing Git for Windows Bash.")
        bash = str(git_bash)

    # The selected private workflow supplies the package list and platform commands.
    # Its Actions, including artifact upload and checkout, are handled here instead.
    path_specs = [step["with"]["path"] for step in steps if step.get("uses", "").startswith("actions/upload-artifact@")]
    assets = render(path_specs[0], expressions).splitlines() if len(path_specs) == 1 else []
    assets = [asset.strip() for asset in assets if asset.strip()]
    if len(assets) != PACKAGE_COUNTS[platform] or any(
        not re.fullmatch(r"dist/[A-Za-z0-9.+_-]+", asset) for asset in assets
    ) or len(set(assets)) != len(assets):
        raise PilotError("The private workflow's package list did not match this platform.")

    for index, step in enumerate((step for step in steps if "run" in step), start=1):
        print(f"Executing private build step {index}.", flush=True)
        if "if" in step:
            raise PilotError("Conditional private build steps are unsupported in this validation.")
        environment = {
            key: value
            for key, value in os.environ.items()
            if key not in {"GITHUB_TOKEN", "GH_TOKEN", "GITHUB_ENV", "GITHUB_OUTPUT", "GITHUB_PATH",
                           "GITHUB_STEP_SUMMARY", "ACTIONS_RUNTIME_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_TOKEN"}
        }
        environment.update({key: render(value, expressions) for key, value in step.get("env", {}).items()})
        directory = (SOURCE / step.get("working-directory", ".")).resolve()
        if not directory.is_relative_to(SOURCE.resolve()):
            raise PilotError("A build step would leave the private checkout.")
        shell = step.get("shell", "bash")
        extension = {"bash": "sh", "powershell": "ps1"}[shell]
        script = TEMP / f"private-step.{extension}"
        body = render(step["run"], expressions)
        if shell == "powershell":
            script.write_text("$ErrorActionPreference = 'Stop'\n" + body, encoding="utf-8-sig")
            command = ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)]
        else:
            trap = """trap 'printf "\\nPILOT_FAILURE_LINE=%d\\n" "$((LINENO - 1))" >&2' ERR"""
            script.write_text(trap + "\n" + body, encoding="utf-8", newline="\n")
            command = [bash, "--noprofile", "--norc", "-eE", "-o", "pipefail", script.as_posix()]
        log = TEMP / f"build-step-{index}.log"
        try:
            with log.open("wb") as output:
                private_command(command, directory, environment, output)
        except PilotError:
            # A line number is enough to locate a failing private shell command.
            failure_line = re.search(rb"(?m)^PILOT_FAILURE_LINE=(\d{1,4})\r?$", log.read_bytes())
            if platform == "windows" and step.get("name") == "Bundle mihomo kernel" and (directory / "m.zip").is_file():
                print("Retrying Windows dependency extraction from the downloaded archive.", flush=True)
                with log.open("ab") as output:
                    finish_windows_dependency(directory, environment, output)
                continue
            if failure_line:
                print(f"Private shell command failed at line {int(failure_line[1])}.", flush=True)
            raise

    for asset in assets:
        path = SOURCE / asset
        if not path.resolve().is_relative_to(SOURCE.resolve()) or not path.is_file() or not path.stat().st_size:
            raise PilotError("A required platform package is missing.")
    MANIFEST.write_text(json.dumps(assets), encoding="utf-8")
    print("Platform packages verified.")


def github_request(host, token, endpoint, package=None):
    connection = http.client.HTTPSConnection(host, timeout=180)
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2026-03-10",
        "User-Agent": "private-draft-validation",
    }
    try:
        if package is None:
            connection.request("GET", endpoint, headers=headers)
        else:
            headers.update({"Content-Type": "application/octet-stream", "Content-Length": str(package.stat().st_size)})
            with package.open("rb") as data:
                connection.request("POST", endpoint, body=data, headers=headers)
        with connection.getresponse() as response:
            expected = 200 if package is None else 201
            if response.status != expected:
                raise PilotError(f"Private destination API returned HTTP {response.status}.")
            return json.load(response)
    finally:
        connection.close()


def upload(platform):
    token = secret("DRAFT_CREDENTIAL")
    repository, tag = settings(destination=REPOSITORY_NAME, draft_tag=r"ci-validation-[A-Za-z0-9.-]+")
    destination = github_request("api.github.com", token, f"/repos/{repository}")
    if destination["private"] is not True or destination["full_name"].lower() != repository.lower():
        raise PilotError("The upload destination did not pass the privacy check.")
    listing = github_request("api.github.com", token, f"/repos/{repository}/releases?per_page=100")
    matches = [release for release in listing if release["tag_name"] == tag]
    if len(matches) != 1 or matches[0]["draft"] is not True:
        raise PilotError("The destination is not the configured validation draft.")
    draft_id = int(matches[0]["id"])

    assets = json.loads(MANIFEST.read_text(encoding="utf-8"))
    if len(assets) != PACKAGE_COUNTS[platform]:
        raise PilotError("The verified package count did not match this platform.")
    for asset in assets:
        path = SOURCE / asset
        with path.open("rb") as handle:
            digest = "sha256:" + hashlib.file_digest(handle, "sha256").hexdigest()
        query = urlencode({"name": path.name})
        uploaded = github_request(
            "uploads.github.com", token, f"/repos/{repository}/releases/{draft_id}/assets?{query}", path
        )
        if uploaded["state"] != "uploaded" or uploaded["size"] != path.stat().st_size or uploaded["digest"] != digest:
            raise PilotError("The uploaded package did not pass integrity verification.")
    print(f"Verified {len(assets)} package(s) on the private draft.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=("checkout", "build", "upload"))
    parser.add_argument("platform", choices=PACKAGE_COUNTS, nargs="?")
    args = parser.parse_args()
    try:
        if args.operation == "checkout":
            checkout()
        elif args.operation == "build":
            build(args.platform)
        else:
            upload(args.platform)
    except PilotError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    except Exception:
        print("::error::Validation failed. Private error details were withheld.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
