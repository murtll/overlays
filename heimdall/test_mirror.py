#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright The HeimdallOS Authors.
"""Tests for heimdall/mirror.py; run with ``python3 -m unittest discover -s heimdall``."""

import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path

import mirror

ROCKCHIP = "ghcr.io/siderolabs/sbc-rockchip:v0.3.1"
RASPBERRYPI = "ghcr.io/siderolabs/sbc-raspberrypi:v0.3.1"
DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64
DIGEST_C = "sha256:" + "c" * 64

UPSTREAM = [
    {"name": "rock5b", "image": ROCKCHIP, "digest": DIGEST_A},
    {"name": "rockpi4", "image": ROCKCHIP, "digest": DIGEST_A},
    {"name": "rpi_5", "image": RASPBERRYPI, "digest": DIGEST_B},
]

CATALOGUE = """\
# SPDX-License-Identifier: Apache-2.0
# Copyright The HeimdallOS Authors.
#
# Never change an entry that covers a released version.
extensions:
  - name: iscsi-tools
    description: iSCSI initiator daemon and tools.
    images:
      - since: v1.15.0-0
        image: ghcr.io/siderolabs/iscsi-tools:v0.2.0@sha256:%s
overlays:
  - name: rpi_generic
    description: Raspberry Pi 4 and earlier boards.
    arch: arm64
    images:
      - since: v1.15.0-0
        image: ghcr.io/siderolabs/sbc-raspberrypi:v0.3.0@sha256:%s
  - name: rpi_5
    description: Raspberry Pi 5.
    arch: arm64
    images:
      - since: v1.15.0-0
        image: ghcr.io/siderolabs/sbc-raspberrypi:v0.3.0@sha256:%s
""" % ("c" * 64, DIGEST_C.replace("sha256:", ""), DIGEST_C.replace("sha256:", ""))


def config(**overrides) -> mirror.Config:
    values = {
        "upstream_repo": "siderolabs/overlays",
        "upstream_branch": "release-1.15",
        "source_registry": "ghcr.io",
        "source_owner": "siderolabs",
        "target_registry": "ghcr.io",
        "target_owner": "murtll",
        "catalogue_image": "overlays",
        "catalogue_file": "overlays.yaml",
        "exclude_tags_regex": "-[0-9]+-g[0-9a-f]{7,40}$",
        "backfill_tags": {"v1.15.0-heimdall.1": "v1.15.0-beta.1"},
    }
    values.update(overrides)

    return mirror.Config(**values)


def registry_digests() -> dict:
    return {
        f"ghcr.io/siderolabs/sbc-rockchip@{DIGEST_A}": DIGEST_A,
        f"ghcr.io/siderolabs/sbc-raspberrypi@{DIGEST_B}": DIGEST_B,
    }


def catalogue_tar(text: str, name: str = "overlays.yaml") -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        payload = text.encode()
        info = tarfile.TarInfo(name)
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))

    return buffer.getvalue()


class FakeRegistry(mirror.Registry):
    """A registry holding one catalogue and the digests it resolves."""

    def __init__(
        self,
        catalogue: bytes = None,
        digests: dict = None,
        dry_run: bool = False,
        signatures: set = None,
    ):
        self.catalogue = catalogue if catalogue is not None else catalogue_tar(mirror.emit_overlays(UPSTREAM))
        self.digests = dict(digests if digests is not None else {
            f"ghcr.io/siderolabs/sbc-rockchip@{DIGEST_A}": DIGEST_A,
            f"ghcr.io/siderolabs/sbc-raspberrypi@{DIGEST_B}": DIGEST_B,
        })
        self.dry_run = dry_run
        self.exports = []
        self.copies = []
        self.signatures = []
        self.signed_refs = set(signatures or ())

    def export(self, ref):
        self.exports.append(ref)

        return self.catalogue

    def digest(self, ref):
        return self.digests.get(ref)

    def copy(self, source, target):
        self.copies.append((source, target))
        self.digests[target] = self.digests[source]

    def signed(self, ref):
        return ref in self.signed_refs

    def sign(self, ref):
        self.signatures.append(ref)
        self.signed_refs.add(ref)


