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
import time
import urllib.request
import zipfile
from pathlib import Path
from urllib.parse import quote, urlencode


PACKAGE_SUFFIXES = {
    "windows": ("windows-x64.zip", "windows-x64-setup.exe"),
    "macos": ("macos-universal.zip", "macos-universal.dmg"),
    "android": ("android.apk",),
    "ios": ("ios-sideload.ipa",),
}
PACKAGE_COUNTS = {platform: len(suffixes) for platform, suffixes in PACKAGE_SUFFIXES.items()}
MACOS_SLICES = {"macos-amd64": "amd64", "macos-arm64": "arm64"}
SLICE_NAME = re.compile(r"aw-macos-([1-9]\d*)-([1-9]\d*)-(amd64|arm64)")
ANDROID_SIGNING_SECRETS = (
    "ANDROID_KEYSTORE_B64", "ANDROID_STORE_PASSWORD", "ANDROID_KEY_ALIAS", "ANDROID_KEY_PASSWORD",
)
REPOSITORY_NAME = r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+"
TEMP = Path(os.environ.get("RUNNER_TEMP", "."))
SOURCE = TEMP / "private-build-source"
MANIFEST = TEMP / "private-package-manifest.json"
SETTINGS = TEMP / "private-release-build.json"
EXPRESSION = re.compile(r"\$\{\{\s*(.*?)\s*\}\}", re.DOTALL)
GIT_SHA = r"[a-f0-9]{40}"
RELEASE_TAG = re.compile(r"v((?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*))(?:\+([1-9]\d*))?")
SHA256 = r"[a-f0-9]{64}"
PRODUCTION_LABEL = rf"Production source {GIT_SHA} / run [1-9]\d* / attempt [1-9]\d*"
PRODUCTION_MANIFEST = re.compile(r"^<!-- production-build: (.+) -->$", re.MULTILINE)
UNTAGGED_DRAFT = re.compile(r"untagged-[a-f0-9]{20}")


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
    production = payload.get("production", False)
    requested_production = os.environ.get("REQUEST_PRODUCTION") == "true"
    if (tag is None or not re.fullmatch(GIT_SHA, revision) or source == destination
            or production is not requested_production):
        raise PilotError("The encrypted build request is invalid.")
    if production and (
        not re.fullmatch(r"[a-z0-9-]+", os.environ.get("DISPATCH_APP_SLUG", ""))
        or os.environ.get("GITHUB_ACTOR") != f'{os.environ["DISPATCH_APP_SLUG"]}[bot]'
        or os.environ.get("REQUEST_PLATFORM") != "all"
        or os.environ.get("VERIFY_ONLY") != "false"
    ):
        raise PilotError("Production requires an authenticated dispatch for all four platforms.")
    request = {
        "source": f"{owner}/{source}",
        "destination": f"{owner}/{destination}",
        "revision": revision,
        "tag": tag[0],
        "version": tag[1],
        "build": tag[2] or "1",
        "production": production,
    }
    if production:
        notes = payload.get("notes", "")
        if not isinstance(notes, str):
            raise PilotError("The release notes in the encrypted request are invalid.")
        request["notes"] = notes.strip()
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


def tag_commit(token, repository, tag, *, missing_ok=False):
    ref = github_request(
        "api.github.com", token, f"/repos/{repository}/git/ref/tags/{quote(tag, safe='')}", missing_ok=missing_ok,
    )
    if ref is None:
        return None
    ref = ref["object"]
    for _ in range(5):
        if ref["type"] != "tag":
            break
        tag_sha = ref["sha"]
        if not re.fullmatch(GIT_SHA, tag_sha):
            raise PilotError("The annotated tag is invalid.")
        ref = github_request("api.github.com", token, f"/repos/{repository}/git/tags/{tag_sha}")["object"]
    if ref["type"] != "commit" or not re.fullmatch(GIT_SHA, ref["sha"]):
        raise PilotError("The version tag did not resolve to a commit.")
    return ref["sha"]


