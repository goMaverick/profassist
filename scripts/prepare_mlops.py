"""Build the in-repository worker and prepare its verified MiniLM runtime."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ["docker", "compose", "--profile", "mlops"]
PLATFORM = "linux/arm64"
MODEL_DIR = "/app/models/minilm"


def run(*arguments: str, capture: bool = False, env: dict | None = None) -> str:
    completed = subprocess.run(arguments, cwd=ROOT, check=True, text=True, capture_output=capture, env=env)
    return completed.stdout or ""


def stage_encoder(image: str, target: Path) -> None:
    pin = json.loads((ROOT / "mlops/config/minilm-manifest.json").read_text())

    def has_pinned_manifest(path: Path) -> bool:
        manifest = path / "STAGING_MANIFEST.json"
        return manifest.is_file() and json.loads(manifest.read_text()) == pin

    if not has_pinned_manifest(target):
        if target.exists() and any(target.iterdir()):
            raise ValueError(f"{target} contains files for a different or incomplete snapshot")
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".minilm-stage-", dir=target.parent) as directory:
            stage = Path(directory) / "snapshot"
            stage.mkdir(mode=0o755)
            identity = ["--user", f"{os.getuid()}:{os.getgid()}"] if hasattr(os, "getuid") else ["--user", "0:0"]
            run(
                "docker", "run", "--rm", "--platform", PLATFORM, *identity,
                "--env", "HF_HUB_OFFLINE=0", "--env", "TRANSFORMERS_OFFLINE=0",
                "--env", "HF_HOME=/tmp/huggingface", "--entrypoint", "python",
                "--mount", f"type=bind,source={stage},target=/stage", image,
                "/app/scripts/stage_plagiarism_encoder.py", "--revision", pin["revision"], "--output-dir", "/stage",
            )
            if not has_pinned_manifest(stage):
                raise ValueError("the downloaded MiniLM manifest differs from the checked-in hashes")
            verify_encoder(image, stage)
            try:
                stage.replace(target)
            except OSError:
                if not has_pinned_manifest(target):
                    raise
                verify_encoder(image, target)
    else:
        verify_encoder(image, target)


def verify_encoder(image: str, path: Path) -> None:
    run(
        "docker", "run", "--rm", "--platform", PLATFORM, "--network", "none",
        "--mount", f"type=bind,source={path},target={MODEL_DIR},readonly", "--entrypoint", "python",
        image, "/app/scripts/plagiarism_runtime_smoke.py", "--encoder-dir", MODEL_DIR,
    )


def snapshot_fixture() -> dict:
    scope = {"institution_id": "fictional", "course_id": "smoke-course", "assignment_id": "smoke-assignment"}
    reports, reviews = [], []
    shared = "An authored passage about coastal geology."
    for index in range(24):
        reused = index % 2 == 0
        left = {"report_id": f"query-{index}", "version_id": "fixture-v1"}
        right = {"report_id": f"source-{index}", "version_id": "fixture-v1"}
        reports.extend([
            {**left, "text": f"{shared} A query note {index}." if reused else f"Independent query {index}."},
            {**right, "text": f"{shared} Archive note {index}." if reused else f"Separate source {index}."},
        ])
        reviews.append({
            "review_id": f"review-{index}", "revision": 1, "left": left, "right": right,
            "coverage": "full", "reused": reused,
            "spans": [{"left_start": 0, "left_end": len(shared), "right_start": 0, "right_end": len(shared)}] if reused else [],
        })
    return {
        "schema_version": 1, "operation": "plagiarism-snapshot",
        "context": {"job_id": str(uuid.uuid4()), "scope": scope},
        "payload": {"scope": scope, "reports": reports, "reviews": reviews},
    }


def smoke_worker(image: str, target: Path) -> None:
    token = uuid.uuid4().hex
    container = run(
        "docker", "run", "--rm", "-d", "--platform", PLATFORM, "--publish", "127.0.0.1::8081",
        "--env", "PROFASSIST_WORKER_TOKEN",
        "--mount", f"type=bind,source={target},target={MODEL_DIR},readonly", image,
        capture=True, env={**os.environ, "PROFASSIST_WORKER_TOKEN": token},
    ).strip()
    try:
        address = run("docker", "port", container, "8081/tcp", capture=True).strip()
        for _ in range(40):
            try:
                with urlopen(f"http://{address}/health", timeout=2):
                    break
            except URLError:
                time.sleep(0.5)
        else:
            raise RuntimeError("private worker did not become healthy")
        request = Request(
            f"http://{address}/jobs/plagiarism-snapshot", data=json.dumps(snapshot_fixture()).encode(),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        with urlopen(request, timeout=60) as response:
            result = json.load(response)
        snapshot = result["result"]
        if (
            result["status"] != "completed" or result["operation"] != "plagiarism-snapshot"
            or snapshot["review_count"] != 24 or not re.fullmatch(r"[a-f0-9]{64}", snapshot["manifest_sha256"])
        ):
            raise RuntimeError("worker did not produce the expected reviewed dataset snapshot")
        print(json.dumps({"worker_smoke": "passed", "manifest_sha256": snapshot["manifest_sha256"], "review_count": 24}))
    finally:
        subprocess.run(["docker", "stop", container], cwd=ROOT, capture_output=True, check=False)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke", action="store_true", help="Exercise the real private worker over loopback HTTP")
    args = parser.parse_args()
    services = json.loads(run(*COMPOSE, "config", "--format", "json", capture=True))["services"]
    base = services["profassist-worker-base"]
    worker = services["profassist-worker"]
    model_dir = Path(next(volume["source"] for volume in worker["volumes"] if volume["target"] == MODEL_DIR))
    run(*COMPOSE, "build", "profassist-worker-base")
    stage_encoder(base["image"], model_dir)
    run(*COMPOSE, "build", "profassist-worker")
    if args.smoke:
        smoke_worker(worker["image"], model_dir)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"ML worker setup failed: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
