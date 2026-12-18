#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright The HeimdallOS Authors.
"""Mirror the siderolabs/overlays catalogue and render our own overlays.yaml.

The upstream catalogue image ``ghcr.io/siderolabs/overlays:<tag>`` is a single
tar layer holding ``overlays.yaml``, a flat list of ``name``/``image``/``digest``
entries. Our catalogue must live under our own owner and be tagged with the
HeimdallOS publication version, because talosctl reads
``ghcr.io/<owner>/overlays:<version.Tag>`` straight through.

Commands
--------
``discover``      list the release tags of the tracked upstream line
``sync``          mirror every image of one upstream catalogue, record the state
``render``        join the mirrored state with the custom overlays
``sync-catalog``  patch the catalog module's catalog.yaml with our digests

Only the standard library is used: the workflows run this script with the
runner's python3, which has no third party YAML parser, so the two files we
read are parsed by the small block-YAML reader below that understands exactly
the subset they use.
"""

from __future__ import annotations

import argparse
import http.client
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = REPO_ROOT / "heimdall" / "config.json"
DEFAULT_CUSTOM = REPO_ROOT / "heimdall" / "custom.json"
DEFAULT_STATE_DIR = REPO_ROOT / "heimdall" / "state"

RELEASE_TAG_RE = re.compile(r"^v\d+\.\d+\.\d+(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
IMAGE_RE = re.compile(
    r"^(?P<registry>[A-Za-z0-9.-]+\.[A-Za-z]{2,})"
    r"/(?P<repository>[A-Za-z0-9._/-]+?)"
    r"(?::(?P<tag>[A-Za-z0-9._-]+))?"
    r"(?:@(?P<digest>sha256:[0-9a-f]{64}))?$"
)
VERSION_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)(?:-(.+))?$")
OIDC_ISSUER = "https://token.actions.githubusercontent.com"


class MirrorError(Exception):
    """A failure the command line reports as ``error: ...`` and exits on."""


# --------------------------------------------------------------------------
# versions and references


def version_key(tag: str) -> tuple:
    """A sort key that orders tags the way semver does, prereleases first."""
    match = VERSION_RE.match(tag)
    if not match:
        raise MirrorError(f"{tag!r} is not a vMAJOR.MINOR.PATCH version")

    major, minor, patch, prerelease = match.groups()
    key: list = [int(major), int(minor), int(patch)]

    if prerelease is None:
        key.append(1)
    else:
        key.append(0)
        for part in prerelease.split("."):
            # numeric identifiers sort before alphanumeric ones, per semver
            key.append((0, int(part), "") if part.isdigit() else (1, 0, part))

    return tuple(key)


def release_tags(names: Iterable[str], exclude: re.Pattern[str]) -> list[str]:
    """The tags that name a release, dropping git describe dev tags."""
    kept = {name for name in names if RELEASE_TAG_RE.match(name) and not exclude.search(name)}

    return sorted(kept, key=version_key)


@dataclass(frozen=True)
class Image:
    """A parsed OCI image reference; ``repository`` excludes the registry."""

    registry: str
    repository: str
    tag: str | None = None
    digest: str | None = None

    @property
    def name(self) -> str:
        """The last path element, which is the repository name we mirror into."""
        return self.repository.rsplit("/", 1)[-1]

    def pinned(self, digest: str) -> str:
        return f"{self.registry}/{self.repository}@{digest}"


def parse_image(value: str) -> Image:
    match = IMAGE_RE.match(value)
    if not match:
        raise MirrorError(f"{value!r} is not a fully qualified OCI image reference")

    return Image(
        registry=match.group("registry"),
        repository=match.group("repository"),
        tag=match.group("tag"),
        digest=match.group("digest"),
    )


# --------------------------------------------------------------------------
# configuration and state


@dataclass(frozen=True)
class Config:
    upstream_repo: str
    upstream_branch: str
    source_registry: str
    source_owner: str
    target_registry: str
    target_owner: str
    catalogue_image: str
    catalogue_file: str
    exclude_tags_regex: str
    backfill_tags: dict[str, str] = field(default_factory=dict)

    @property
    def source_catalogue(self) -> str:
        return f"{self.source_registry}/{self.source_owner}/{self.catalogue_image}"

    @property
    def target_catalogue(self) -> str:
        return f"{self.target_registry}/{self.target_owner}/{self.catalogue_image}"

    def excluded(self) -> re.Pattern[str]:
        return re.compile(self.exclude_tags_regex)