def verify_source():
    token = secret("SOURCE_CREDENTIAL")
    request = settings()
    repository = request["source"]
    meta = private_repository(token, repository)
    revision = request["revision"]
    if tag_commit(token, repository, request["tag"]) != revision:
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
        if key in expressions:
            return expressions[key]
        if key.endswith("&& secrets.RELEASE_READ_TOKEN || ''") or (
            "&& secrets.ANDROID_" in key and key.endswith(" || ''")
        ):
            return ""
        raise KeyError(key)

    return EXPRESSION.sub(replace, str(value))


def production_package_names(request, platform=None):
    suffixes = PACKAGE_SUFFIXES[platform] if platform else (
        suffix for platform_suffixes in PACKAGE_SUFFIXES.values() for suffix in platform_suffixes
    )
    return {f'AngelWings-{request["version"]}-{suffix}' for suffix in suffixes}


def optional_package_names(request, platform=None):
    return {f'AngelWings-{request["version"]}-windows-x64.update.json'} if platform in (None, "windows") else set()


def valid_package_paths(paths, request, platform):
    if not isinstance(paths, list) or any(
        not isinstance(path, str) or not re.fullmatch(r"dist/[A-Za-z0-9.+_-]+", path) for path in paths
    ):
        return False
    names = {Path(path).name for path in paths}
    required = production_package_names(request, platform)
    return len(names) == len(paths) and required <= names <= required | optional_package_names(request, platform)


def production_settings(request, platform):
    token = secret("RELEASE_READ_TOKEN", r"github_pat_[A-Za-z0-9_]+")
    private_repository(token, request["destination"])
    values = {"RELEASE_READ_TOKEN": token}
    if platform == "android":
        values.update({key: secret(key) for key in ANDROID_SIGNING_SECRETS})
        values["ANDROID_RELEASE_CERT_SHA256"] = secret("ANDROID_RELEASE_CERT_SHA256", r"[A-Fa-f0-9]{64}").lower()
    return values


