"""Build a verified version and upload its packages to a private release draft."""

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
from urllib.parse import quote, urlencode


PACKAGE_COUNTS = {"windows": 2, "macos": 2, "android": 1, "ios": 1}
REPOSITORY_NAME = r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+"
TEMP = Path(os.environ.get("RUNNER_TEMP", "."))
SOURCE = TEMP / "private-build-source"
MANIFEST = TEMP / "private-package-manifest.json"
SETTINGS = TEMP / "private-release-build.json"
EXPRESSION = re.compile(r"\$\{\{\s*(.*?)\s*\}\}", re.DOTALL)
GIT_SHA = r"[a-f0-9]{40}"
RELEASE_TAG = re.compile(r"v((?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*))(?:\+([1-9]\d*))?")


class PilotError(Exception):
    """An error safe to report in a public log."""


def secret(name, pattern=r"[!-~]+"):
    value = os.environ.pop(name, "")
    if not re.fullmatch(pattern, value):
        raise PilotError("A required validation setting is invalid or unavailable.")
    return value


def initialize():
    source = secret("SOURCE_REPOSITORY_NAME", r"[A-Za-z0-9_.-]+")
    destination = secret("DESTINATION_REPOSITORY_NAME", r"[A-Za-z0-9_.-]+")
    owner = secret("GITHUB_REPOSITORY_OWNER", r"[A-Za-z0-9-]+")
    decoded = subprocess.run(
        ["node", str(Path(__file__).with_name("open_build_request.mjs"))],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if decoded.returncode:
        raise PilotError("The encrypted build request could not be verified.")
    payload = json.loads(decoded.stdout)
    tag = RELEASE_TAG.fullmatch(payload["tag"])
    revision = payload["commit"]
    if tag is None or not re.fullmatch(GIT_SHA, revision) or source == destination:
        raise PilotError("The encrypted build request is invalid.")
    request = {
        "source": f"{owner}/{source}",
        "destination": f"{owner}/{destination}",
        "revision": revision,
        "tag": tag[0],
        "version": tag[1],
        "build": tag[2] or "1",
    }
    descriptor = os.open(SETTINGS, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        json.dump(request, output)
    print("Encrypted build request verified.")


def settings():
    return json.loads(SETTINGS.read_text(encoding="utf-8"))


def private_repository(token, repository):
    metadata = github_request("api.github.com", token, f"/repos/{repository}")
    if metadata["private"] is not True or metadata["full_name"].lower() != repository.lower():
        raise PilotError("The configured repository did not pass the privacy check.")
    return metadata


def verify_source():
    token = secret("SOURCE_CREDENTIAL")
    request = settings()
    repository = request["source"]
    meta = private_repository(token, repository)
    tag = quote(request["tag"], safe="")
    revision = request["revision"]
    ref = github_request("api.github.com", token, f"/repos/{repository}/git/ref/tags/{tag}")["object"]
    for _ in range(5):
        if ref["type"] != "tag":
            break
        tag_sha = ref["sha"]
        if not re.fullmatch(GIT_SHA, tag_sha):
            raise PilotError("The annotated tag is invalid.")
        ref = github_request("api.github.com", token, f"/repos/{repository}/git/tags/{tag_sha}")["object"]
    if ref["type"] != "commit" or ref["sha"] != revision:
        raise PilotError("The source tag no longer points to the requested commit.")
    default_branch = quote(meta["default_branch"], safe="")
    comparison = github_request(
        "api.github.com", token, f"/repos/{repository}/compare/{revision}...{default_branch}?per_page=1"
    )
    if comparison["status"] not in {"ahead", "identical"}:
        raise PilotError("The tagged commit is outside the source repository's default branch.")
    print("Private source tag and commit verified.")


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
    request = settings()
    repository, revision = request["source"], request["revision"]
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
            ["git", "fetch", "--no-tags", "--depth=1", f"https://github.com/{repository}.git", "refs/tags/" + request["tag"]],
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
    import yaml

    request = settings()
    workflow = SOURCE / ".github/workflows/private-build-release.yml"
    if not workflow.is_file():
        workflow = workflow.with_name("build-release.yml")
    document = yaml.safe_load(workflow.read_text(encoding="utf-8"))
    job = document["jobs"][platform]
    steps = job["steps"]
    configuration = document["env"]
    expressions = {
        "needs.meta.outputs.version": request["version"],
        "needs.meta.outputs.build": request["build"],
        "needs.meta.outputs.publish": "false",
        "needs.meta.outputs.publish == 'true' && vars.ANDROID_RELEASE_CERT_SHA256 || ''": "",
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

    job_environment = {key: render(value, expressions) for key, value in job.get("env", {}).items()}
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
        environment.update(job_environment)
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


def github_request(host, token, endpoint, *, package=None, data=None):
    connection = http.client.HTTPSConnection(host, timeout=180)
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2026-03-10",
        "User-Agent": "private-draft-build",
    }
    try:
        if package is not None:
            headers.update({"Content-Type": "application/octet-stream", "Content-Length": str(package.stat().st_size)})
            with package.open("rb") as contents:
                connection.request("POST", endpoint, body=contents, headers=headers)
            expected = 201
        elif data is not None:
            headers["Content-Type"] = "application/json"
            connection.request("POST", endpoint, body=json.dumps(data).encode(), headers=headers)
            expected = 201
        else:
            connection.request("GET", endpoint, headers=headers)
            expected = 200
        with connection.getresponse() as response:
            if response.status != expected:
                raise PilotError(f"The private GitHub API returned HTTP {response.status}.")
            return json.load(response)
    finally:
        connection.close()


def release_marker(request):
    return f'<!-- draft-build-source:{request["revision"]} -->'


def find_draft(token, request):
    repository, tag = request["destination"], request["tag"]
    page = 1
    while True:
        releases = github_request("api.github.com", token, f"/repos/{repository}/releases?per_page=100&page={page}")
        matches = [release for release in releases if release["tag_name"] == tag]
        if matches:
            if len(matches) != 1 or matches[0]["draft"] is not True:
                raise PilotError("The release tag is already in use outside the build draft.")
            if release_marker(request) not in (matches[0]["body"] or ""):
                raise PilotError("The existing draft does not belong to the requested source commit.")
            return matches[0]
        if len(releases) < 100:
            return None
        page += 1


def prepare_draft():
    token = secret("DRAFT_CREDENTIAL")
    request = settings()
    repository = request["destination"]
    destination = private_repository(token, repository)
    branch = quote(destination["default_branch"], safe="")
    snapshot = github_request("api.github.com", token, f"/repos/{repository}/commits/{branch}")
    commit, tree_sha = snapshot["sha"], snapshot["commit"]["tree"]["sha"]
    if not re.fullmatch(GIT_SHA, commit) or not re.fullmatch(GIT_SHA, tree_sha):
        raise PilotError("The private destination commit was invalid.")
    tree = github_request("api.github.com", token, f"/repos/{repository}/git/trees/{tree_sha}?recursive=1")
    if tree["truncated"] or [(item["path"], item["type"]) for item in tree["tree"]] != [("README.md", "blob")]:
        raise PilotError("The private destination snapshot must contain only README.md.")
    if os.environ.get("VERIFY_ONLY") == "true":
        print("Private destination verified. Read-only check completed.")
        return
    if find_draft(token, request) is None:
        draft = github_request(
            "api.github.com", token, f"/repos/{repository}/releases",
            data={
                "tag_name": request["tag"],
                "target_commitish": commit,
                "name": f'AngelWings {request["tag"]}',
                "draft": True,
                "body": (
                    f"{release_marker(request)}\n\n"
                    "Four-platform build draft. Android uses development signing. "
                    "The packages omit the application download credential."
                ),
            },
        )
        if draft["draft"] is not True or draft["tag_name"] != request["tag"]:
            raise PilotError("The release API did not return the expected draft.")
    print("Private draft is ready for package uploads.")


def upload(platform):
    token = secret("DRAFT_CREDENTIAL")
    request = settings()
    repository = request["destination"]
    private_repository(token, repository)
    draft = find_draft(token, request)
    if draft is None:
        raise PilotError("The prepared private draft is unavailable.")
    draft_id = int(draft["id"])
    label = f'Source {request["revision"]}'
    assets = json.loads(MANIFEST.read_text(encoding="utf-8"))
    if len(assets) != PACKAGE_COUNTS[platform]:
        raise PilotError("The verified package count did not match this platform.")
    for asset in assets:
        path = SOURCE / asset
        existing = next((item for item in draft["assets"] if item["name"] == path.name), None)
        if existing:
            if (existing["state"] != "uploaded" or existing["label"] != label or existing["size"] <= 0
                    or not re.fullmatch(r"sha256:[a-f0-9]{64}", existing["digest"] or "")):
                raise PilotError("A draft attachment already exists with an incompatible origin or digest.")
            continue
        with path.open("rb") as handle:
            digest = "sha256:" + hashlib.file_digest(handle, "sha256").hexdigest()
        query = urlencode({"name": path.name, "label": label})
        uploaded = github_request(
            "uploads.github.com", token, f"/repos/{repository}/releases/{draft_id}/assets?{query}", package=path
        )
        if (uploaded["state"] != "uploaded" or uploaded["size"] != path.stat().st_size
                or uploaded["digest"] != digest or uploaded["label"] != label):
            raise PilotError("The uploaded package did not pass integrity verification.")
    print(f"Verified {len(assets)} package(s) on the private draft.")


def main():
    parser = argparse.ArgumentParser()
    operations = {
        "initialize": initialize,
        "verify-source": verify_source,
        "prepare-draft": prepare_draft,
        "checkout": checkout,
        "build": build,
        "upload": upload,
    }
    parser.add_argument("operation", choices=operations)
    parser.add_argument("platform", choices=PACKAGE_COUNTS, nargs="?")
    args = parser.parse_args()
    try:
        if args.operation in {"build", "upload"}:
            operations[args.operation](args.platform)
        else:
            operations[args.operation]()
    except PilotError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    except Exception:
        print("::error::Validation failed. Private error details were withheld.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