class ReleaseTagTest(unittest.TestCase):
    def test_dev_tags_are_dropped_and_releases_sort_by_version(self):
        names = [
            "v1.15.0-beta.1",
            "v1.15.0-beta.1-3-gabc1234",
            "v1.15.0-beta.2",
            "v1.15.0",
            "v1.14.0",
            "v1.16.0-alpha.1",
            "not-a-tag",
        ]

        self.assertEqual(
            mirror.release_tags(names, config().excluded()),
            ["v1.14.0", "v1.15.0-beta.1", "v1.15.0-beta.2", "v1.15.0", "v1.16.0-alpha.1"],
        )

    def test_prereleases_sort_before_their_release(self):
        tags = ["v1.15.0", "v1.15.0-0", "v1.15.0-beta.10", "v1.15.0-beta.2", "v1.15.0-alpha"]

        self.assertEqual(
            mirror.release_tags(tags, config().excluded()),
            ["v1.15.0-0", "v1.15.0-alpha", "v1.15.0-beta.2", "v1.15.0-beta.10", "v1.15.0"],
        )


class DiscoverTest(unittest.TestCase):
    def test_only_tags_reachable_from_the_tracked_branch_are_releases(self):
        head = "1111"
        calls = []

        def get(url, token):
            calls.append(url)
            if "/branches/" in url:
                return {"commit": {"sha": head}}
            if "/tags?" in url:
                return [
                    {"name": "v1.15.0", "commit": {"sha": head}},
                    {"name": "v1.15.0-beta.1", "commit": {"sha": "2222"}},
                    # an older line, never compared because the branch is 1.15
                    {"name": "v1.14.0", "commit": {"sha": "3333"}},
                    {"name": "v1.15.0-beta.1-3-gabc1234", "commit": {"sha": "4444"}},
                ]
            if "compare/" in url:
                contained = {"v1.15.0-beta.1": "behind"}

                return {"status": contained[url.rsplit("...", 1)[-1]]}
            raise AssertionError(f"unexpected request {url}")

        self.assertEqual(mirror.discover_tags(config(), get=get), ["v1.15.0-beta.1", "v1.15.0"])


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.state_dir = Path(self.directory.name)

    def sync(self, registry):
        return mirror.sync(
            config(),
            registry,
            upstream_tag="v1.15.0-beta.1",
            state_dir=self.state_dir,
            log=lambda line: None,
        )

    def test_each_unique_image_is_copied_once(self):
        registry = FakeRegistry()

        self.sync(registry)

        self.assertEqual(
            registry.copies,
            [
                (
                    f"ghcr.io/siderolabs/sbc-rockchip@{DIGEST_A}",
                    "ghcr.io/murtll/sbc-rockchip:v0.3.1",
                ),
                (
                    f"ghcr.io/siderolabs/sbc-raspberrypi@{DIGEST_B}",
                    "ghcr.io/murtll/sbc-raspberrypi:v0.3.1",
                ),
            ],
        )
        self.assertEqual(registry.exports, ["ghcr.io/siderolabs/overlays:v1.15.0-beta.1"])

    def test_mirrored_images_are_signed_by_digest(self):
        registry = FakeRegistry()

        self.sync(registry)

        self.assertEqual(
            registry.signatures,
            [
                f"ghcr.io/murtll/sbc-rockchip:v0.3.1@{DIGEST_A}",
                f"ghcr.io/murtll/sbc-raspberrypi:v0.3.1@{DIGEST_B}",
            ],
        )

    def test_state_keeps_the_digest_and_a_tag_only_image(self):
        state = self.sync(FakeRegistry())

        self.assertEqual(state["upstream_tag"], "v1.15.0-beta.1")
        self.assertEqual([entry["name"] for entry in state["overlays"]], ["rock5b", "rockpi4", "rpi_5"])
        for entry in state["overlays"]:
            self.assertNotIn("@", entry["image"])
            self.assertTrue(mirror.parse_image(entry["image"]).tag)
            self.assertRegex(entry["digest"], r"^sha256:[0-9a-f]{64}$")

        self.assertEqual(
            state["overlays"][0],
            {
                "name": "rock5b",
                "image": "ghcr.io/murtll/sbc-rockchip:v0.3.1",
                "digest": DIGEST_A,
                "source_image": ROCKCHIP,
            },
        )
        self.assertEqual(json.loads((self.state_dir / "v1.15.0-beta.1.json").read_text()), state)

    def test_a_second_run_copies_nothing(self):
        registry = FakeRegistry()
        self.sync(registry)
        registry.copies.clear()

        self.sync(registry)

        self.assertEqual(registry.copies, [])

    def test_an_image_one_of_our_workflows_signed_is_not_signed_again(self):
        signatures = {
            f"ghcr.io/murtll/sbc-rockchip:v0.3.1@{DIGEST_A}",
            f"ghcr.io/murtll/sbc-raspberrypi:v0.3.1@{DIGEST_B}",
        }
        registry = FakeRegistry(signatures=signatures)

        self.sync(registry)

        self.assertEqual(registry.signatures, [])

    def test_an_already_mirrored_image_that_is_unsigned_gets_signed(self):
        registry = FakeRegistry()
        self.sync(registry)
        registry.copies.clear()
        registry.signatures.clear()
        registry.signed_refs.clear()

        self.sync(registry)

        self.assertEqual(registry.copies, [])
        self.assertEqual(
            registry.signatures,
            [
                f"ghcr.io/murtll/sbc-rockchip:v0.3.1@{DIGEST_A}",
                f"ghcr.io/murtll/sbc-raspberrypi:v0.3.1@{DIGEST_B}",
            ],
        )

    def test_a_dry_run_touches_no_registry(self):
        registry = FakeRegistry(dry_run=True)

        self.sync(registry)

        self.assertEqual(registry.copies, [])
        self.assertEqual(registry.signatures, [])
        self.assertTrue((self.state_dir / "v1.15.0-beta.1.json").exists())

    def test_a_tag_that_moved_upstream_is_an_error(self):
        registry = FakeRegistry()
        registry.digests["ghcr.io/murtll/sbc-rockchip:v0.3.1"] = DIGEST_C

        with self.assertRaisesRegex(mirror.MirrorError, "the tag moved upstream"):
            self.sync(registry)

    def test_an_unpinned_overlay_is_an_error(self):
        entries = [{"name": "rock5b", "image": ROCKCHIP, "digest": ""}]

        with self.assertRaisesRegex(mirror.MirrorError, "not pinned by digest"):
            mirror.mirror_entries(entries, config(), FakeRegistry())

    def test_the_source_digest_is_checked(self):
        registry = FakeRegistry(digests={"ghcr.io/siderolabs/sbc-rockchip@" + DIGEST_A: DIGEST_C})

        with self.assertRaisesRegex(mirror.MirrorError, "not to the pinned digest"):
            self.sync(registry)