def verify_android_package(package, fingerprint, expected_abi):
    abis = ("arm64-v8a", "armeabi-v7a", "x86_64")
    libraries = ("libmihomo_exec.so", "libangelwings_vpn.so")
    if expected_abi is not None:
        if expected_abi != "arm64-v8a":
            raise PilotError("The private workflow declared an unsupported Android ABI.")
        abis = (expected_abi,)
        libraries += ("libapp.so", "libflutter.so")
    sdk = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
    if not sdk:
        raise PilotError("The Android SDK was unavailable for certificate verification.")
    signers = [path for path in Path(sdk).glob("build-tools/*/apksigner")
               if re.fullmatch(r"\d+(?:\.\d+)*", path.parent.name)]
    if not signers:
        raise PilotError("The Android SDK did not provide apksigner.")
    signer = max(signers, key=lambda path: tuple(map(int, path.parent.name.split("."))))
    result = subprocess.run(
        [str(signer), "verify", "--print-certs", str(package)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False, text=True,
    )
    certificates = re.findall(
        rf"(?mi)^(?:Signer[ :]|V[0-9.]+ Signer[ :]).*certificate SHA-256 digest: ({SHA256})$", result.stdout,
    )
    if result.returncode or {certificate.lower() for certificate in certificates} != {fingerprint}:
        raise PilotError("The production APK did not match the configured Android release certificate.")
    required = {"assets/mihomo/GeoSite.dat", "assets/mihomo/geoip.metadb"}
    required.update(f"lib/{abi}/{library}" for abi in abis for library in libraries)
    with zipfile.ZipFile(package) as archive:
        entries = set(archive.namelist())
    if not required <= entries:
        raise PilotError("The production APK is missing native libraries or data files.")
    if expected_abi is not None:
        native_library = re.compile(r"lib/([^/]+)/[^/]+\.so")
        packaged_abis = {
            match[1] for entry in entries if (match := native_library.fullmatch(entry))
        }
        if packaged_abis != {expected_abi}:
            raise PilotError("The production APK contained native libraries for an unexpected ABI.")
    print("Android distribution certificate verified.")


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


def load_private_workflow():
    import yaml

    request = settings()
    workflow = SOURCE / ".github/workflows/private-build-release.yml"
    if not workflow.is_file():
        workflow = workflow.with_name("build-release.yml")
    document = yaml.safe_load(workflow.read_text(encoding="utf-8"))
    expressions = {
        "needs.meta.outputs.version": request["version"],
        "needs.meta.outputs.build": request["build"],
        "needs.meta.outputs.publish": str(request["production"]).lower(),
        "needs.meta.outputs.publish == 'true' && vars.ANDROID_RELEASE_CERT_SHA256 || ''": "",
    }
    # Only older workflows download a prebuilt kernel using these settings.
    configuration = document.get("env", {})
    if not isinstance(configuration, dict):
        raise PilotError("The source build settings are unsupported.")
    if "MIHOMO_REPO" in configuration or "MIHOMO_VERSION" in configuration:
        repository = configuration.get("MIHOMO_REPO", "")
        version = configuration.get("MIHOMO_VERSION", "")
        if (not isinstance(repository, str) or not re.fullmatch(REPOSITORY_NAME, repository)
                or not isinstance(version, str) or not re.fullmatch(r"v\d+\.\d+\.\d+", version)):
            raise PilotError("The source build settings are unsupported.")
        expressions.update({"env.MIHOMO_REPO": repository, "env.MIHOMO_VERSION": version})
    return request, document["jobs"], expressions


def analyze():
    request, jobs, expressions = load_private_workflow()
    if not request["production"]:
        raise PilotError("A production request is required to run release analysis.")
    run_steps = [step for step in jobs["analyze"]["steps"] if "run" in step]
    if not run_steps:
        raise PilotError("The private workflow did not define release analysis commands.")
    step_environments = [
        {key: render(value, expressions) for key, value in step.get("env", {}).items()} for step in run_steps
    ]
    run_private_steps("analyze", run_steps, step_environments, expressions, {})


def build(platform):
    request, jobs, expressions = load_private_workflow()
    if platform in MACOS_SLICES:
        # Older source tags build their own universal binary on macOS.
        if "macos-core" not in jobs:
            print("This tag builds the kernel locally.")
            return
        arch = MACOS_SLICES[platform]
        steps = [step for step in jobs["macos-core"]["steps"] if "run" in step]
        run_private_steps(platform, steps, [{} for _ in steps], {**expressions, "matrix.arch": arch}, {})
        return
    draft_token = secret("DRAFT_CREDENTIAL") if platform == "macos" and "macos-core" in jobs else None
    production = request["production"]
    release_values = production_settings(request, platform) if production else {}
    job = jobs[platform]
    steps = job["steps"]

    # The selected private workflow supplies the package list and platform commands.
    # Its Actions, including artifact upload and checkout, are handled here instead.
    path_specs = [step["with"]["path"] for step in steps if step.get("uses", "").startswith("actions/upload-artifact@")]
    assets = render(path_specs[0], expressions).splitlines() if len(path_specs) == 1 else []
    assets = [asset.strip() for asset in assets if asset.strip()]
    if not valid_package_paths(assets, request, platform):
        raise PilotError("The private workflow's package list did not match this platform.")

    env_expressions = dict(expressions)
    for key, value in release_values.items():
        context = "vars" if key == "ANDROID_RELEASE_CERT_SHA256" else "secrets"
        env_expressions[f"needs.meta.outputs.publish == 'true' && {context}.{key} || ''"] = value
    job_environment = {key: render(value, env_expressions) for key, value in job.get("env", {}).items()}
    run_steps = [step for step in steps if "run" in step]
    if production and platform == "android":
        # Tagged workflows can contain an older apksigner output parser.
        run_steps = [step for step in run_steps if step.get("name") != "Verify artifact"]
    step_environments = [
        {key: render(value, env_expressions) for key, value in step.get("env", {}).items()} for step in run_steps
    ]
    if production:
        required = {key: value for key, value in release_values.items() if key != "ANDROID_RELEASE_CERT_SHA256"}
        if not any(required.items() <= environment.items() for environment in step_environments):
            raise PilotError("The private workflow does not support this platform's production packages.")
    before_step = {}
    if draft_token:
        if sum(step.get("id") == "merge_macos_core" for step in run_steps) != 1:
            raise PilotError("The macOS workflow is missing its universal merge step.")
        before_step["merge_macos_core"] = lambda: collect_macos_slices(draft_token, request)
    run_private_steps(platform, run_steps, step_environments, expressions, job_environment, before_step=before_step)

    for asset in assets:
        path = SOURCE / asset
        if not path.resolve().is_relative_to(SOURCE.resolve()) or not path.is_file() or not path.stat().st_size:
            raise PilotError("A required platform package is missing.")
    if production and platform == "android":
        verify_android_package(SOURCE / assets[0], release_values["ANDROID_RELEASE_CERT_SHA256"],
                               job_environment.get("ANDROID_PACKAGE_ABI"))
    MANIFEST.write_text(json.dumps(assets), encoding="utf-8")
    print("Platform packages verified.")


def run_private_steps(platform, run_steps, step_environments, expressions, job_environment, *, before_step=None):
    bash = "bash"
    if os.name == "nt":
        git_bash = Path(os.environ["ProgramFiles"]) / "Git/bin/bash.exe"
        if not git_bash.is_file():
            raise PilotError("The Windows runner is missing Git for Windows Bash.")
        bash = str(git_bash)
    for index, (step, step_environment) in enumerate(zip(run_steps, step_environments), start=1):
        print(f"Executing private build step {index}.", flush=True)
        if "if" in step:
            raise PilotError("Conditional private build steps are unsupported in this validation.")
        if before_step and step.get("id") in before_step:
            before_step[step["id"]]()
        environment = {
            key: value
            for key, value in os.environ.items()
            if key not in {"GITHUB_TOKEN", "GH_TOKEN", "DRAFT_CREDENTIAL", "GITHUB_ENV", "GITHUB_OUTPUT", "GITHUB_PATH",
                           "GITHUB_STEP_SUMMARY", "ACTIONS_RUNTIME_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
                           "RELEASE_READ_TOKEN", "ANDROID_RELEASE_CERT_SHA256", *ANDROID_SIGNING_SECRETS}
        }
        environment.update(job_environment)
        environment.update(step_environment)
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


def github_request(host, token, endpoint, *, package=None, data=None, method="GET", missing_ok=False, download=None):
    connection = http.client.HTTPSConnection(host, timeout=180)
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2026-03-10",
        "User-Agent": "private-draft-build",
    }
    try:
        if download is not None:
            headers["Accept"] = "application/octet-stream"
            connection.request("GET", endpoint, headers=headers)
            with connection.getresponse() as response, download.open("xb") as output:
                if response.status == 200:
                    shutil.copyfileobj(response, output)
                elif response.status == 302 and response.getheader("Location", "").startswith("https://"):
                    # Never forward the installation token to the signed download URL.
                    with urllib.request.urlopen(response.getheader("Location"), timeout=180) as stream:
                        shutil.copyfileobj(stream, output)
                else:
                    raise PilotError("A private macOS component could not be downloaded.")
            return
        if package is not None:
            headers.update({"Content-Type": "application/octet-stream", "Content-Length": str(package.stat().st_size)})
            with package.open("rb") as contents:
                connection.request("POST", endpoint, body=contents, headers=headers)
            expected = 201
        elif data is not None:
            headers["Content-Type"] = "application/json"
            connection.request("POST" if method == "GET" else method, endpoint, body=json.dumps(data).encode(), headers=headers)
            expected = 200 if method == "PATCH" else 201
        else:
            connection.request(method, endpoint, headers=headers)
            expected = 204 if method == "DELETE" else 200
        with connection.getresponse() as response:
            if missing_ok and response.status == 404:
                return None
            if response.status != expected:
                raise PilotError(f"The private GitHub API returned HTTP {response.status}.")
            return json.load(response) if expected != 204 else None
    finally:
        connection.close()