def load_config(path: Path = DEFAULT_CONFIG) -> Config:
    try:
        data = json.loads(Path(path).read_text())
    except FileNotFoundError as error:
        raise MirrorError(f"no configuration at {path}") from error
    except json.JSONDecodeError as error:
        raise MirrorError(f"{path} is not valid JSON: {error}") from error

    known = {
        "upstream_repo",
        "upstream_branch",
        "source_registry",
        "source_owner",
        "target_registry",
        "target_owner",
        "catalogue_image",
        "catalogue_file",
        "exclude_tags_regex",
        "backfill_tags",
    }
    data.pop("$comment", None)
    unknown = set(data) - known
    if unknown:
        raise MirrorError(f"{path} has unknown keys: {sorted(unknown)}")

    missing = [key for key in known - {"backfill_tags"} if key not in data]
    if missing:
        raise MirrorError(f"{path} is missing keys: {missing}")

    backfill = data.get("backfill_tags", {})
    for publish_tag, upstream_tag in backfill.items():
        if not RELEASE_TAG_RE.match(publish_tag):
            raise MirrorError(f"backfill_tags key {publish_tag!r} is not a version, such as v1.15.0-heimdall.1")
        if not RELEASE_TAG_RE.match(upstream_tag):
            raise MirrorError(f"backfill_tags value {upstream_tag!r} is not an upstream release tag")

    return Config(backfill_tags=dict(backfill), **{key: data[key] for key in known - {"backfill_tags"}})


def read_states(state_dir: Path) -> list[dict]:
    """Every recorded state, indexed by the upstream tag it mirrors."""
    states = []
    for path in sorted(Path(state_dir).glob("*.json")):
        try:
            state = json.loads(path.read_text())
        except json.JSONDecodeError as error:
            raise MirrorError(f"{path} is not valid JSON: {error}") from error
        state.setdefault("upstream_tag", path.stem)
        states.append(state)

    return states


def state_path(state_dir: Path, upstream_tag: str) -> Path:
    return Path(state_dir) / f"{upstream_tag}.json"


# --------------------------------------------------------------------------
# the flat overlays.yaml the upstream catalogue ships


def unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]

    return value


def parse_overlays(text: str) -> list[dict[str, str]]:
    """Parse the ``overlays:`` list of an overlays.yaml.

    The upstream file is a list of mappings of plain scalars, so this reader
    only has to handle that: a top level ``overlays:`` key, then ``- key:
    value`` items with ``key: value`` continuation lines.
    """
    entries: list[dict[str, str]] = []
    in_overlays = False
    current: dict[str, str] | None = None

    for raw in text.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        if not line[0].isspace():
            key, separator, value = stripped.partition(":")
            if key != "overlays" or not separator:
                raise MirrorError(f"unexpected top level key in overlays.yaml: {raw!r}")
            in_overlays = True
            if value.strip():
                if value.strip() != "[]":
                    raise MirrorError(f"overlays.yaml uses an unsupported flow value: {raw!r}")
                in_overlays = False
            continue

        if not in_overlays:
            continue

        if stripped.startswith("- "):
            current = {}
            entries.append(current)
            stripped = stripped[2:].strip()
        elif current is None:
            raise MirrorError(f"overlays.yaml has a field outside an overlay entry: {raw!r}")

        key, separator, value = stripped.partition(":")
        if not separator:
            raise MirrorError(f"overlays.yaml has an unparsable line: {raw!r}")
        current[key.strip()] = unquote(value.strip())

    return entries


def emit_overlays(entries: Sequence[dict[str, str]]) -> str:
    lines = ["# generated by heimdall/mirror.py from the pinned state, do not edit", "overlays:"]
    for entry in entries:
        lines.append(f"  - name: {entry['name']}")
        lines.append(f"    image: {entry['image']}")
        lines.append(f"    digest: {entry['digest']}")

    return "\n".join(lines) + "\n"


