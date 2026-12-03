from __future__ import annotations

import json
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.package_vst3 import PackageError, package_vst3


def write_fake_pe64(path: Path) -> None:
    data = bytearray(512)
    data[:2] = b"MZ"
    struct.pack_into("<I", data, 0x3C, 0x80)
    data[0x80:0x84] = b"PE\0\0"
    struct.pack_into("<H", data, 0x84, 0x8664)
    path.write_bytes(data)


def make_bundle(
    root: Path,
    name: str = "Skell-Necromancer.vst3",
    cid: str = "0123456789ABCDEF0123456789ABCDEF",
) -> Path:
    bundle = root / name
    info = bundle / "Contents" / "Resources" / "moduleinfo.json"
    binary = bundle / "Contents" / "x86_64-win" / "Skell-Necromancer.vst3"
    info.parent.mkdir(parents=True)
    binary.parent.mkdir(parents=True)
    info.write_text(json.dumps({
        "Name": "Skell-Necromancer",
        "Version": "0.1.0",
        "Factory Info": {"Vendor": "Skell Audio", "URL": "", "E-Mail": ""},
        "Classes": [{"CID": cid, "Name": "Skell-Necromancer", "Category": "Audio Module Class"}],
    }), encoding="utf-8")
    write_fake_pe64(binary)
    (bundle / "Contents" / "Resources" / "readme.txt").write_text("bundle resource", encoding="utf-8")
    return bundle