def release_marker(request):
    return f'<!-- draft-build-source:{request["revision"]} -->'


def run_identity():
    run = os.environ.get("GITHUB_RUN_ID", "")
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "")
    if not all(re.fullmatch(r"[1-9]\d*", value) for value in (run, attempt)):
        raise PilotError("The build run could not be identified.")
    return run, attempt


def production_identity(request):
    run, attempt = run_identity()
    return f"aw-production-{run}-{attempt}-", f'Production source {request["revision"]} / run {run} / attempt {attempt}'


def release_assets(token, endpoint):
    assets = []
    page = 1
    while True:
        batch = github_request("api.github.com", token, f"{endpoint}/assets?per_page=100&page={page}")
        assets.extend(batch)
        if len(batch) < 100:
            return assets
        page += 1


def verified_asset(asset, label):
    return (asset["state"] == "uploaded" and (asset["label"] or "") == label and asset["size"] > 0
            and re.fullmatch(rf"sha256:{SHA256}", asset["digest"] or ""))


def asset_metadata(asset):
    return {field: asset[field] for field in ("id", "digest", "size")}


def matches_draft_tag(release, request):
    if release["tag_name"] == request["tag"]:
        return True
    # GitHub can assign a placeholder tag when editing an unpublished release.
    body = release["body"] or ""
    return (release["draft"] is True and UNTAGGED_DRAFT.fullmatch(release["tag_name"])
            and release["name"] == f'AngelWings {request["tag"]}'
            and release_marker(request) in body and PRODUCTION_MANIFEST.search(body) is not None)