def extract_catalogue(blob: bytes, name: str) -> bytes:
    """Read ``name`` from the root of the catalogue image's tar layer."""
    with tarfile.open(fileobj=io.BytesIO(blob)) as archive:
        for member in archive.getmembers():
            if member.name.removeprefix("./") == name:
                handle = archive.extractfile(member)
                if handle is None:
                    raise MirrorError(f"{name} is not a regular file in the catalogue image")

                return handle.read()

    raise MirrorError(f"the catalogue image has no {name} at its root")


# --------------------------------------------------------------------------
# the registry


class Registry:
    """The slice of a registry a sync needs, so the tests can fake it."""

    dry_run = False

    def export(self, ref: str) -> bytes:
        raise NotImplementedError

    def digest(self, ref: str) -> str | None:
        raise NotImplementedError

    def copy(self, source: str, target: str) -> None:
        raise NotImplementedError

    def signed(self, ref: str) -> bool:
        raise NotImplementedError

    def sign(self, ref: str) -> None:
        raise NotImplementedError


class ShellRegistry(Registry):
    """crane and cosign in a subprocess, exactly as the workflows run them."""

    def __init__(
        self,
        dry_run: bool = False,
        log: Callable[[str], None] = print,
        identity_regexp: str | None = None,
    ):
        self.dry_run = dry_run
        self.log = log
        self.identity_regexp = identity_regexp

    def _run(self, args: Sequence[str], check: bool = True) -> subprocess.CompletedProcess:
        self.log("$ " + " ".join(args))
        result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if check and result.returncode != 0:
            detail = result.stderr.decode(errors="replace").strip()
            raise MirrorError(f"{args[0]} failed: {detail}")

        return result

    def export(self, ref: str) -> bytes:
        # `crane export <ref> -` streams the flattened image tar to stdout
        return self._run(["crane", "export", ref, "-"]).stdout

    def digest(self, ref: str) -> str | None:
        result = self._run(["crane", "digest", ref], check=False)
        if result.returncode != 0:
            return None

        return result.stdout.decode().strip()

    def copy(self, source: str, target: str) -> None:
        if self.dry_run:
            self.log(f"[dry-run] would copy {source} to {target}")

            return
        # no --platform: the whole index has to be copied, not one architecture
        self._run(["crane", "copy", source, target])

    def signed(self, ref: str) -> bool:
        """Whether one of our workflows already signed this digest."""
        if not self.identity_regexp:
            return False
        result = self._run(
            [
                "cosign",
                "verify",
                "--certificate-oidc-issuer",
                OIDC_ISSUER,
                "--certificate-identity-regexp",
                self.identity_regexp,
                ref,
            ],
            check=False,
        )

        return result.returncode == 0

    def sign(self, ref: str) -> None:
        if self.dry_run:
            self.log(f"[dry-run] would sign {ref}")

            return
        self._run(["cosign", "sign", "--yes", ref])


# --------------------------------------------------------------------------
# sync


def mirror_entries(
    entries: Sequence[dict[str, str]],
    config: Config,
    registry: Registry,
    log: Callable[[str], None] = print,
) -> list[dict[str, str]]:
    """Rewrite every overlay onto our own registry, copying each image once."""
    targets: dict[tuple[str, str], str] = {}
    owners: dict[str, str] = {}
    rewritten = []

    for entry in entries:
        name = (entry.get("name") or "").strip()
        image = (entry.get("image") or "").strip()
        digest = (entry.get("digest") or "").strip()

        if not name:
            raise MirrorError("an overlay entry has no name")
        if not DIGEST_RE.match(digest):
            raise MirrorError(f"overlay {name!r} is not pinned by digest: {digest!r}")

        source = parse_image(image)
        if source.digest:
            raise MirrorError(f"overlay {name!r} has a digest in its image: {image!r}")
        if not source.tag:
            raise MirrorError(f"overlay {name!r} has no tag in its image: {image!r}")

        target = f"{config.target_registry}/{config.target_owner}/{source.name}:{source.tag}"
        previous = owners.setdefault(source.name, image)
        if previous != image:
            raise MirrorError(f"{source.name} comes from both {previous} and {image}")

        targets.setdefault((image, digest), target)
        rewritten.append({"name": name, "image": target, "digest": digest, "source_image": image})

    for (image, digest), target in targets.items():
        mirror_image(registry, parse_image(image).pinned(digest), target, digest, log)

    return rewritten