class Vst3PackagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.build = self.root / "build"
        self.build.mkdir()
        self.output = self.root / "Skell-Necromancer-Windows-VST3.zip"
        self.source = self.root / "source"
        font_dir = self.source / "Assets" / "fonts"
        font_dir.mkdir(parents=True)
        (font_dir / "Montserrat-SemiBold.ttf").write_bytes(b"embedded-font-fixture")
        (font_dir / "OFL-Montserrat.txt").write_text(
            "SIL OPEN FONT LICENSE Version 1.1\\nfixture license text\\n",
            encoding="utf-8",
        )

    def package(self) -> dict:
        return package_vst3(self.build, self.output, self.source)

    def package_commercial(self) -> dict:
        return package_vst3(self.build, self.output, self.source, commercial_release=True)

    def set_factory_contact(self, url: str = "https://example.invalid", email: str = "support@example.invalid") -> None:
        info_path = self.build / "Skell-Necromancer.vst3" / "Contents" / "Resources" / "moduleinfo.json"
        payload = json.loads(info_path.read_text(encoding="utf-8"))
        factory = payload.setdefault("Factory Info", {})
        factory["URL"] = url
        factory["E-Mail"] = email
        info_path.write_text(json.dumps(payload), encoding="utf-8")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_packages_one_valid_x64_bundle_with_manifest_and_checksum(self) -> None:
        bundle = make_bundle(self.build)
        manifest = self.package()
        self.assertTrue(self.output.is_file())
        self.assertEqual(manifest["format"], "VST3")
        self.assertEqual(manifest["platform"], "windows-x64")
        self.assertEqual(manifest["architecture"], "AMD64")
        self.assertEqual(manifest["version"], "0.1.0")
        self.assertEqual(manifest["bundle_file_count"], 3)
        self.assertEqual(manifest["package_file_count"], 4)
        self.assertEqual(
            manifest["third_party_notices"],
            ["THIRD_PARTY_NOTICES/OFL-Montserrat.txt"],
        )
        self.assertEqual(len(manifest["classes"]), 1)
        self.assertEqual(
            self.output.with_suffix(".sha256").read_text(encoding="ascii").split()[0],
            manifest["archive_sha256"],
        )
        with zipfile.ZipFile(self.output) as archive:
            self.assertIsNone(archive.testzip())
            names = archive.namelist()
            bundle_entries = [name for name in names if name.startswith(bundle.name + "/")]
            notice_entries = [name for name in names if name.startswith("THIRD_PARTY_NOTICES/")]
            self.assertEqual(len(bundle_entries), manifest["bundle_file_count"])
            self.assertEqual(
                notice_entries,
                ["THIRD_PARTY_NOTICES/OFL-Montserrat.txt"],
            )
            self.assertEqual(set(names), set(bundle_entries) | set(notice_entries))
            self.assertIn(bundle.name + "/Contents/Resources/moduleinfo.json", bundle_entries)
            self.assertIn(
                "SIL OPEN FONT LICENSE Version 1.1",
                archive.read("THIRD_PARTY_NOTICES/OFL-Montserrat.txt").decode("utf-8"),
            )
            self.assertEqual(len(names), manifest["package_file_count"])


    def test_normalizes_juce_trailing_commas_in_package_only(self) -> None:
        bundle = make_bundle(self.build)
        info_path = bundle / "Contents" / "Resources" / "moduleinfo.json"
        original = info_path.read_text(encoding="utf-8")
        payload = json.loads(original)
        raw = json.dumps(payload, indent=2).replace(
            '"Category": "Audio Module Class"\n    }',
            '"Category": "Audio Module Class",\n    }',
        )
        raw_bytes = raw.replace("\\n", "\\r\\n").encode("utf-8")
        info_path.write_bytes(raw_bytes)
        original_hash = __import__("hashlib").sha256(raw_bytes).hexdigest()

        manifest = self.package()

        self.assertTrue(manifest["moduleinfo_normalized"])
        self.assertEqual(manifest["moduleinfo_original_sha256"], original_hash)
        self.assertNotEqual(manifest["moduleinfo_sha256"], original_hash)
        self.assertEqual(info_path.read_bytes(), raw_bytes)
        with zipfile.ZipFile(self.output) as archive:
            packaged_text = archive.read(
                bundle.name + "/Contents/Resources/moduleinfo.json"
            ).decode("utf-8")
            parsed = json.loads(packaged_text)
            self.assertEqual(parsed["Name"], "Skell-Necromancer")
            self.assertNotRegex(packaged_text, r",\s*[}\]]")

    def test_refuses_multiple_vst3_bundles_in_build_tree(self) -> None:
        make_bundle(self.build, "Skell-Necromancer.vst3")
        make_bundle(self.build, "Unexpected.vst3", "FEDCBA9876543210FEDCBA9876543210")
        with self.assertRaisesRegex(PackageError, "exactly one VST3 bundle"):
            self.package()

    def test_refuses_duplicate_class_ids(self) -> None:
        bundle = make_bundle(self.build)
        info = bundle / "Contents" / "Resources" / "moduleinfo.json"
        payload = json.loads(info.read_text(encoding="utf-8"))
        payload["Classes"].append(dict(payload["Classes"][0]))
        info.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaisesRegex(PackageError, "Duplicate VST3 class CID"):
            self.package()

    def test_refuses_non_amd64_binary(self) -> None:
        bundle = make_bundle(self.build)
        binary = bundle / "Contents" / "x86_64-win" / "Skell-Necromancer.vst3"
        data = bytearray(binary.read_bytes())
        struct.pack_into("<H", data, 0x84, 0x14C)
        binary.write_bytes(data)
        with self.assertRaisesRegex(PackageError, "Expected AMD64 PE machine"):
            self.package()

    def test_refuses_missing_moduleinfo(self) -> None:
        bundle = make_bundle(self.build)
        (bundle / "Contents" / "Resources" / "moduleinfo.json").unlink()
        with self.assertRaisesRegex(PackageError, "Missing VST3 moduleinfo"):
            self.package()

    def test_refuses_missing_binary(self) -> None:
        bundle = make_bundle(self.build)
        (bundle / "Contents" / "x86_64-win" / "Skell-Necromancer.vst3").unlink()
        with self.assertRaisesRegex(PackageError, "exactly one x86_64 Windows VST3 module"):
            self.package()

    def test_refuses_invalid_moduleinfo_json(self) -> None:
        bundle = make_bundle(self.build)
        (bundle / "Contents" / "Resources" / "moduleinfo.json").write_text("{", encoding="utf-8")
        with self.assertRaisesRegex(PackageError, "Invalid VST3 moduleinfo"):
            self.package()

    def test_refuses_existing_sidecar_before_creating_package(self) -> None:
        make_bundle(self.build)
        self.output.with_suffix(".manifest.json").write_text("keep", encoding="utf-8")
        with self.assertRaisesRegex(PackageError, "Refusing to overwrite an existing sidecar"):
            self.package()
        self.assertFalse(self.output.exists())

    def test_requires_font_license_when_font_is_embedded(self) -> None:
        make_bundle(self.build)
        (self.source / "Assets" / "fonts" / "OFL-Montserrat.txt").unlink()
        with self.assertRaisesRegex(PackageError, "Montserrat is bundled"):
            self.package()
        self.assertFalse(self.output.exists())

    def test_refuses_to_overwrite_existing_package(self) -> None:
        make_bundle(self.build)
        self.output.write_bytes(b"known-good package")
        with self.assertRaisesRegex(PackageError, "Refusing to overwrite"):
            self.package()
        self.assertEqual(self.output.read_bytes(), b"known-good package")


    def test_manifest_falls_back_to_event_sha_without_verified_checkout(self) -> None:
        make_bundle(self.build)
        # Model the legacy environment without an inherited CI_CHECKOUT_COMMIT.
        with patch.dict("os.environ", {
            "SOURCE_COMMIT": "source-head-sha",
            "GITHUB_SHA": "ci-merge-sha",
        }, clear=True):
            manifest = self.package()
        self.assertEqual(manifest["source_commit"], "source-head-sha")
        self.assertEqual(manifest["ci_checkout_commit"], "ci-merge-sha")


    def test_manifest_prefers_verified_checkout_over_github_event_sha(self) -> None:
        make_bundle(self.build)
        revision = "a" * 40
        with patch.dict("os.environ", {
            "SOURCE_COMMIT": revision,
            "CI_CHECKOUT_COMMIT": revision,
            "GITHUB_SHA": "b" * 40,
        }):
            manifest = self.package()
        self.assertEqual(manifest["source_commit"], revision)
        self.assertEqual(manifest["ci_checkout_commit"], revision)

    def test_preview_manifest_records_missing_commercial_contacts_without_blocking_private_package(self) -> None:
        make_bundle(self.build)
        manifest = self.package()
        self.assertFalse(manifest["commercial_release"])
        self.assertIsNone(manifest["license_file"])
        self.assertEqual(manifest["vendor_url"], "")
        self.assertEqual(manifest["support_email"], "")

    def test_commercial_release_requires_https_vendor_url(self) -> None:
        make_bundle(self.build)
        self.set_factory_contact(url="http://example.invalid")
        (self.source / "LICENSE").write_text("owner-approved test license", encoding="utf-8")
        with self.assertRaisesRegex(PackageError, "HTTPS Factory Info URL"):
            self.package_commercial()
        self.assertFalse(self.output.exists())

    def test_commercial_release_requires_support_email(self) -> None:
        make_bundle(self.build)
        self.set_factory_contact(email="")
        (self.source / "LICENSE").write_text("owner-approved test license", encoding="utf-8")
        with self.assertRaisesRegex(PackageError, "E-Mail support address"):
            self.package_commercial()
        self.assertFalse(self.output.exists())

    def test_commercial_release_requires_owner_approved_license(self) -> None:
        make_bundle(self.build)
        self.set_factory_contact()
        with self.assertRaisesRegex(PackageError, "owner-approved root LICENSE or COPYING"):
            self.package_commercial()
        self.assertFalse(self.output.exists())

    def test_commercial_release_includes_owner_license_and_records_contacts(self) -> None:
        make_bundle(self.build)
        self.set_factory_contact()
        license_text = "Skell product license terms — test fixture only."
        (self.source / "LICENSE").write_text(license_text, encoding="utf-8")

        manifest = self.package_commercial()

        self.assertTrue(manifest["commercial_release"])
        self.assertEqual(manifest["license_file"], "LICENSE")
        self.assertEqual(manifest["vendor_url"], "https://example.invalid")
        self.assertEqual(manifest["support_email"], "support@example.invalid")
        with zipfile.ZipFile(self.output) as archive:
            self.assertIn("LICENSE", archive.namelist())
            self.assertEqual(archive.read("LICENSE").decode("utf-8"), license_text)
            self.assertIsNone(archive.testzip())