def find_release(token, request):
    repository = request["destination"]
    matches = []
    page = 1
    while True:
        releases = github_request("api.github.com", token, f"/repos/{repository}/releases?per_page=100&page={page}")
        matches.extend(release for release in releases if matches_draft_tag(release, request))
        if len(releases) < 100:
            break
        page += 1
    if not matches:
        return None
    if len(matches) != 1:
        raise PilotError("The release tag is already in use outside the build draft.")
    if release_marker(request) not in (matches[0]["body"] or ""):
        raise PilotError("The existing release does not belong to the requested source commit.")
    return matches[0]


def find_draft(token, request):
    release = find_release(token, request)
    if release is not None and release["draft"] is not True:
        raise PilotError("The release tag is already in use outside the build draft.")
    return release


def verify_destination_snapshot(token, repository, ref):
    snapshot = github_request("api.github.com", token, f"/repos/{repository}/commits/{quote(ref, safe='')}")
    commit, tree_sha = snapshot["sha"], snapshot["commit"]["tree"]["sha"]
    if not re.fullmatch(GIT_SHA, commit) or not re.fullmatch(GIT_SHA, tree_sha):
        raise PilotError("The private destination commit was invalid.")
    tree = github_request("api.github.com", token, f"/repos/{repository}/git/trees/{tree_sha}?recursive=1")
    if tree["truncated"] or [(item["path"], item["type"]) for item in tree["tree"]] != [("README.md", "blob")]:
        raise PilotError("The private destination snapshot must contain only README.md.")
    return commit


def verify_release_assets(token, endpoint, metadata):
    assets = release_assets(token, endpoint)
    if (len(assets) != len(metadata) or {asset["name"] for asset in assets} != metadata.keys()
            or any(not verified_asset(asset, "") or asset_metadata(asset) != metadata[asset["name"]]
                   for asset in assets)):
        raise PilotError("The release attachments do not match the verified production artifacts.")


def verify_published_release(token, request, release):
    body = release["body"] or ""
    markers = PRODUCTION_MANIFEST.findall(body)
    if (release["draft"] is not False or release["prerelease"] is not False
            or release["tag_name"] != request["tag"] or release_marker(request) not in body.splitlines()
            or len(markers) != 1):
        raise PilotError("The published release does not have a verified production record for this request.")
    try:
        manifest = json.loads(markers[0])
        label, assets = manifest["label"], manifest["assets"]
    except (ValueError, TypeError, KeyError):
        raise PilotError("The published release has an invalid production record.") from None
    required = production_package_names(request)
    if (not isinstance(label, str) or not re.fullmatch(PRODUCTION_LABEL, label)
            or not label.startswith(f'Production source {request["revision"]} /')
            or not isinstance(assets, dict)
            or not required <= assets.keys() <= required | optional_package_names(request)):
        raise PilotError("The published release has an invalid production record.")

    repository = request["destination"]
    target = release["target_commitish"]
    if (not isinstance(target, str) or not re.fullmatch(GIT_SHA, target)
            or tag_commit(token, repository, request["tag"]) != target):
        raise PilotError("The published tag does not match the verified private snapshot.")
    if verify_destination_snapshot(token, repository, target) != target:
        raise PilotError("The published destination snapshot did not match the tag.")
    verify_release_assets(token, f'/repos/{repository}/releases/{int(release["id"])}', assets)