def mirror_image(
    registry: Registry,
    pinned: str,
    target: str,
    digest: str,
    log: Callable[[str], None] = print,
) -> None:
    source_digest = registry.digest(pinned)
    if source_digest is None:
        raise MirrorError(f"the source image is gone: {pinned}")
    if source_digest != digest:
        raise MirrorError(f"{pinned} resolves to {source_digest}, not to the pinned digest")

    existing = registry.digest(target)
    if existing == digest:
        log(f"already mirrored: {target}")
        sign_if_needed(registry, f"{target}@{digest}", log)

        return
    if existing is not None:
        raise MirrorError(f"{target} already exists with digest {existing}; the tag moved upstream")
    if registry.dry_run:
        log(f"[dry-run] would copy {pinned} to {target} and sign it")

        return

    registry.copy(pinned, target)

    copied = registry.digest(target)
    if copied != digest:
        raise MirrorError(f"{target} resolved to {copied} after the copy, expected {digest}")

    sign_if_needed(registry, f"{target}@{digest}", log)
    log(f"mirrored: {target}")


def sign_if_needed(
    registry: Registry,
    pinned: str,
    log: Callable[[str], None] = print,
) -> None:
    """Sign the mirrored digest unless one of our workflows already did."""
    if registry.dry_run:
        log(f"[dry-run] would sign {pinned} unless it is signed already")

        return
    if registry.signed(pinned):
        log(f"already signed: {pinned}")

        return

    registry.sign(pinned)


def sync(
    config: Config,
    registry: Registry,
    *,
    upstream_tag: str,
    state_dir: Path = DEFAULT_STATE_DIR,
    log: Callable[[str], None] = print,
) -> dict:
    """Mirror one upstream catalogue and record the state it produced."""
    catalogue = f"{config.source_catalogue}:{upstream_tag}"
    log(f"exporting {catalogue}")
    raw = extract_catalogue(registry.export(catalogue), config.catalogue_file)
    entries = parse_overlays(raw.decode())
    if not entries:
        raise MirrorError(f"{catalogue} has no overlays")

    state = {
        "upstream_tag": upstream_tag,
        "upstream_catalogue": catalogue,
        "target_catalogue": config.target_catalogue,
        "overlays": mirror_entries(entries, config, registry, log),
    }

    path = state_path(state_dir, upstream_tag)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2) + "\n")
    log(f"state: {path}")

    return state


# --------------------------------------------------------------------------
# discovery


def github_get(url: str, token: str | None, attempts: int = 3) -> dict:
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "heimdall-mirror"},
    )
    if token:
        request.add_header("Authorization", f"Bearer {token}")

    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            # 5xx is GitHub having a bad day; anything else is our request
            if error.code >= 500 and attempt < attempts - 1:
                time.sleep(2 * (attempt + 1))
                continue
            raise MirrorError(f"GitHub API {url} returned {error.code}") from error
        except (urllib.error.URLError, http.client.HTTPException) as error:
            if attempt < attempts - 1:
                time.sleep(2 * (attempt + 1))
                continue
            raise MirrorError(f"GitHub API {url} is unreachable: {error}") from error

    raise MirrorError(f"GitHub API {url} kept failing")


def github_token() -> str | None:
    return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or None


