"""Validate the pinned rqlite version and select release tags for Docker."""

import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
from urllib.parse import urlencode


POLICY_PATH = ".github/rqlite-release-policy.json"
COMPONENT = r"(?:0|[1-9][0-9]*)"
MINOR = rf"{COMPONENT}\.{COMPONENT}"
VERSION = rf"{MINOR}\.{COMPONENT}"


def dockerfile_escape(lines):
    escape = "\\"
    seen = set()
    # BuildKit stops reading parser directives at the first non-directive line.
    for line in lines:
        directive = re.fullmatch(r"#\s*(syntax|escape)\s*=\s*(\S.*?)\s*", line.lstrip(), re.I)
        if not directive:
            break
        name, value = directive.groups()
        name = name.lower()
        if name in seen:
            raise ValueError(f"duplicate Dockerfile {name} directive")
        seen.add(name)
        if name == "escape":
            if value not in ("\\", "`"):
                raise ValueError(f"invalid Dockerfile escape character {value!r}")
            escape = value
    return escape


def dockerfile_version():
    lines = Path("Dockerfile").read_text(encoding="utf-8-sig").split("\n")
    escape = dockerfile_escape(lines)
    # BuildKit skips comment and blank lines, including within a continuation.
    dockerfile = "\n".join(line for line in lines if line.strip() and not line.lstrip().startswith("#"))
    token = re.escape(escape)
    dockerfile = re.sub(rf"(?<!{token}){token}[ \t]*\n", "", dockerfile)
    pins = []
    for line in dockerfile.split("\n"):
        instruction = re.fullmatch(r"(?i:ARG)[ \t\v\f\r]+(.+)", line.lstrip())
        if not instruction:
            break  # Only global ARG instructions can set the image in FROM.
        arguments = shlex.shlex(instruction[1], posix=True)
        arguments.whitespace_split = True
        arguments.commenters = ""
        arguments.escape = escape
        # BuildKit also recognizes Unicode whitespace between assignments.
        arguments.whitespace = "".join({char for char in instruction[1] if char.isspace()})
        for argument in arguments:
            name, _, value = argument.partition("=")
            if name == "RQLITE_VERSION":
                pins.append(value)
    if len(pins) != 1 or not re.fullmatch(VERSION, pins[0]):
        raise ValueError("Dockerfile must declare one canonical ARG RQLITE_VERSION=X.Y.Z before FROM")
    return pins[0]


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate release policy key {key!r}")
        result[key] = value
    return result


def release_policy():
    ref = urlencode({"ref": os.environ["DEFAULT_BRANCH"]})
    repository = os.environ["GITHUB_REPOSITORY"]
    raw = subprocess.check_output(
        ["gh", "api", f"repos/{repository}/contents/{POLICY_PATH}?{ref}",
         "-H", "Accept: application/vnd.github.raw"],
        encoding="utf-8",
    )
    policy = json.loads(raw, object_pairs_hook=unique_keys)
    if not isinstance(policy, dict) or set(policy) != {"latest_major", "alias_minors"}:
        raise ValueError("release policy must define latest_major and alias_minors")

    latest_major = policy["latest_major"]
    alias_minors = policy["alias_minors"]
    if not isinstance(alias_minors, dict) or not alias_minors:
        raise ValueError("alias_minors must map each supported major to a minor version")
    for major, minor in alias_minors.items():
        if (not isinstance(minor, str) or not re.fullmatch(MINOR, minor)
                or major != minor.split(".")[0]):
            raise ValueError(f"invalid release policy entry {major!r}: {minor!r}")
    if not isinstance(latest_major, str) or latest_major not in alias_minors:
        raise ValueError("latest_major must be listed in alias_minors")
    return latest_major, alias_minors


def main():
    pinned = dockerfile_version()
    minor_tag = ""
    major_tag = ""
    is_latest = False
    if os.environ["IS_RELEASE"] == "true":
        tag = os.environ["REF_NAME"]
        if not re.fullmatch(rf"v{VERSION}", tag):
            raise ValueError(f"invalid release tag {tag!r}; expected canonical vX.Y.Z")
        minor_tag = tag[1:].rsplit(".", 1)[0]
        if minor_tag != pinned.rsplit(".", 1)[0]:
            raise ValueError(f"tag {tag!r} is for rqlite {minor_tag}, but Dockerfile pins {pinned}")

        latest_major, alias_minors = release_policy()
        major = minor_tag.split(".")[0]
        if major not in alias_minors:
            raise ValueError(f"rqlite major {major} is missing from the release policy")
        if minor_tag == alias_minors[major]:
            major_tag = major
            is_latest = major == latest_major

    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print(f"rqlite_version={pinned}", file=output)
        print(f"minor_tag={minor_tag}", file=output)
        print(f"major_tag={major_tag}", file=output)
        print(f"is_latest={str(is_latest).lower()}", file=output)
    print(f"rqlite {pinned}, minor tag: {minor_tag}, major tag: {major_tag}, latest: {is_latest}")


if __name__ == "__main__":
    try:
        main()
    except (KeyError, OSError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(f"Determine release version: {error}")
