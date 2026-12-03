import argparse
import json
import re
import subprocess
from pathlib import Path


MANIFESTS = ("go.mod", "test/e2e/testdata/fake-device-plugin/go.mod")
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


def apply_updates(updates, root):
    results = []
    changed = set()
    for (manifest, module), update in sorted(updates.items()):
        directory = root / Path(manifest).parent
        current = json.loads(go("list", "-m", "-json", module, cwd=directory))
        alerts = ", ".join(str(number) for number in sorted(update["alerts"]))
        advisories = ", ".join(sorted(update["advisories"]))
        label = f"`{manifest}` / `{module}` (Dependabot alerts {alerts}; {advisories})"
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
        directory = root / Path(manifest).parent
        if manifest not in selected_modules:
            selected_modules[manifest] = set(
                go("list", "-m", "-f", "{{.Path}}", "all", cwd=directory).splitlines()
            )
        if module not in selected_modules[manifest]:
            results.append(f"- `{manifest}` / `{module}`: removed from the module graph.")
            continue
        current = json.loads(
            go("list", "-m", "-json", module, cwd=directory)
        )
        if "Replace" not in current and version_key(current["Version"]) < version_key(update["version"]):
            raise RuntimeError(f"{manifest}: {module} is still below {update['version']}")
    return results


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--alerts", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    pages = json.loads(args.alerts.read_text())
    updates, skipped = plan_updates([alert for page in pages for alert in page])
    results = apply_updates(updates, Path.cwd())
    for message in skipped:
        print(f"Warning: {message}", flush=True)
    report = [
        "## Summary", "",
        "Update Go dependencies using the minimum patched versions from open Dependabot alerts.",
        "Transitive dependencies and Go directives may also change as required by those versions.",
        "",
        *results,
        *[f"- {message}" for message in skipped],
    ]
    if not results and not skipped:
        report.append("No open Go dependency alerts.")
    report.extend([
        "", "## Validation", "",
        "Publication of this draft PR is gated on successful execution of:",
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