def discover_tags(
    config: Config,
    token: str | None = None,
    get: Callable[[str, str | None], dict] = github_get,
) -> list[str]:
    """The release tags of the tracked line, oldest first.

    A dev tag is a ``git describe`` of a commit that is not a release, so a tag
    is a release when its commit is reachable from the tracked branch and its
    name has no describe suffix.
    """
    token = token if token is not None else github_token()
    base = f"https://api.github.com/repos/{config.upstream_repo}"
    branch = urllib.parse.quote(config.upstream_branch, safe="")
    head = get(f"{base}/branches/{branch}", token)["commit"]["sha"]

    tags: list[dict] = []
    page = 1
    while True:
        batch = get(f"{base}/tags?per_page=100&page={page}", token)
        tags.extend(batch)
        # the tags endpoint paginates; the refs one silently returns page one
        if len(batch) < 100:
            break
        page += 1

    commits = {tag["name"]: tag["commit"]["sha"] for tag in tags}

    # a release-X.Y branch only carries X.Y tags; earlier lines are ancestors
    # of it, so one compare per tag of every line would be a waste
    line = re.match(r"^release-(\d+)\.(\d+)$", config.upstream_branch)
    prefix = f"v{line.group(1)}.{line.group(2)}." if line else ""
    commits = {name: sha for name, sha in commits.items() if name.startswith(prefix)}

    releases = []
    for name in release_tags(commits, config.excluded()):
        if commits[name] == head:
            releases.append(name)
            continue
        compare = get(f"{base}/compare/{branch}...{name}", token)
        if compare.get("status") in ("behind", "identical"):
            releases.append(name)

    return releases


# --------------------------------------------------------------------------
# render


def load_custom(path: Path = DEFAULT_CUSTOM) -> list[dict[str, str]]:
    try:
        data = json.loads(Path(path).read_text())
    except FileNotFoundError as error:
        raise MirrorError(f"no custom overlays at {path}") from error
    except json.JSONDecodeError as error:
        raise MirrorError(f"{path} is not valid JSON: {error}") from error

    entries = data.get("overlays")
    if not isinstance(entries, list):
        raise MirrorError(f"{path} has no overlays list")

    return entries


def parse_required_refs(text: str) -> list[str]:
    """``<ref>@sha256:<hex>`` lines, as imager recipe catalog --format refs prints."""
    refs = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        image = parse_image(stripped)
        if not image.digest:
            raise MirrorError(f"required ref {stripped!r} is not pinned by digest")
        refs.append(f"{image.registry}/{image.repository}@{image.digest}")

    return refs


def missing_required_refs(
    entries: Sequence[dict[str, str]],
    required: Sequence[str],
    note: Callable[[str], None] = lambda message: print(message, file=sys.stderr),
) -> list[str]:
    """The required refs the catalogue does not serve.

    A ref is matched by its digest alone: the digest is what the puller
    verifies, and a catalogue we rewrote to our own owner serves the same one.
    A publisher that differs is worth a note, a digest we do not serve is a
    failure.
    """
    served: dict[str, set[str]] = {}
    for entry in entries:
        image = parse_image(entry["image"])
        served.setdefault(entry["digest"], set()).add(f"{image.registry}/{image.repository}")

    missing = []
    for ref in required:
        image = parse_image(ref)
        matches = served.get(image.digest) if image.digest else None
        if not matches:
            missing.append(ref)
            continue
        publisher = f"{image.registry}/{image.repository}"
        if publisher not in matches:
            note(f"note: {publisher}@{image.digest} is served from {sorted(matches)[0]}")

    return missing


def validate_entries(entries: Sequence[dict[str, str]]) -> None:
    names: set[str] = set()
    for entry in entries:
        name = (entry.get("name") or "").strip()
        image = (entry.get("image") or "").strip()
        digest = (entry.get("digest") or "").strip()

        if not name:
            raise MirrorError("an overlay entry has no name")
        if name in names:
            raise MirrorError(f"overlay {name!r} is listed twice")
        names.add(name)

        if "@" in image:
            raise MirrorError(f"overlay {name!r} has a digest in its image: {image!r}")
        reference = parse_image(image)
        if not reference.tag:
            raise MirrorError(f"overlay {name!r} has no tag in its image: {image!r}")
        if not DIGEST_RE.match(digest):
            raise MirrorError(f"overlay {name!r} is not pinned by digest: {digest!r}")


def render(
    state: dict,
    custom: Sequence[dict[str, str]],
    required: Sequence[str] = (),
) -> str:
    entries = [dict(entry) for entry in state["overlays"]]
    entries.extend(dict(entry) for entry in custom)
    validate_entries(entries)

    missing = missing_required_refs(entries, required)
    if missing:
        raise MirrorError(f"the catalogue does not serve these required refs: {missing}")

    return emit_overlays(entries)