class ExtractCatalogueTest(unittest.TestCase):
    def test_a_dot_slash_entry_is_accepted(self):
        blob = catalogue_tar(mirror.emit_overlays(UPSTREAM), "./overlays.yaml")

        self.assertTrue(mirror.extract_catalogue(blob, "overlays.yaml").startswith(b"#"))

    def test_an_entry_below_the_root_is_not_the_catalogue(self):
        blob = catalogue_tar(mirror.emit_overlays(UPSTREAM), "catalogue/overlays.yaml")

        with self.assertRaisesRegex(mirror.MirrorError, "no overlays.yaml at its root"):
            mirror.extract_catalogue(blob, "overlays.yaml")


class RenderTest(unittest.TestCase):
    def setUp(self):
        self.state = {
            "overlays": [
                {"name": "rock5b", "image": "ghcr.io/murtll/sbc-rockchip:v0.3.1", "digest": DIGEST_A},
                {"name": "rpi_5", "image": "ghcr.io/murtll/sbc-raspberrypi:v0.3.1", "digest": DIGEST_B},
            ]
        }

    def test_the_rendered_catalogue_round_trips_without_a_digest_in_the_image(self):
        text = mirror.render(self.state, [])

        self.assertEqual(mirror.parse_overlays(text), self.state["overlays"])
        for line in text.splitlines():
            if line.strip().startswith("image:"):
                self.assertNotIn("@", line)

    def test_custom_overlays_are_appended(self):
        custom = [{"name": "odroid-m1", "image": "ghcr.io/murtll/sbc-rockchip:v0.3.1", "digest": DIGEST_A}]

        entries = mirror.parse_overlays(mirror.render(self.state, custom))

        self.assertEqual([entry["name"] for entry in entries], ["rock5b", "rpi_5", "odroid-m1"])

    def test_a_custom_overlay_may_not_shadow_a_mirrored_one(self):
        custom = [{"name": "rock5b", "image": "ghcr.io/murtll/sbc-rockchip:v0.2.0", "digest": DIGEST_C}]

        with self.assertRaisesRegex(mirror.MirrorError, "listed twice"):
            mirror.render(self.state, custom)

    def test_a_custom_overlay_needs_a_digest(self):
        custom = [{"name": "odroid-m1", "image": "ghcr.io/murtll/sbc-rockchip:v0.3.1", "digest": ""}]

        with self.assertRaisesRegex(mirror.MirrorError, "not pinned by digest"):
            mirror.render(self.state, custom)

    def test_required_refs_must_all_be_served(self):
        required = mirror.parse_required_refs(
            f"ghcr.io/murtll/sbc-rockchip@sha256:{'a' * 64}\n\n# a comment\n"
            f"ghcr.io/murtll/sbc-raspberrypi:v0.3.1@sha256:{'b' * 64}\n"
        )

        self.assertEqual(mirror.missing_required_refs(self.state["overlays"], required), [])
        self.assertIn("rpi_5", mirror.render(self.state, [], required))

    def test_an_upstream_owner_required_ref_is_served_by_our_mirror(self):
        notes = []
        required = mirror.parse_required_refs(f"ghcr.io/siderolabs/sbc-raspberrypi:v0.3.0@sha256:{'b' * 64}\n")

        missing = mirror.missing_required_refs(self.state["overlays"], required, note=notes.append)

        self.assertEqual(missing, [])
        self.assertEqual(
            notes,
            [f"note: ghcr.io/siderolabs/sbc-raspberrypi@sha256:{'b' * 64} is served from ghcr.io/murtll/sbc-raspberrypi"],
        )

    def test_a_required_ref_with_another_digest_is_missing(self):
        required = mirror.parse_required_refs(f"ghcr.io/siderolabs/sbc-raspberrypi:v0.3.0@sha256:{'d' * 64}\n")

        self.assertEqual(len(mirror.missing_required_refs(self.state["overlays"], required, note=lambda line: None)), 1)

    def test_a_required_ref_is_matched_by_its_digest(self):
        notes = []
        required = mirror.parse_required_refs(f"ghcr.io/siderolabs/sbc-allwinner:v0.2.0@sha256:{'b' * 64}\n")

        missing = mirror.missing_required_refs(self.state["overlays"], required, note=notes.append)

        self.assertEqual(missing, [])
        self.assertEqual(len(notes), 1)

    def test_a_missing_required_ref_fails_the_render(self):
        missing = f"ghcr.io/murtll/sbc-allwinner@sha256:{'d' * 64}"

        with self.assertRaises(mirror.MirrorError) as caught:
            mirror.render(self.state, [], [missing])

        self.assertIn(missing, str(caught.exception))

    def test_a_required_ref_must_be_pinned(self):
        with self.assertRaisesRegex(mirror.MirrorError, "not pinned by digest"):
            mirror.parse_required_refs("ghcr.io/murtll/sbc-rockchip:v0.3.1")


