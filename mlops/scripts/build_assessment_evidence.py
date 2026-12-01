"""Rehearse releases in an isolated registry and export fictional assignment evidence."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pandas as pd

from promote_model import promote
from rollback_model import rollback
from run_demo import ensure_data

from dropout.lineage import verify_dvc_directory
from dropout.monitor import create_and_register_reference_profile, write_report
from dropout.operational_monitor import run_batch
from dropout.registry import configure_client
from dropout.score import score_file
from dropout.validation import KEY_COLUMNS, TRAIN_COHORTS

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config/model.yaml"
DATA = ROOT / "data"


def run(*arguments: str, cwd: Path, env: dict | None = None) -> None:
    subprocess.run([sys.executable, *arguments], cwd=cwd, env=env, check=True)


def dvc_recovery(work: Path, evidence: Path, binding: dict) -> None:
    remote = evidence / "dvc-store"
    remote.mkdir()
    original_pointer = ROOT / "data.dvc"
    for folder in ("dvc-source", "dvc-restore"):
        checkout = work / folder
        checkout.mkdir()
        shutil.copyfile(original_pointer, checkout / "data.dvc")
        run("-m", "dvc", "init", "--no-scm", cwd=checkout)
        run("-m", "dvc", "remote", "add", "-d", "assessment", str(remote), cwd=checkout)
        if folder == "dvc-source":
            shutil.copytree(DATA, checkout / "data")
            run("-m", "dvc", "commit", "--force", "--no-relink", "data.dvc", cwd=checkout)
            run("-m", "dvc", "push", "data.dvc", cwd=checkout)
        else:
            run("-m", "dvc", "pull", "data.dvc", cwd=checkout)
            restored = verify_dvc_directory(
                pointer_file=checkout / "data.dvc", data_dir=checkout / "data", expected_path="data",
                expected_files={item["relpath"] for item in binding["files"]},
            )
            if not restored["passed"]:
                raise RuntimeError(f"assessment DVC restore did not match the tracked pointer: {restored['reason']}")
            shutil.copyfile(original_pointer, evidence / "data.dvc")
            write_report(evidence / "dvc-recovery.json", {
                "status": "verified", "dataset": "fictional-course-withdrawal",
                "hash": restored["computed_hash"], "files": restored["computed_nfiles"],
            })


def training_run(work: Path, evidence: Path, label: str, tracking: str) -> dict:
    result_path = work / f"{label}-result.json"
    settings = {
        **os.environ, "METAFLOW_USER": "assessment",
        "METAFLOW_DATASTORE_SYSROOT_LOCAL": str(work),
        "METAFLOW_CARD_LOCALROOT": str(work / "cards"),
        "PROFASSIST_WORK_DIR": str(work),
        "MLFLOW_DISABLE_AGENT_HINT": "1",
    }
    run(
        str(ROOT / "flows/train_flow.py"), "run", "--data-dir", str(DATA),
        "--config-path", str(CONFIG), "--experiment-name", "course-withdrawal-assessment",
        "--tracking-uri", tracking, "--result-path", str(result_path), cwd=work, env=settings,
    )
    result = json.loads(result_path.read_text())
    if not result["gate_passed"] or result["candidate_version"] is None:
        raise RuntimeError(f"{label} did not register a gate-passing candidate")
    reports = Path(result["report_dir"])
    for filename in ("validation_metrics.json", "gate_report.json"):
        shutil.copyfile(reports / filename, evidence / f"{label}-{filename}")
    return {key: result[key] for key in ("candidate_version", "mlflow_run_id", "metaflow_run_id")}


def exercise_monitor(work: Path, evidence: Path, tracking: str, version: str, model_name: str) -> None:
    create_and_register_reference_profile(
        DATA, version, tracking_uri=tracking, model_name=model_name,
        output_path=work / f"reference-profile-v{version}.json",
    )
    snapshots = pd.read_csv(DATA / "raw/lms_snapshots.csv", dtype=str, keep_default_na=False)
    train = snapshots[snapshots["cohort_id"].isin(TRAIN_COHORTS)].copy()
    train_path = work / "monitor-train.csv"
    train.to_csv(train_path, index=False)
    scored_path = work / "quality-fixture-scores.csv"
    score_file(train_path, scored_path, version, tracking_uri=tracking, config_path=CONFIG)
    predictions = pd.read_csv(scored_path, dtype=str, keep_default_na=False)
    # Force a known low-recall case with invented outcomes opposite the model decision.
    labels = train[list(KEY_COLUMNS)].copy()
    missed = predictions["risk_band"].eq("routine").to_numpy()
    labels["final_outcome"] = "completed"
    labels.loc[missed, "final_outcome"] = "withdrawn"
    labels["withdrawn_at"] = ""
    labels.loc[missed, "withdrawn_at"] = (
        pd.to_datetime(labels.loc[missed, "snapshot_at"], utc=True) + pd.Timedelta(days=1)
    ).dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    labels["outcome_observed_at"] = (
        pd.to_datetime(train["course_end_at"], utc=True) + pd.Timedelta(days=14)
    ).dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    outcomes_path = work / "invented-outcomes.csv"
    labels.to_csv(outcomes_path, index=False)

    scenarios = [
        ("healthy", train_path, None, 60.0),
        ("invalid", DATA / "fixtures/invalid_snapshot.csv", None, 60.0),
        ("slow", DATA / "examples/scoring_input.csv", None, 0.0),
        ("drift", DATA / "fixtures/drifted_scoring_input.csv", None, 60.0),
        ("low-recall", train_path, outcomes_path, 60.0),
    ]
    for name, snapshots_path, outcomes, latency_limit in scenarios:
        report_path = work / f"{name}-monitor.json"
        summary = run_batch(
            snapshots_path, outcomes_path=outcomes, model_version=version, tracking_uri=tracking,
            config_path=CONFIG, report_path=report_path, metrics_dir=evidence / "metrics",
            monitor_name=name, latency_limit=latency_limit,
        )
        expected_status = "failed" if name == "invalid" else "completed"
        if summary["status"] != expected_status:
            raise RuntimeError(f"monitor scenario {name}: {summary}")
        if name in {"drift", "low-recall"}:
            report = json.loads(report_path.read_text())
            report.pop("report_path")
            write_report(evidence / f"{name}-report.json", report)


def build(evidence: Path) -> None:
    binding = ensure_data(ROOT)
    evidence.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="profassist-evidence-") as directory:
        work = Path(directory)
        tracking = f"sqlite:///{work / 'registry.db'}"
        release_log = evidence / "release-log.json"
        release_settings = {"tracking_uri": tracking, "config_path": CONFIG, "release_log": release_log}

        first = training_run(work, evidence, "initial", tracking)
        initial = first["candidate_version"]
        model_name = str(promote(initial, **release_settings)["model_name"])
        client = configure_client(tracking)

        def score_champion(label: str) -> tuple[str, pd.Series]:
            active = str(client.get_model_version_by_alias(model_name, "champion").version)
            result_path = work / f"{label}-predictions.csv"
            result = score_file(
                DATA / "examples/scoring_input.csv", result_path, active,
                tracking_uri=tracking, config_path=CONFIG,
            )
            predictions = pd.read_csv(result_path)
            if set(predictions["model_version"].astype(str)) != {active} or len(predictions) != result["rows"]:
                raise RuntimeError("batch scoring did not use the reported champion")
            return active, predictions["dropout_probability"]

        prior, before = score_champion("initial")
        candidate = training_run(work, evidence, "candidate", tracking)
        promote(candidate["candidate_version"], **release_settings)
        promoted, _ = score_champion("candidate")
        if promoted != candidate["candidate_version"] or promoted == prior:
            raise RuntimeError("the candidate did not become the scoring champion")
        rollback(**release_settings)
        release_log.with_suffix(".json.lock").unlink(missing_ok=True)
        restored, after = score_champion("restored")
        if restored != prior or not before.equals(after):
            raise RuntimeError("rollback did not restore the original model version and predictions")
        exercise_monitor(work, evidence, tracking, restored, model_name)
        dvc_recovery(work, evidence, binding)
        shutil.copyfile(ROOT / "docs/frozen-final-metrics.json", evidence / "historical-frozen-metrics.json")
        write_report(evidence / "lifecycle.json", {
            "status": "verified", "synthetic": True, "model_name": model_name,
            "experiments": [first, candidate], "champion_before": prior,
            "champion_promoted": promoted, "champion_after_rollback": restored,
            "restored_predictions_match": True, "scored_rows": len(after),
            "historical_evaluation": "separate frozen model, no holdout rerun",
        })


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="New directory for assessment artifacts")
    args = parser.parse_args()
    build(args.output.resolve())