# --------------------------------------------------------------------------
# catalog.yaml


def sync_catalog_text(text: str, entries: Sequence[dict[str, str]], version: str) -> tuple[str, list[str]]:
    """Point the catalog's existing overlay names at our mirrors.

    The catalog is hand maintained and commented, so this is a line edit, not a
    re-emission: a released range keeps its text and gains ``until``, and the
    new range is appended after it.
    """
    lines = text.split("\n")

    section = None
    for number, line in enumerate(lines):
        if line.rstrip() == "overlays:":
            section = number
            break
        if line.startswith("overlays:"):
            # `overlays: []` lists no name, and only listed names are updated
            return text, []
    if section is None:
        raise MirrorError("catalog.yaml has no top level overlays: section")

    end = len(lines)
    for number in range(section + 1, len(lines)):
        if lines[number] and not lines[number][0].isspace():
            end = number
            break

    blocks: list[tuple[str, int, int]] = []
    entry_indent = None
    for number in range(section + 1, end):
        match = re.match(r"^(\s*)-\s+name:\s*(\S+)\s*$", lines[number])
        if not match:
            continue
        if entry_indent is None:
            entry_indent = len(match.group(1))
        if len(match.group(1)) != entry_indent:
            continue
        if blocks:
            blocks[-1] = (blocks[-1][0], blocks[-1][1], number)
        blocks.append((match.group(2), number, end))

    wanted = {entry["name"]: entry for entry in entries}
    changed: list[str] = []

    # last entry first, so the line numbers of the entries still to edit hold
    for name, start, stop in reversed(blocks):
        entry = wanted.get(name)
        if entry is None:
            continue

        images_line = None
        images_indent = 0
        for number in range(start, stop):
            match = re.match(r"^(\s*)images:\s*$", lines[number])
            if match:
                images_line = number
                images_indent = len(match.group(1))
                break
        if images_line is None:
            raise MirrorError(f"overlay {name!r} in catalog.yaml has no images list")

        items: list[tuple[int, int]] = []
        item_indent = None
        for number in range(images_line + 1, stop):
            match = re.match(r"^(\s*)-\s+\S", lines[number])
            if not match:
                continue
            if item_indent is None:
                item_indent = len(match.group(1))
            if len(match.group(1)) != item_indent:
                continue
            if items:
                items[-1] = (items[-1][0], number)
            items.append((number, stop))
        if not items:
            raise MirrorError(f"overlay {name!r} in catalog.yaml has an empty images list")

        reference = f"{entry['image']}@{entry['digest']}"
        fields: dict[str, str] = {}
        for number in range(items[-1][0], items[-1][1]):
            match = re.match(r"^\s+(since|until|image):\s*(\S+)\s*$", lines[number])
            if match:
                fields[match.group(1)] = match.group(2)

        if fields.get("image") == reference:
            continue

        last = items[-1][0]
        last_end = items[-1][1]
        while last_end > last + 1 and not lines[last_end - 1].strip():
            last_end -= 1

        field_indent = " " * (item_indent + 2)
        item = [
            f"{' ' * item_indent}- since: {version}",
            f"{field_indent}image: {reference}",
        ]

        if "until" not in fields:
            insert = last + 1
            for number in range(last + 1, last_end):
                if re.match(r"^\s+since:", lines[number]):
                    insert = number + 1
                    break
            lines.insert(insert, f"{field_indent}until: {version}")
            last_end += 1

        lines[last_end:last_end] = item

        changed.append(name)

    return "\n".join(lines), list(reversed(changed))


