#!/usr/bin/env bash
set -euo pipefail

image=panghu-stock-workbench:latest
expected_platform=${1:-linux/arm64}
case "$expected_platform" in
    linux/arm64|linux/amd64) ;;
    *) echo "Expected a Linux platform: linux/arm64 or linux/amd64" >&2; exit 2 ;;
esac

actual_platform=$(docker image inspect "$image" --format '{{.Os}}/{{.Architecture}}')
if [[ "$actual_platform" != "$expected_platform" ]]; then
    printf 'Image platform %s does not match %s\n' "$actual_platform" "$expected_platform" >&2
    exit 1
fi

for field in revision created source; do
    value=$(docker image inspect "$image" --format "{{index .Config.Labels \"org.opencontainers.image.$field\"}}")
    if [[ -z "$value" || "$value" == 'unrecorded' || "$value" == '<no value>' ]]; then
        printf 'Image is missing its OCI %s label\n' "$field" >&2
        exit 1
    fi
done
default_rule=$(docker image inspect "$image" --format '{{index .Config.Labels "com.panghu.stock-workbench.default-rule"}}')
feature_contract=$(docker image inspect "$image" --format '{{index .Config.Labels "com.panghu.stock-workbench.feature-contract"}}')
review_contract=$(docker image inspect "$image" --format '{{index .Config.Labels "com.panghu.stock-workbench.review-contract"}}')

docker run --rm -i --pull=never --network=none --read-only --cap-drop=ALL \
    --security-opt=no-new-privileges --tmpfs /tmp:mode=1777 \
    --tmpfs /var/lib/stock-workbench:uid=10001,gid=10001,mode=0700 \
    --env "VERIFY_PLATFORM=$expected_platform" --env "VERIFY_RULE=$default_rule" \
    --env "VERIFY_FEATURE=$feature_contract" --env "VERIFY_REVIEW=$review_contract" \
    --env "VERIFY_TIMEOUT_SECONDS=${STOCK_VERIFY_TIMEOUT_SECONDS:-180}" \
    "$image" python - <<'PY'
from importlib.metadata import version
import json
import os
import platform
from pathlib import Path
import secrets
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import Request, urlopen

import duckdb
import psycopg
import pyarrow.parquet as parquet
from stock_workbench import contracts, rules

machine = {"aarch64": "arm64", "x86_64": "amd64"}[platform.machine()]
assert os.getuid() == 10001 and f"linux/{machine}" == os.environ["VERIFY_PLATFORM"]
assert duckdb.sql("SELECT 1").fetchone() == (1,)
assert psycopg.pq.__impl__ == "binary"
review_schema = Path(contracts.__file__).with_name("schemas") / "research-review.schema.json"
review_contract = json.loads(review_schema.read_text(encoding="utf-8"))["$id"]
assert rules.RULE_VERSION == os.environ["VERIFY_RULE"]
assert contracts.SCHEMA_VERSION == os.environ["VERIFY_FEATURE"]
assert review_contract == os.environ["VERIFY_REVIEW"]
timeout_seconds = int(os.environ["VERIFY_TIMEOUT_SECONDS"])
if timeout_seconds <= 0:
    raise ValueError("STOCK_VERIFY_TIMEOUT_SECONDS must be positive")

origin = "http://127.0.0.1:8788"
token = secrets.token_urlsafe(48)
environment = {
    **os.environ,
    "STOCK_AUTH_MODE": "local",
    "STOCK_LOCAL_TOKEN": token,
    "STOCK_CSRF_SECRET": secrets.token_urlsafe(48),
    "STOCK_ALLOWED_ORIGINS": origin,
}
entrypoint = [sys.executable, "-m", "stock_workbench"]
subprocess.run([*entrypoint, "init-db"], env=environment, check=True, stdout=subprocess.DEVNULL)


def request(path, body=None, csrf=None):
    headers = {"Authorization": "Bearer " + token}
    if csrf:
        headers.update({
            "Origin": origin, "X-CSRF-Token": csrf,
            "Idempotency-Key": "container-smoke", "Content-Type": "application/json",
        })
    data = json.dumps(body).encode() if body is not None else None
    with urlopen(Request(origin + path, data=data, headers=headers), timeout=5) as response:
        return response.read()


server = subprocess.Popen([*entrypoint, "serve"], env=environment, stdout=sys.stderr)
try:
    deadline = time.monotonic() + timeout_seconds
    while True:
        try:
            assert json.loads(request("/readyz"))["status"] == "ready"
            break
        except URLError as error:
            if server.poll() is not None:
                raise RuntimeError(f"Workbench exited before readiness: {server.returncode}") from error
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Workbench did not become ready in {timeout_seconds}s") from error
            time.sleep(0.25)

    assert b'<script type="module"' in request("/")
    csrf = json.loads(request("/api/v1/me"))["csrf_token"]
    snapshot = {
        "schema_version": contracts.SCHEMA_VERSION,
        "snapshot_id": "container-smoke",
        "trade_date": "2024-06-03",
        "as_of": "2024-06-03T20:30:00+08:00",
        "industry_version": "synthetic",
        "price_basis": "total-return-v1",
        "stocks": [],
    }
    run = json.loads(request("/api/v1/snapshots", snapshot, csrf))
    run_path = "/api/v1/runs/" + run["run_id"]
    deadline = time.monotonic() + timeout_seconds
    while True:
        state = json.loads(request(run_path))["status"]
        if state == "succeeded":
            break
        if state == "failed" or server.poll() is not None or time.monotonic() >= deadline:
            raise RuntimeError(f"Synthetic snapshot run ended in {state}")
        time.sleep(0.25)
    assert run["run_id"] == json.loads(request("/api/v1/snapshots", snapshot, csrf))["run_id"]
    assert json.loads(request(run_path + "/snapshot")) == snapshot
    parquet_batches = list(Path(environment["STOCK_DATA_ROOT"]).rglob("*.parquet"))
    assert len(parquet_batches) == 1 and parquet.read_table(parquet_batches[0]).num_rows == 0
    print(json.dumps({
        "kernel_machine": platform.machine(), "uid": os.getuid(),
        "python": platform.python_version(), "duckdb": version("duckdb"),
        "pyarrow": version("pyarrow"), "psycopg_binary": version("psycopg-binary"),
        "default_rule": rules.RULE_VERSION, "feature_contract": contracts.SCHEMA_VERSION,
        "review_contract": review_contract,
        "readiness": "ready", "synthetic_snapshot": state, "idempotent": True,
    }))
finally:
    if server.poll() is None:
        server.terminate()
        server.wait(timeout=20)
PY

docker image inspect "$image" --format \
    '{"platform":"{{.Os}}/{{.Architecture}}","id":{{json .Id}},"repo_digests":{{json .RepoDigests}},"labels":{{json .Config.Labels}}}'