def slice_label(request, run, attempt):
    return f'macOS source {request["revision"]} / run {run} / attempt {attempt}'


def package_digest(path):
    with path.open("rb") as handle:
        return "sha256:" + hashlib.file_digest(handle, "sha256").hexdigest()


def collect_macos_slices(token, request):
    repository = request["destination"]
    private_repository(token, repository)
    draft = find_draft(token, request)
    if draft is None:
        raise PilotError("The private macOS draft is unavailable.")
    endpoint = f'/repos/{repository}/releases/{int(draft["id"])}'
    run, attempt = run_identity()
    label = slice_label(request, run, attempt)
    expected = {f"aw-macos-{run}-{attempt}-{arch}": arch for arch in MACOS_SLICES.values()}
    # Flutter and both Go jobs start together. Only wait for outstanding uploads.
    deadline = time.monotonic() + 15 * 60
    while True:
        assets = {item["name"]: item for item in release_assets(token, endpoint)}
        if all(name in assets and assets[name]["state"] == "uploaded" for name in expected):
            break
        if time.monotonic() >= deadline:
            raise PilotError("Timed out waiting for macOS components. Retry the full build.")
        time.sleep(10)

    target = SOURCE / "bin/mihomo"
    target.mkdir(parents=True, exist_ok=True)
    for name, arch in expected.items():
        asset = assets[name]
        if not verified_asset(asset, label):
            raise PilotError("A macOS component has invalid provenance.")
        path = target / f"mihomo-{arch}"
        github_request("api.github.com", token, f'/repos/{repository}/releases/assets/{int(asset["id"])}',
                       download=path)
        if path.stat().st_size != asset["size"] or package_digest(path) != asset["digest"]:
            raise PilotError("A macOS component failed integrity verification.")
    for name in expected:
        github_request("api.github.com", token, f'/repos/{repository}/releases/assets/{int(assets[name]["id"])}',
                       method="DELETE")
    print("Verified and removed both temporary macOS components from the private draft.", flush=True)


def prepare_draft():
    token = secret("DRAFT_CREDENTIAL")
    request = settings()
    repository = request["destination"]
    destination = private_repository(token, repository)
    commit = verify_destination_snapshot(token, repository, destination["default_branch"])
    if os.environ.get("VERIFY_ONLY") == "true":
        print("Private destination verified. Read-only check completed.")
        return
    release = find_release(token, request)
    build_required = release is None or release["draft"] is True
    if build_required and request["production"] and not request["notes"]:
        raise PilotError("Resubmit the production request with generated release notes.")
    if not build_required:
        if not request["production"]:
            raise PilotError("The release tag is already in use outside the build draft.")
        verify_published_release(token, request, release)
        print("The production release for this request is already published. All attachments verified.")
    elif release is None:
        notes = (
            "A production build is staging its packages for verification."
            if request["production"]
            else "Four-platform build draft. Android uses development signing. "
                 "The packages omit the application download credential."
        )
        draft = github_request(
            "api.github.com", token, f"/repos/{repository}/releases",
            data={
                "tag_name": request["tag"],
                "target_commitish": commit,
                "name": f'AngelWings {request["tag"]}',
                "draft": True,
                "body": f"{release_marker(request)}\n\n{notes}",
            },
        )
        if draft["draft"] is not True or draft["tag_name"] != request["tag"]:
            raise PilotError("The release API did not return the expected draft.")
    else:
        # The workflow concurrency group serializes runs. Clean up interrupted transfers.
        for asset in release_assets(token, f'/repos/{repository}/releases/{int(release["id"])}'):
            match = SLICE_NAME.fullmatch(asset["name"])
            if match and asset["label"] == slice_label(request, match[1], match[2]):
                github_request("api.github.com", token, f'/repos/{repository}/releases/assets/{int(asset["id"])}',
                               method="DELETE")
    if build_required:
        print("Private draft is ready for package uploads.")
    if outputs := os.environ.get("GITHUB_OUTPUT"):
        with open(outputs, "a", encoding="utf-8") as output:
            output.write(f"build_required={'true' if build_required else 'false'}\n")


