"""Publish the latest dropout batch status as Prometheus textfile metrics."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import tempfile
from pathlib import Path


def _validate_target(metrics_dir: Path, monitor_name: str, latency_limit: float) -> Path:
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,60}", monitor_name):
        raise ValueError("monitor name must contain only letters, digits, underscores or hyphens")
    if not math.isfinite(latency_limit) or latency_limit < 0:
        raise ValueError("latency limit must be finite and nonnegative")
    return metrics_dir / f"{monitor_name}.prom"


def publish_batch_metrics(
    metrics_dir: Path, monitor_name: str, report: dict | None, *, latency_limit: float,
) -> None:
    metrics_path = _validate_target(metrics_dir, monitor_name, latency_limit)
    if report is None:
        metrics = {"batch_failed": 1}
    else:
        metrics = {
            "batch_failed": 0,
            "scoring_seconds": report["scoring_seconds"],
            "scoring_limit_seconds": latency_limit,
        }
        drift_alert = report.get("drift_alert")
        if drift_alert is not None:
            metrics["feature_drift"] = int(drift_alert)
        outcomes = report.get("outcomes", {})
        if outcomes.get("positive_support", 0) >= 30:
            metrics["recall"] = outcomes["recall"]

    metrics_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=metrics_dir, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            for name, value in metrics.items():
                handle.write(f'dropout_{name}{{monitor="{monitor_name}"}} {value}\n')
            handle.close()
            # The exporter runs as a separate user and only reads the aggregate gauges.
            temporary.chmod(0o644)
            temporary.replace(metrics_path)
        finally:
            temporary.unlink(missing_ok=True)


def run_batch(
    input_path: Path,
    *,
    model_version: str,
    tracking_uri: str,
    config_path: Path,
    report_path: Path,
    metrics_dir: Path,
    monitor_name: str,
    latency_limit: float = 1.0,
    outcomes_path: Path | None = None,
) -> dict:
    metrics_path = _validate_target(metrics_dir, monitor_name, latency_limit)
    sources = {input_path.resolve(), config_path.resolve()}
    if outcomes_path is not None:
        sources.add(outcomes_path.resolve())
    if report_path.resolve() in sources or metrics_path.resolve() in sources | {report_path.resolve()}:
        raise ValueError("monitor outputs must have their own paths")

    from .monitor import monitor_file

    try:
        report = monitor_file(
            input_path, model_version, tracking_uri=tracking_uri, config_path=config_path,
            report_path=report_path, outcomes_path=outcomes_path,
        )
    except Exception as exc:
        # Keep input values and exception messages out of the scraped metrics.
        summary = {"status": "failed", "error_type": type(exc).__name__}
        report = None
    else:
        summary = {"status": "completed", "model_version": model_version, "batch_id": report["batch_id"]}

    publish_batch_metrics(metrics_dir, monitor_name, report, latency_limit=latency_limit)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--outcomes", type=Path)
    parser.add_argument("--model-version", required=True, help="Concrete approved MLflow version")
    parser.add_argument("--tracking-uri", default=os.environ.get("MLFLOW_TRACKING_URI", "http://127.0.0.1:5000"))
    parser.add_argument("--config", type=Path, default=Path("config/model.yaml"))
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--metrics-dir", type=Path, default=Path("outputs/monitoring/metrics"))
    parser.add_argument("--monitor-name", default="course-withdrawal")
    parser.add_argument("--latency-limit", type=float, default=1.0, help="Maximum scoring time per batch in seconds")
    args = parser.parse_args()
    summary = run_batch(
        args.input, model_version=args.model_version, tracking_uri=args.tracking_uri,
        config_path=args.config, report_path=args.report, metrics_dir=args.metrics_dir,
        monitor_name=args.monitor_name, latency_limit=args.latency_limit, outcomes_path=args.outcomes,
    )
    print(json.dumps(summary, sort_keys=True))
    return 2 if summary["status"] == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
