import copy
import json
import os
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from go_security_updates import (
    MAX_REPAIR_ROUNDS, apply_updates, go, main, plan_updates, repair_updates,
    scan_vulnerabilities, version_key,
)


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
                go.side_effect = [
                    "example.com/module\n", current, "example.com/module\n", current,
                ]
                apply_updates(copy.deepcopy(updates), Path("/repo"))
                self.assertTrue(all(call.args[0] == "list" for call in go.call_args_list))

    @patch("go_security_updates.go")
    def test_updates_then_tidies_and_verifies(self, go):
        updates, _ = plan_updates([alert()])
        go.side_effect = [
            "example.com/module\n", '{"Version": "v1.0.0"}', "", "", "example.com/module\n",
            '{"Version": "v1.2.3"}',
        ]
        apply_updates(updates, Path("/repo"))
        self.assertEqual(go.call_args_list[2].args, ("get", "example.com/module@v1.2.3"))
        self.assertEqual(go.call_args_list[3].args, ("mod", "tidy"))

    @patch("go_security_updates.go")
    def test_fails_if_resolution_undoes_a_fix(self, go):
        updates, _ = plan_updates([alert()])
        go.side_effect = [
            "example.com/module\n", '{"Version": "v1.0.0"}', "", "", "example.com/module\n",
            '{"Version": "v1.0.0"}',
        ]
        with self.assertRaisesRegex(RuntimeError, "still below v1.2.3"):
            apply_updates(updates, Path("/repo"))

    @patch("go_security_updates.go")
    def test_propagates_module_graph_failures(self, go):
        updates, _ = plan_updates([alert()])
        failure = subprocess.CalledProcessError(1, ["go", "list", "-m", "all"])
        for responses in [
            [failure],
            ["example.com/module\n", '{"Version": "v1.0.0"}', "", "", failure],
        ]:
            with self.subTest(responses=responses):
                go.side_effect = responses
                with self.assertRaises(subprocess.CalledProcessError) as raised:
                    apply_updates(updates, Path("/repo"))
                self.assertIs(raised.exception, failure)

    @patch("go_security_updates.go")
    def test_skips_alerts_for_already_absent_dependencies(self, go):
        updates, _ = plan_updates([alert()])
        go.return_value = "example.com/consumer\n"
        results = apply_updates(updates, Path("/repo"))
        self.assertEqual(len(results), 1)
        self.assertIn("already absent", results[0])
        self.assertIn("Dependabot alerts 1", results[0])
        go.assert_called_once_with("list", "-m", "-f", "{{.Path}}", "all", cwd=Path("/repo"))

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
                go("mod", "download", cwd=root)
                results = apply_updates(updates, root)
                before = {
                    name: (root / name).read_bytes() for name in ("go.mod", "go.sum")
                }
                stale_updates, _ = plan_updates([transitive])
                stale_results = apply_updates(stale_updates, root)
                for name, content in before.items():
                    self.assertEqual((root / name).read_bytes(), content)
            manifest = (root / "go.mod").read_text()
            self.assertIn("example.com/module v1.2.3", manifest)
            self.assertNotIn("example.com/transitive", manifest)
            self.assertTrue(any("removed from the module graph" in result for result in results))
            self.assertEqual(len(stale_results), 1)
            self.assertIn("already absent", stale_results[0])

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
                for manifest in ("go.mod", "test/e2e/testdata/fake-device-plugin/go.mod"):
                    go("mod", "download", cwd=root / Path(manifest).parent)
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

    @patch("go_security_updates.subprocess.run")
    def test_scanner_errors_are_not_treated_as_clean_scans(self, run):
        failure = subprocess.CalledProcessError(1, ["govulncheck"])
        run.side_effect = failure
        with self.assertRaises(subprocess.CalledProcessError) as raised:
            scan_vulnerabilities(Path("/repo"))
        self.assertIs(raised.exception, failure)
        run.side_effect = None
        for output, error in [
            ("", RuntimeError),
            ('{"config":', json.JSONDecodeError),
            ('{"config":{"scan_level":"symbol"}}', RuntimeError),
            ('{"config":{"scan_level":"module"}}', RuntimeError),
        ]:
            with self.subTest(output=output):
                run.return_value = SimpleNamespace(stdout=output)
                with self.assertRaises(error):
                    scan_vulnerabilities(Path("/repo"))

    @patch("go_security_updates.apply_updates", return_value=[])
    @patch("go_security_updates.scan_vulnerabilities")
    def test_merges_initial_scan_fixes_with_alerts_and_reports_manual_findings(self, scan, apply):
        nested = "test/e2e/testdata/fake-device-plugin/go.mod"
        baseline = {
            (manifest, "example.com/module", identifier): {
                "version": "v1.0.0", "fixed_version": version,
                "advisories": {identifier},
            }
            for manifest, identifier, version in [
                ("go.mod", "GO-2026-0001", "v1.2.0"),
                ("go.mod", "GO-2026-0002", "v1.2.10"),
                (nested, "GO-2026-0003", "v1.2.0"),
            ]
        }
        manual = {
            ("go.mod", module, identifier): {
                "version": version, "fixed_version": fixed,
                "advisories": {identifier},
            }
            for module, identifier, version, fixed in [
                ("example.com/unfixed", "GO-2026-0004", "v1.0.0", None),
                ("stdlib", "GO-2026-0005", "go1.26.11", "go1.26.12"),
            ]
        }
        scan.side_effect = [{**baseline, **manual}, manual]
        updates, _ = plan_updates([alert(), alert(2, "1.3.0", nested)])
        original = copy.deepcopy(updates)
        results = repair_updates(updates, Path("/repo"))
        apply.assert_called_once()
        pending = apply.call_args.args[0]
        self.assertEqual(pending[("go.mod", "example.com/module")]["version"], "v1.2.10")
        self.assertEqual(pending[(nested, "example.com/module")]["version"], "v1.3.0")
        self.assertEqual(pending[("go.mod", "example.com/module")]["alerts"], [1])
        self.assertIn("GHSA-test-test-test", pending[("go.mod", "example.com/module")]["advisories"])
        self.assertIn("GO-2026-0002", pending[("go.mod", "example.com/module")]["advisories"])
        self.assertNotIn(("go.mod", "stdlib"), pending)
        self.assertNotIn(("go.mod", "example.com/unfixed"), pending)
        self.assertTrue(any("GO-2026-0004" in result and "manual" in result for result in results))
        self.assertTrue(any("GO-2026-0005" in result and "manual" in result for result in results))
        self.assertEqual(updates, original)

    @patch("go_security_updates.apply_updates", return_value=[])
    @patch("go_security_updates.scan_vulnerabilities")
    def test_repairs_new_findings_but_allows_existing_findings(self, scan, apply):
        existing = {
            ("go.mod", "example.com/existing", "GO-2026-0001"): {
                "version": "v1.0.0", "fixed_version": None,
                "advisories": {"GO-2026-0001"},
            },
        }
        introduced = {
            (manifest, "example.com/new", identifier): {
                "version": "v1.0.0", "fixed_version": version,
                "advisories": {identifier, "CVE-2026-1234"},
            }
            for manifest in ("go.mod", "test/e2e/testdata/fake-device-plugin/go.mod")
            for identifier, version in [("GO-2026-0002", "v1.2.0"), ("GO-2026-0003", "v1.3.0")]
        }
        scan.side_effect = [existing, {**existing, **introduced}, existing]
        updates, _ = plan_updates([alert()])
        results = repair_updates(updates, Path("/repo"))
        self.assertEqual(scan.call_count, 3)
        self.assertEqual(apply.call_count, 2)
        final_updates = apply.call_args.args[0]
        self.assertEqual(final_updates[("go.mod", "example.com/module")]["version"], "v1.2.3")
        for manifest in ("go.mod", "test/e2e/testdata/fake-device-plugin/go.mod"):
            self.assertEqual(final_updates[(manifest, "example.com/new")]["version"], "v1.3.0")
        self.assertTrue(any("no newly introduced" in result for result in results))
        self.assertNotIn(("go.mod", "example.com/new"), updates)

    @patch("go_security_updates.apply_updates", return_value=[])
    @patch("go_security_updates.scan_vulnerabilities")
    def test_blocks_unfixable_or_persistent_new_findings(self, scan, apply):
        for module, fixed, version, expected, rounds in [
            ("example.com/module", None, "v1.0.0", "manual remediation", 0),
            ("stdlib", "go1.26.12", "go1.26.11", "manual remediation", 0),
            ("example.com/module", "v1.0.0", "v1.0.0", "No newer patched", 0),
            ("example.com/module", "v1.2.3", "v1.0.0", "after 3 repair rounds", MAX_REPAIR_ROUNDS),
        ]:
            with self.subTest(module=module, fixed=fixed):
                apply.reset_mock()
                introduced = {
                    ("go.mod", module, "GO-2026-0002"): {
                        "version": version, "fixed_version": fixed,
                        "advisories": {"GO-2026-0002", "CVE-2026-1234"},
                    },
                }
                scan.side_effect = [{}, *[introduced] * (MAX_REPAIR_ROUNDS + 1)]
                with self.assertRaisesRegex(RuntimeError, expected) as raised:
                    repair_updates({}, Path("/repo"))
                self.assertIn("CVE-2026-1234", str(raised.exception))
                self.assertEqual(apply.call_count, rounds + 1)

    @patch("go_security_updates.repair_updates")
    def test_reports_remediation_failure(self, repair):
        repair.side_effect = RuntimeError("CVE-2026-1234 has no fix")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            alerts = root / "alerts.json"
            alerts.write_text("[[]]")
            report = root / "report.md"
            with patch("sys.argv", ["planner", "--alerts", str(alerts), "--report", str(report)]):
                with self.assertRaisesRegex(RuntimeError, "has no fix"):
                    main()
            self.assertIn("CVE-2026-1234 has no fix", report.read_text())

    def test_real_scanner_updates_without_alerts_and_repairs_successive_new_vulnerabilities(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            proxy = root / "proxy"
            versions = proxy / "example.com/module/@v"
            versions.mkdir(parents=True)
            releases = ("v1.0.0", "v1.1.0", "v1.2.0", "v1.3.0")
            for version in releases:
                module = "module example.com/module\n\ngo 1.20\n"
                (versions / f"{version}.mod").write_text(module)
                (versions / f"{version}.info").write_text(json.dumps({
                    "Version": version, "Time": "2026-01-01T00:00:00Z",
                }))
                with zipfile.ZipFile(versions / f"{version}.zip", "w") as archive:
                    prefix = f"example.com/module@{version}/"
                    archive.writestr(prefix + "go.mod", module)
                    archive.writestr(prefix + "module.go", "package module\n")
            (versions / "list").write_text("\n".join(releases) + "\n")
            manifests = ("go.mod", "test/e2e/testdata/fake-device-plugin/go.mod")
            for manifest in manifests:
                path = root / manifest
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(
                    "module example.com/consumer\n\ngo 1.20\n\n"
                    "require example.com/module v1.0.0\n"
                )
                (path.parent / "main.go").write_text(
                    'package consumer\nimport _ "example.com/module"\n'
                )
            database = root / "database"
            database.mkdir()
            for number, (introduced, fixed) in enumerate(zip(releases, releases[1:]), 1):
                identifier = f"GO-2026-{number:04d}"
                (database / f"{identifier}.json").write_text(json.dumps({
                    "schema_version": "1.3.1", "id": identifier,
                    "modified": "2026-01-01T00:00:00Z",
                    "aliases": [f"CVE-2026-{number:04d}"],
                    "affected": [{
                        "package": {"ecosystem": "Go", "name": "example.com/module"},
                        "ranges": [{
                            "type": "SEMVER",
                            "events": [{"introduced": introduced[1:]}, {"fixed": fixed[1:]}],
                        }],
                    }],
                }))
            run = subprocess.run

            def offline_run(command, **kwargs):
                if command[0] == "govulncheck":
                    command = [*command, "-db", database.as_uri()]
                return run(command, **kwargs)

            with patch.dict(os.environ, {
                "GOPROXY": proxy.as_uri(), "GOSUMDB": "off", "GOWORK": "off",
                "GOTOOLCHAIN": "local", "GOMODCACHE": str(root / "cache"),
                "GOFLAGS": "", "GOTELEMETRY": "off",
            }), patch("go_security_updates.subprocess.run", side_effect=offline_run):
                for manifest in manifests:
                    go("mod", "tidy", cwd=root / Path(manifest).parent)
                results = repair_updates({}, root)
                self.assertEqual(scan_vulnerabilities(root), {})
            for manifest in manifests:
                self.assertIn("example.com/module v1.3.0", (root / manifest).read_text())
            self.assertTrue(any("CVE-2026-0001" in result for result in results))
            self.assertTrue(any("CVE-2026-0002" in result for result in results))
            self.assertTrue(any("CVE-2026-0003" in result for result in results))


if __name__ == "__main__":
    unittest.main()