def upload(platform):
    token = secret("DRAFT_CREDENTIAL")
    if platform in MACOS_SLICES and "macos-core" not in load_private_workflow()[1]:
        return
    request = settings()
    repository = request["destination"]
    private_repository(token, repository)
    draft = find_draft(token, request)
    if draft is None:
        raise PilotError("The prepared private draft is unavailable.")
    draft_id = int(draft["id"])
    production = request["production"]
    current = release_assets(token, f"/repos/{repository}/releases/{draft_id}") if production else draft["assets"]
    if platform in MACOS_SLICES:
        run, attempt = run_identity()
        arch = MACOS_SLICES[platform]
        label = slice_label(request, run, attempt)
        packages = {f"aw-macos-{run}-{attempt}-{arch}": SOURCE / f"bin/mihomo/mihomo-{arch}"}
    else:
        prefix, label = production_identity(request) if production else ("", f'Source {request["revision"]}')
        assets = json.loads(MANIFEST.read_text(encoding="utf-8"))
        if not valid_package_paths(assets, request, platform):
            raise PilotError("The verified packages did not match this platform.")
        packages = {prefix + Path(asset).name: SOURCE / asset for asset in assets}
    for name, path in packages.items():
        if not path.resolve().is_relative_to(SOURCE.resolve()) or not path.is_file() or not path.stat().st_size:
            raise PilotError("A required upload is missing.")
        existing = next((item for item in current if item["name"] == name), None)
        if existing:
            if not verified_asset(existing, label):
                raise PilotError("A draft attachment already exists with an incompatible origin or digest.")
            if not production and platform not in MACOS_SLICES:
                continue
        digest = package_digest(path)
        if existing:
            if existing["digest"] != digest or existing["size"] != path.stat().st_size:
                raise PilotError("A production attachment did not match the local package.")
            continue
        query = urlencode({"name": name, "label": label})
        uploaded = github_request(
            "uploads.github.com", token, f"/repos/{repository}/releases/{draft_id}/assets?{query}", package=path
        )
        if (uploaded["name"] != name or uploaded["state"] != "uploaded" or uploaded["size"] != path.stat().st_size
                or uploaded["digest"] != digest or uploaded["label"] != label):
            raise PilotError("The uploaded package did not pass integrity verification.")
    print(f"Verified {len(packages)} package(s) on the private draft.")