class SyncCatalogTest(unittest.TestCase):
    def setUp(self):
        self.entries = [
            {"name": "rpi_generic", "image": "ghcr.io/murtll/sbc-raspberrypi:v0.3.1", "digest": DIGEST_B},
            {"name": "rpi_5", "image": "ghcr.io/murtll/sbc-raspberrypi:v0.3.1", "digest": DIGEST_B},
            {"name": "bananapi_m64", "image": "ghcr.io/murtll/sbc-allwinner:v0.2.0", "digest": DIGEST_C},
        ]

    def test_only_names_already_in_the_catalog_are_updated(self):
        text, changed = mirror.sync_catalog_text(CATALOGUE, self.entries, "v1.15.0-heimdall.3")

        self.assertEqual(changed, ["rpi_generic", "rpi_5"])
        self.assertNotIn("bananapi_m64", text)

    def test_the_old_range_is_closed_and_the_new_one_appended(self):
        text, _ = mirror.sync_catalog_text(CATALOGUE, self.entries, "v1.15.0-heimdall.3")

        self.assertIn(
            "\n".join(
                [
                    "  - name: rpi_generic",
                    "    description: Raspberry Pi 4 and earlier boards.",
                    "    arch: arm64",
                    "    images:",
                    "      - since: v1.15.0-0",
                    "        until: v1.15.0-heimdall.3",
                    f"        image: ghcr.io/siderolabs/sbc-raspberrypi:v0.3.0@{DIGEST_C}",
                    "      - since: v1.15.0-heimdall.3",
                    f"        image: ghcr.io/murtll/sbc-raspberrypi:v0.3.1@{DIGEST_B}",
                ]
            ),
            text,
        )

    def test_the_extensions_section_is_untouched(self):
        text, _ = mirror.sync_catalog_text(CATALOGUE, self.entries, "v1.15.0-heimdall.3")

        self.assertTrue(text.startswith(CATALOGUE[: CATALOGUE.index("overlays:\n")]))
        self.assertIn("image: ghcr.io/siderolabs/iscsi-tools:v0.2.0@sha256:%s" % ("c" * 64), text)

    def test_a_second_run_changes_nothing(self):
        text, _ = mirror.sync_catalog_text(CATALOGUE, self.entries, "v1.15.0-heimdall.3")

        again, changed = mirror.sync_catalog_text(text, self.entries, "v1.15.0-heimdall.3")

        self.assertEqual(again, text)
        self.assertEqual(changed, [])

    def test_without_an_overlays_section_nothing_is_written(self):
        catalog = "extensions:\n  - name: iscsi-tools\n    images:\n      - since: v1.15.0-0\n"

        with self.assertRaisesRegex(mirror.MirrorError, "no top level overlays"):
            mirror.sync_catalog_text(catalog, self.entries, "v1.15.0-heimdall.3")

    def test_an_empty_overlays_list_is_left_alone(self):
        catalog = "overlays: []\n"

        self.assertEqual(mirror.sync_catalog_text(catalog, self.entries, "v1.15.0-heimdall.3"), (catalog, []))


