import argparse
import copy
import json
import re
import subprocess
from pathlib import Path


MANIFESTS = ("go.mod", "test/e2e/testdata/fake-device-plugin/go.mod")
MAX_REPAIR_ROUNDS = 3
VERSION = re.compile(
    r"v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)


def version_key(version):
    match = VERSION.fullmatch(version)
    if not match:
        raise ValueError(f"Unsupported Go module version: {version!r}")
    major, minor, patch, prerelease = match.groups()
    identifiers = prerelease.split(".") if prerelease else []
    if any(item.isdigit() and len(item) > 1 and item[0] == "0" for item in identifiers):
        raise ValueError(f"Invalid prerelease version: {version!r}")
    return (
        int(major), int(minor), int(patch), prerelease is None,
        tuple((0, int(item)) if item.isdigit() else (1, item) for item in identifiers),
    )


def plan_updates(alerts):
    updates = {}
    skipped = []
    for alert in alerts:
        dependency = alert["dependency"]
        if dependency["package"]["ecosystem"] != "go":
            continue
        number = alert["number"]
        advisory = alert["security_advisory"]
        identifiers = [advisory["ghsa_id"]]
        if advisory["cve_id"]:
            identifiers.append(advisory["cve_id"])
        label = f"Dependabot alert {number} ({', '.join(identifiers)})"
        manifest = dependency["manifest_path"]
        patched = alert["security_vulnerability"]["first_patched_version"]
        if manifest not in MANIFESTS:
            skipped.append(f"{label}: unsupported manifest `{manifest}`; manual review required.")
            continue
        if not patched:
            skipped.append(f"{label}: no patched version is available.")
            continue
        module = dependency["package"]["name"]
        version = patched["identifier"]
        if not version.startswith("v"):
            version = "v" + version
        key = (manifest, module)
        candidate = version_key(version)
        if key not in updates:
            updates[key] = {"version": version, "alerts": [], "advisories": set()}
        elif candidate > version_key(updates[key]["version"]):
            updates[key]["version"] = version
        updates[key]["alerts"].append(number)
        updates[key]["advisories"].update(identifiers)
    return updates, skipped


def go(*args, cwd):
    return subprocess.run(
        ["go", *args], cwd=cwd, check=True, text=True, stdout=subprocess.PIPE,
    ).stdout


def module_paths(directory):
    return set(go("list", "-m", "-f", "{{.Path}}", "all", cwd=directory).splitlines())


def scan_vulnerabilities(root):
    findings = {}
    for manifest in MANIFESTS:
        output = subprocess.run(
            ["govulncheck", "-format=json", "-scan=module"],
            cwd=root / Path(manifest).parent, check=True, text=True, stdout=subprocess.PIPE,
        ).stdout
        messages = []
        decoder = json.JSONDecoder()
        remaining = output.lstrip()
        while remaining:
            message, end = decoder.raw_decode(remaining)
            messages.append(message)
            remaining = remaining[end:].lstrip()
        if (
            not messages
            or messages[0].get("config", {}).get("scan_level") != "module"
            or not any("SBOM" in message for message in messages)
        ):
            raise RuntimeError(f"{manifest}: govulncheck did not return a module scan.")
        advisories = {
            message["osv"]["id"]: message["osv"] for message in messages if "osv" in message
        }
        for message in messages:
            if "finding" not in message:
                continue
            finding = message["finding"]
            frame = finding["trace"][0]
            identifier = finding["osv"]
            findings[(manifest, frame["module"], identifier)] = {
                "version": frame["version"],
                "fixed_version": finding.get("fixed_version"),
                "advisories": {identifier, *advisories[identifier].get("aliases", [])},
            }
    return findings


def add_scan_updates(updates, findings):
    skipped = []
    for (manifest, module, _), finding in sorted(findings.items()):
        label = (
            f"`{manifest}` / `{module}@{finding['version']}` "
            f"({', '.join(sorted(finding['advisories']))})"
        )
        target = finding["fixed_version"]
        if module in ("stdlib", "toolchain"):
            skipped.append(f"- {label}: toolchain fixes require manual remediation.")
            continue
        if not target:
            skipped.append(f"- {label}: no patched version is available; manual remediation required.")
            continue
        if not target.startswith("v"):
            target = "v" + target
        if version_key(target) <= version_key(finding["version"]):
            skipped.append(f"- {label}: No newer patched version was reported; manual remediation required.")
            continue
        key = (manifest, module)
        if key not in updates:
            updates[key] = {"version": target, "alerts": [], "advisories": set()}
        elif version_key(target) > version_key(updates[key]["version"]):
            updates[key]["version"] = target
        updates[key]["advisories"].update(finding["advisories"])
    return skipped


def apply_updates(updates, root):
    results = []
    changed = set()
    initial_modules = {
        manifest: module_paths(root / Path(manifest).parent)
        for manifest in sorted({manifest for manifest, _ in updates})
    }
    for (manifest, module), update in sorted(updates.items()):
        directory = root / Path(manifest).parent
        alerts = ", ".join(str(number) for number in sorted(update["alerts"]))
        advisories = ", ".join(sorted(update["advisories"]))
        source = f"Dependabot alerts {alerts}; " if alerts else ""
        label = f"`{manifest}` / `{module}` ({source}{advisories})"
        if module not in initial_modules[manifest]:
            results.append(f"- {label}: already absent from the module graph; skipped.")
            continue
        current = json.loads(go("list", "-m", "-json", module, cwd=directory))
        if "Replace" in current:
            results.append(f"- {label}: replaced module; manual review required.")
            continue
        target = update["version"]
        if version_key(current["Version"]) >= version_key(target):
            results.append(f"- {label}: already at or above `{target}`.")
            continue
        go("get", f"{module}@{target}", cwd=directory)
        changed.add(manifest)
        results.append(f"- {label}: `{current['Version']}` -> at least `{target}`.")
    for manifest in sorted(changed):
        go("mod", "tidy", cwd=root / Path(manifest).parent)
    # Later updates and tidy must not undo an earlier fix.
    selected_modules = {}
    for (manifest, module), update in sorted(updates.items()):
        if module not in initial_modules[manifest]:
            continue
        directory = root / Path(manifest).parent
        if manifest not in selected_modules:
            selected_modules[manifest] = module_paths(directory)
        if module not in selected_modules[manifest]:
            results.append(f"- `{manifest}` / `{module}`: removed from the module graph.")
            continue
        current = json.loads(
            go("list", "-m", "-json", module, cwd=directory)
        )
        if "Replace" not in current and version_key(current["Version"]) < version_key(update["version"]):
            raise RuntimeError(f"{manifest}: {module} is still below {update['version']}")
    return results


def repair_updates(updates, root):
    baseline = scan_vulnerabilities(root)
    pending = copy.deepcopy(updates)
    results = add_scan_updates(pending, baseline)
    results.extend(apply_updates(pending, root))
    for round_number in range(MAX_REPAIR_ROUNDS + 1):
        current = scan_vulnerabilities(root)
        introduced = {key: value for key, value in current.items() if key not in baseline}
        if not introduced:
            results.append("- Both modules scanned: no newly introduced known vulnerabilities remain.")
            return results
        details = "\n".join(
            f"- `{manifest}` / `{module}@{finding['version']}`: "
            f"{', '.join(sorted(finding['advisories']))}; "
            f"fixed version: {finding['fixed_version'] or 'unavailable'}"
            for (manifest, module, _), finding in sorted(introduced.items())
        )
        if round_number == MAX_REPAIR_ROUNDS:
            raise RuntimeError(
                f"New vulnerabilities remain after {MAX_REPAIR_ROUNDS} repair rounds:\n{details}"
            )
        blocked = add_scan_updates(pending, introduced)
        if blocked:
            raise RuntimeError(
                "New vulnerabilities require manual remediation:\n" + "\n".join(blocked)
            )
        print(f"Vulnerability repair round {round_number + 1}:\n{details}", flush=True)
        results.extend(apply_updates(pending, root))
    raise AssertionError("Vulnerability repair loop ended without a final scan.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--alerts", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    pages = json.loads(args.alerts.read_text())
    updates, skipped = plan_updates([alert for page in pages for alert in page])
    try:
        results = repair_updates(updates, Path.cwd())
    except (RuntimeError, subprocess.CalledProcessError, json.JSONDecodeError) as error:
        args.report.write_text(f"## Go security update failed\n\n{error}\n")
        raise
    for message in skipped:
        print(f"Warning: {message}", flush=True)
    report = [
        "## Summary", "",
        "Update Go dependencies using patched versions from govulncheck scans and open Dependabot alerts.",
        "Transitive dependencies and Go directives may also change as required by those versions.",
        "",
        *results,
        *[f"- {message}" for message in skipped],
    ]
    if not updates and not skipped:
        report.append("No open Go dependency alerts.")
    report.extend([
        "", "## Validation", "",
        "Publication of this draft PR is gated on successful execution of:",
        "- Module-level `govulncheck` scans of both modules, with no newly introduced known vulnerabilities",
        "- `make test-unit`",
        "- `go test -race ./...` in `test/e2e/testdata/fake-device-plugin`",
        "",
        "Review the complete dependency diff and CI results before marking ready or merging.",
        "This workflow does not fix Go standard-library or container-image vulnerabilities.",
        "",
    ])
    args.report.write_text("\n".join(report))


if __name__ == "__main__":
    main()
