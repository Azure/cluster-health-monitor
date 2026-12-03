import copy
import json
import os
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from go_security_updates import apply_updates, plan_updates, version_key


def alert(number=1, version="1.2.3", manifest="go.mod"):
    return {
        "number": number,
        "dependency": {
            "manifest_path": manifest,
            "package": {"ecosystem": "go", "name": "example.com/module"},
        },
        "security_vulnerability": {
            "first_patched_version": {"identifier": version} if version else None,
        },
        "security_advisory": {"ghsa_id": "GHSA-test-test-test", "cve_id": "CVE-2026-1234"},
    }


class SecurityUpdatesTest(unittest.TestCase):
    def test_selects_highest_fix_for_each_module_and_manifest(self):
        updates, skipped = plan_updates([
            alert(1, "1.2.9"),
            alert(2, "v1.2.10"),
            alert(3, "1.2.3", "test/e2e/testdata/fake-device-plugin/go.mod"),
        ])
        self.assertEqual(updates[("go.mod", "example.com/module")], {
            "version": "v1.2.10", "alerts": [1, 2],
            "advisories": {"GHSA-test-test-test", "CVE-2026-1234"},
        })
        self.assertEqual(len(updates), 2)
        self.assertEqual(skipped, [])

    def test_reports_unfixed_and_unsupported_alerts(self):
        other = alert()
        other["dependency"]["package"]["ecosystem"] = "npm"
        updates, skipped = plan_updates([
            alert(version=None), alert(2, manifest="../go.mod"), other,
        ])
        self.assertEqual(updates, {})
        self.assertEqual(len(skipped), 2)
        self.assertIn("no patched version", skipped[0])
        self.assertIn("unsupported manifest", skipped[1])

    def test_orders_prereleases_pseudoversions_and_build_metadata(self):
        versions = [
            "v1.2.3-0.20250101000000-abcdefabcdef",
            "v1.2.3-alpha.2",
            "v1.2.3-alpha.10",
            "v1.2.3-rc.1",
            "v1.2.3",
            "v1.2.10",
        ]
        self.assertEqual(sorted(reversed(versions), key=version_key), versions)
        self.assertEqual(version_key("v2.0.0+incompatible"), version_key("v2.0.0"))
        with self.assertRaises(ValueError):
            version_key("latest")
        with self.assertRaises(ValueError):
            version_key("v1.2.3-01")

    @patch("go_security_updates.go")
    def test_does_not_downgrade_or_modify_replaced_modules(self, go):
        updates, _ = plan_updates([alert()])
        for current in [
            '{"Version": "v1.3.0"}',
            '{"Version": "v1.0.0", "Replace": {"Path": "../local"}}',
        ]:
            with self.subTest(current=current):
                go.reset_mock()
                go.side_effect = [current, "example.com/module\n", current]
                apply_updates(copy.deepcopy(updates), Path("/repo"))
                self.assertTrue(all(call.args[0] == "list" for call in go.call_args_list))

    @patch("go_security_updates.go")
    def test_updates_then_tidies_and_verifies(self, go):
        updates, _ = plan_updates([alert()])
        go.side_effect = [
            '{"Version": "v1.0.0"}', "", "", "example.com/module\n",
            '{"Version": "v1.2.3"}',
        ]
        apply_updates(updates, Path("/repo"))
        self.assertEqual(go.call_args_list[1].args, ("get", "example.com/module@v1.2.3"))
        self.assertEqual(go.call_args_list[2].args, ("mod", "tidy"))

    @patch("go_security_updates.go")
    def test_fails_if_resolution_undoes_a_fix(self, go):
        updates, _ = plan_updates([alert()])
        go.side_effect = [
            '{"Version": "v1.0.0"}', "", "", "example.com/module\n",
            '{"Version": "v1.0.0"}',
        ]
        with self.assertRaisesRegex(RuntimeError, "still below v1.2.3"):
            apply_updates(updates, Path("/repo"))

    @patch("go_security_updates.go")
    def test_propagates_module_graph_failures(self, go):
        updates, _ = plan_updates([alert()])
        failure = subprocess.CalledProcessError(1, ["go", "list", "-m", "all"])
        go.side_effect = ['{"Version": "v1.0.0"}', "", "", failure]
        with self.assertRaises(subprocess.CalledProcessError) as raised:
            apply_updates(updates, Path("/repo"))
        self.assertIs(raised.exception, failure)

    def test_real_go_accepts_removal_of_an_alerted_transitive_dependency(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            proxy = root / "proxy"
            for name in ("example.com/module", "example.com/transitive"):
                versions = proxy / name / "@v"
                versions.mkdir(parents=True)
                for version in ("v1.0.0", "v1.2.3"):
                    module = f"module {name}\n\ngo 1.20\n"
                    source = "package dependency\n"
                    if name == "example.com/module" and version == "v1.0.0":
                        module += "\nrequire example.com/transitive v1.0.0\n"
                        source += 'import _ "example.com/transitive"\n'
                    (versions / f"{version}.mod").write_text(module)
                    (versions / f"{version}.info").write_text(json.dumps({
                        "Version": version, "Time": "2026-01-01T00:00:00Z",
                    }))
                    with zipfile.ZipFile(versions / f"{version}.zip", "w") as archive:
                        prefix = f"{name}@{version}/"
                        archive.writestr(prefix + "go.mod", module)
                        archive.writestr(prefix + "dependency.go", source)
                (versions / "list").write_text("v1.0.0\nv1.2.3\n")
            (root / "go.mod").write_text(
                "module example.com/consumer\n\ngo 1.20\n\n"
                "require example.com/module v1.0.0\n\n"
                "require example.com/transitive v1.0.0 // indirect\n"
            )
            (root / "main.go").write_text(
                'package consumer\nimport _ "example.com/module"\n'
            )
            transitive = alert(2)
            transitive["dependency"]["package"]["name"] = "example.com/transitive"
            updates, _ = plan_updates([alert(), transitive])
            with patch.dict(os.environ, {
                "GOPROXY": proxy.as_uri(), "GOSUMDB": "off", "GOWORK": "off",
                "GOTOOLCHAIN": "local", "GOMODCACHE": str(root / "cache"),
                "GOFLAGS": "",
            }):
                results = apply_updates(updates, root)
            manifest = (root / "go.mod").read_text()
            self.assertIn("example.com/module v1.2.3", manifest)
            self.assertNotIn("example.com/transitive", manifest)
            self.assertTrue(any("removed from the module graph" in result for result in results))

    def test_real_go_updates_both_modules_without_downgrading(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            proxy = root / "proxy"
            versions = proxy / "example.com/module/@v"
            versions.mkdir(parents=True)
            for version in ("v1.0.0", "v1.2.3", "v1.2.10"):
                module = "module example.com/module\n\ngo 1.20\n"
                (versions / f"{version}.mod").write_text(module)
                (versions / f"{version}.info").write_text(json.dumps({
                    "Version": version, "Time": "2026-01-01T00:00:00Z",
                }))
                with zipfile.ZipFile(versions / f"{version}.zip", "w") as archive:
                    prefix = f"example.com/module@{version}/"
                    archive.writestr(prefix + "go.mod", module)
                    archive.writestr(prefix + "module.go", "package module\n")
            (versions / "list").write_text("v1.0.0\nv1.2.3\nv1.2.10\n")
            for manifest in ("go.mod", "test/e2e/testdata/fake-device-plugin/go.mod"):
                path = root / manifest
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(
                    "module example.com/consumer\n\ngo 1.20\n\n"
                    "require example.com/module v1.0.0\n"
                )
                (path.parent / "main.go").write_text(
                    'package consumer\nimport _ "example.com/module"\n'
                )
            updates, _ = plan_updates([
                alert(1, "1.2.3"),
                alert(2, "1.2.10"),
                alert(3, "1.2.3", "test/e2e/testdata/fake-device-plugin/go.mod"),
            ])
            with patch.dict(os.environ, {
                "GOPROXY": proxy.as_uri(), "GOSUMDB": "off", "GOWORK": "off",
                "GOTOOLCHAIN": "local", "GOMODCACHE": str(root / "cache"),
                "GOFLAGS": "",
            }):
                apply_updates(updates, root)
                for (manifest, _), update in updates.items():
                    self.assertIn(
                        f"example.com/module {update['version']}",
                        (root / manifest).read_text(),
                    )
                    self.assertTrue((root / manifest).with_name("go.sum").is_file())
                lower, _ = plan_updates([
                    alert(1, "1.2.3"),
                    alert(3, "1.2.3", "test/e2e/testdata/fake-device-plugin/go.mod"),
                ])
                results = apply_updates(lower, root)
                self.assertIn("example.com/module v1.2.10", (root / "go.mod").read_text())
                self.assertTrue(all("already at or above" in result for result in results))


if __name__ == "__main__":
    unittest.main()