def publish():
    token = secret("DRAFT_CREDENTIAL")
    request = settings()
    if request["production"] is not True:
        raise PilotError("A production request is required to publish.")
    repository = request["destination"]
    private_repository(token, repository)
    draft = find_draft(token, request)
    if draft is None or not re.fullmatch(GIT_SHA, draft["target_commitish"]):
        raise PilotError("The production draft did not have a verified destination.")
    target = verify_destination_snapshot(token, repository, draft["target_commitish"])
    existing_tag = tag_commit(token, repository, request["tag"], missing_ok=True)
    if existing_tag is not None and existing_tag != target:
        raise PilotError("The destination tag does not match the verified private snapshot.")

    endpoint = f'/repos/{repository}/releases/{int(draft["id"])}'
    asset_endpoint = f"/repos/{repository}/releases/assets"
    release_target = {"tag_name": request["tag"], "target_commitish": target}
    expected = production_package_names(request)
    allowed = expected | optional_package_names(request)
    prefix, label = production_identity(request)
    body = draft["body"] or ""
    previous_marker = PRODUCTION_MANIFEST.search(body)
    previous = json.loads(previous_marker[1]) if previous_marker else {}
    previous_label = previous.get("label", "")
    previous_assets = previous.get("assets", {})
    source_label_prefix = f'Production source {request["revision"]} /'
    if previous_marker and (not re.fullmatch(PRODUCTION_LABEL, previous_label)
                            or not previous_label.startswith(source_label_prefix)):
        raise PilotError("The private draft contains an invalid production manifest.")

    approved = {}
    obsolete = []
    for asset in release_assets(token, endpoint):
        name, asset_label = asset["name"], asset["label"] or ""
        candidate = name.removeprefix(prefix)
        recorded = (name in allowed and verified_asset(asset, "")
                    and previous_assets.get(name) == asset_metadata(asset))
        if (candidate in allowed and verified_asset(asset, label)) or (recorded and previous_label == label):
            if candidate in approved:
                raise PilotError("A production package was staged more than once.")
            approved[candidate] = asset
            continue
        if recorded or (name in allowed and verified_asset(asset, f'Source {request["revision"]}')):
            obsolete.append(asset)
            continue
        stage = re.fullmatch(r"aw-production-([1-9]\d*)-([1-9]\d*)-(.+)", name)
        prior = re.fullmatch(PRODUCTION_LABEL, asset_label)
        if (prior and asset_label.startswith(source_label_prefix)
                and (name in allowed or (stage and stage[3] in allowed and
                     asset_label.endswith(f" / run {stage[1]} / attempt {stage[2]}")))):
            obsolete.append(asset)
            continue
        raise PilotError("The private draft contains an attachment with unknown provenance.")
    if not expected <= approved.keys():
        raise PilotError("All required packages must be verified in the same production attempt before publication.")

    for asset in obsolete:
        github_request("api.github.com", token, f'{asset_endpoint}/{int(asset["id"])}', method="DELETE")

    # Record the verified packages before clearing labels so interrupted publication can resume.
    metadata = {name: asset_metadata(asset) for name, asset in approved.items()}
    manifest = {"label": label, "assets": metadata}
    marker = f"<!-- production-build: {json.dumps(manifest, sort_keys=True)} -->"
    if previous_marker is None or previous_marker[0] != marker:
        if previous_marker is None:
            body = f"{body.rstrip()}\n\n{marker}"
        else:
            body = body[:previous_marker.start()] + marker + body[previous_marker.end():]
        saved = github_request("api.github.com", token, endpoint, method="PATCH",
                               data={**release_target, "body": body})
        if saved["draft"] is not True or saved["body"] != body:
            raise PilotError("The production manifest could not be saved to the private draft.")

    for name, asset in approved.items():
        if asset["name"] != name or asset["label"]:
            github_request(
                "api.github.com", token, f'{asset_endpoint}/{int(asset["id"])}',
                method="PATCH", data={"name": name, "label": ""},
            )
    final_draft = github_request("api.github.com", token, endpoint)
    if (final_draft["draft"] is not True or not matches_draft_tag(final_draft, request)
            or final_draft["target_commitish"] != target or final_draft["body"] != body):
        raise PilotError("The private draft changed before publication.")
    verify_release_assets(token, endpoint, metadata)
    published = github_request(
        "api.github.com", token, endpoint, method="PATCH",
        data={
            **release_target,
            "draft": False, "prerelease": False, "make_latest": "legacy",
            "body": f"{release_marker(request)}\n{marker}\n\n{request['notes']}\n\n"
                    "Verified Windows, macOS, Android, and iOS packages. "
                    "The Android APK uses the distribution certificate. The iOS IPA is for sideloading.",
        },
    )
    if published["draft"] is not False or published["tag_name"] != request["tag"]:
        raise PilotError("The release API did not confirm publication.")
    print("Published the verified artifacts to the private release repository.")


def main():
    parser = argparse.ArgumentParser()
    operations = {
        "initialize": initialize,
        "verify-source": verify_source,
        "prepare-draft": prepare_draft,
        "checkout": checkout,
        "analyze": analyze,
        "build": build,
        "upload": upload,
        "publish": publish,
    }
    parser.add_argument("operation", choices=operations)
    parser.add_argument("platform", choices=[*PACKAGE_COUNTS, *MACOS_SLICES], nargs="?")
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