class ConfigTest(unittest.TestCase):
    def test_the_shipped_configuration_loads(self):
        loaded = mirror.load_config(Path(mirror.DEFAULT_CONFIG))

        self.assertEqual(loaded.upstream_repo, "siderolabs/overlays")
        self.assertEqual(loaded.upstream_branch, "release-1.15")
        self.assertEqual(loaded.target_owner, "murtll")
        self.assertEqual(loaded.catalogue_image, "overlays")
        self.assertEqual(loaded.backfill_tags["v1.15.0-heimdall.2"], "v1.15.0-beta.1")
        self.assertEqual(loaded.backfill_tags["v1.15.0-edge.20261215"], "v1.15.0-beta.1")

    def test_the_exclude_regex_drops_describe_suffixes(self):
        excluded = mirror.load_config(Path(mirror.DEFAULT_CONFIG)).excluded()

        self.assertIsNone(excluded.search("v1.15.0-beta.1"))
        self.assertIsNotNone(excluded.search("v1.15.0-beta.1-3-g1234abc"))

    def test_an_unknown_key_is_an_error(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"upstream_repo": "siderolabs/overlays", "publish_tag": "x"}))

            with self.assertRaisesRegex(mirror.MirrorError, "unknown keys"):
                mirror.load_config(path)

    def test_the_shipped_custom_overlays_are_empty(self):
        self.assertEqual(mirror.load_custom(Path(mirror.DEFAULT_CUSTOM)), [])


if __name__ == "__main__":
    unittest.main()
