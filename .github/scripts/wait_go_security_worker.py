import json
import os
import subprocess
import time
from pathlib import Path
from urllib.parse import urlencode


WORKFLOW = "go-security-update-worker.yml"


def wait_for_worker(repository, branch, sha, timeout=3000):
    query = urlencode({"branch": branch, "event": "workflow_dispatch", "per_page": 100})
    endpoint = f"repos/{repository}/actions/workflows/{WORKFLOW}/runs?{query}"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = subprocess.run(
            ["gh", "api", endpoint], check=True, text=True, stdout=subprocess.PIPE,
        )
        runs = json.loads(response.stdout)["workflow_runs"]
        if len(runs) > 1:
            raise RuntimeError(f"Multiple worker runs found for {branch}; refusing publication.")
        if runs:
            run = runs[0]
            if (
                run["head_branch"] != branch
                or run["head_sha"] != sha
                or run["event"] != "workflow_dispatch"
                or run["path"] != f".github/workflows/{WORKFLOW}"
                or run["head_repository"]["full_name"] != repository
                or run["run_attempt"] != 1
            ):
                raise RuntimeError(f"Worker provenance mismatch for run {run['id']}.")
            if run["status"] == "completed":
                print(f"Worker run: https://github.com/{repository}/actions/runs/{run['id']}", flush=True)
                if run["conclusion"] != "success":
                    raise RuntimeError(f"Worker run {run['id']} finished with {run['conclusion']}.")
                return run["id"]
        time.sleep(10)
    raise RuntimeError(f"Timed out waiting for worker on {branch}; refusing publication.")


def main():
    run_id = wait_for_worker(
        os.environ["GITHUB_REPOSITORY"], os.environ["WORKER_BRANCH"], os.environ["BASE_SHA"],
    )
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        output.write(f"run-id={run_id}\n")


if __name__ == "__main__":
    main()