class WindowsReleaseWorkflowTests(unittest.TestCase):
    workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/build.yml").read_text(encoding="utf-8")

    def test_package_and_installer_changes_trigger_validation(self) -> None:
        before_jobs = self.workflow.split("\njobs:", 1)[0]
        for path in ("tools/package_vst3.py", "scripts/**", "docs/WINDOWS-VST3-INSTALL.md"):
            self.assertEqual(before_jobs.count(f"- '{path}'"), 2, path)

    def test_checkout_matches_reviewed_revision_before_build(self) -> None:
        self.assertIn("ref: ${{ env.SOURCE_COMMIT }}", self.workflow)
        self.assertIn("persist-credentials: false", self.workflow)
        verify = self.workflow.split("name: Verify exact source revision", 1)[1].split(
            "      - uses: actions/setup-python", 1
        )[0]
        self.assertIn("git rev-parse HEAD", verify)
        self.assertIn("$checkout -cne $env:SOURCE_COMMIT", verify)
        self.assertIn("CI_CHECKOUT_COMMIT=$checkout", verify)
        self.assertIn("$baseManifest.ci_checkout_commit -ne $env:CI_CHECKOUT_COMMIT", self.workflow)

    def test_both_product_uploads_wait_for_installer_and_are_private_only(self) -> None:
        installer_gate = self.workflow.index("name: Verify real preview package with no filesystem changes")
        uploads = self.workflow.split("\n      - name: ")
        product_uploads = [block for block in uploads[1:] if
                           "name: Skell-Necromancer-Windows-VST3" in block or
                           "name: Skell-Necromancer-Private-Preview" in block]
        self.assertEqual(len(product_uploads), 2)
        for block in product_uploads:
            self.assertGreater(self.workflow.index(block), installer_gate)
            self.assertIn("uses: actions/upload-artifact@v4", block)
            self.assertIn("if: github.repository_visibility == 'private'", block)


if __name__ == "__main__":
    unittest.main(verbosity=2)