# --------------------------------------------------------------------------
# command line


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mirror.py",
        description="Mirror the siderolabs/overlays catalogue under the target owner.",
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="catalogue configuration")
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR, help="recorded mirror state")
    commands = parser.add_subparsers(dest="command", required=True)

    discover = commands.add_parser("discover", help="list the release tags of the tracked line")
    discover.add_argument("--latest", action="store_true", help="print only the newest release tag")

    sync_command = commands.add_parser("sync", help="mirror one upstream catalogue")
    sync_command.add_argument("--upstream-tag", help="upstream catalogue tag, such as v1.15.0-beta.1")
    sync_command.add_argument("--backfill", action="store_true", help="sync every version in backfill_tags")
    sync_command.add_argument("--dry-run", action="store_true", help="read the registries, change nothing")

    render_command = commands.add_parser("render", help="write overlays.yaml from the mirrored state")
    render_command.add_argument("--upstream-tag", required=True, help="upstream catalogue tag to render")
    render_command.add_argument("--custom", type=Path, default=DEFAULT_CUSTOM, help="custom overlays")
    render_command.add_argument("--required-refs-file", type=Path, help="<ref>@sha256:<hex> lines that must appear")
    render_command.add_argument("--output", type=Path, help="output file, stdout by default")

    catalog = commands.add_parser("sync-catalog", help="patch catalog.yaml with the mirrored digests")
    catalog.add_argument("--catalog", type=Path, required=True, help="catalog.yaml to update in place")
    catalog.add_argument("--state", type=Path, required=True, help="state json whose overlays to publish")
    catalog.add_argument("--since", required=True, help="version the mirrored images cover from")
    catalog.add_argument("--output", type=Path, help="output file, the catalog itself by default")
    catalog.add_argument("--dry-run", action="store_true", help="report the names, write nothing")

    return parser


def command_discover(args: argparse.Namespace, config: Config) -> int:
    tags = discover_tags(config)
    if args.latest:
        if not tags:
            raise MirrorError(f"{config.upstream_repo} has no release tag on {config.upstream_branch}")
        print(tags[-1])

        return 0

    for tag in tags:
        print(tag)

    return 0


def signed_identity_regexp() -> str | None:
    """The workflow identities whose signature we accept, from the Actions environment."""
    repository = os.environ.get("GITHUB_REPOSITORY")
    if not repository:
        return None

    return f"https://github.com/{repository}/.github/workflows/heimdall-(mirror|publish-catalogue).yaml@.*"


def command_sync(args: argparse.Namespace, config: Config) -> int:
    registry = ShellRegistry(dry_run=args.dry_run, identity_regexp=signed_identity_regexp())

    if args.backfill:
        if args.upstream_tag:
            raise MirrorError("--backfill syncs the configured versions, do not pass --upstream-tag with it")
        for upstream in dict.fromkeys(config.backfill_tags.values()):
            sync(config, registry, upstream_tag=upstream, state_dir=args.state_dir)

        return 0

    if not args.upstream_tag:
        raise MirrorError("sync needs --upstream-tag or --backfill")

    sync(config, registry, upstream_tag=args.upstream_tag, state_dir=args.state_dir)

    return 0


def command_render(args: argparse.Namespace, config: Config) -> int:
    states = read_states(args.state_dir)
    matching = [state for state in states if state.get("upstream_tag") == args.upstream_tag]
    if not matching:
        raise MirrorError(f"no state for {args.upstream_tag} in {args.state_dir}")

    required = []
    if args.required_refs_file:
        required = parse_required_refs(Path(args.required_refs_file).read_text())

    text = render(matching[0], load_custom(args.custom), required)

    if args.output:
        Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        Path(args.output).write_text(text)
        print(f"wrote {args.output} ({len(parse_overlays(text))} overlays)")
    else:
        sys.stdout.write(text)

    return 0


def command_sync_catalog(args: argparse.Namespace, config: Config) -> int:
    state = json.loads(Path(args.state).read_text())
    original = Path(args.catalog).read_text()
    text, changed = sync_catalog_text(original, state["overlays"], args.since)

    if not changed:
        print(f"{args.catalog} already covers every overlay of {args.state}")

        return 0

    if args.dry_run:
        print(f"would update {', '.join(changed)}")

        return 0

    target = Path(args.output or args.catalog)
    target.write_text(text)
    print(f"updated {', '.join(changed)} in {target}")

    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        config = load_config(args.config)
        handlers = {
            "discover": command_discover,
            "sync": command_sync,
            "render": command_render,
            "sync-catalog": command_sync_catalog,
        }

        return handlers[args.command](args, config)
    except MirrorError as error:
        print(f"error: {error}", file=sys.stderr)

        return 1


if __name__ == "__main__":
    sys.exit(main())
