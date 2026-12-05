"""Check the real Prometheus, Alertmanager and Grafana stack with assessment metrics."""

from __future__ import annotations

import argparse
import base64
import json
import os
import socket
import subprocess
import time
import uuid
from contextlib import ExitStack
from pathlib import Path
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
EXPECTED = {
    ("DropoutBatchFailed", "invalid"),
    ("DropoutScoringSlow", "slow"),
    ("DropoutFeatureDrift", "drift"),
    ("DropoutRecallLow", "low-recall"),
}
EXPECTED_GRAFANA_PANELS = {
    1: "timeseries",
    2: "timeseries",
    3: "timeseries",
    4: "timeseries",
    5: "timeseries",
    10: "stat",
    11: "stat",
    12: "stat",
    13: "stat",
    14: "barchart",
    15: "histogram",
}


def get_json(port: int, path: str, *, password: str | None = None):
    headers = {}
    if password is not None:
        token = base64.b64encode(f"admin:{password}".encode()).decode()
        headers["Authorization"] = f"Basic {token}"
    request = Request(f"http://127.0.0.1:{port}{path}", headers=headers)
    with urlopen(request, timeout=3) as response:
        return json.load(response)


def verify(evidence: Path) -> None:
    metrics = evidence / "metrics"
    if not (metrics / "healthy.prom").is_file():
        raise ValueError(f"missing assessment metrics in {metrics}")
    with ExitStack() as stack:
        listeners = [stack.enter_context(socket.socket()) for _ in range(3)]
        for listener in listeners:
            listener.bind(("127.0.0.1", 0))
        prometheus_port, alertmanager_port, grafana_port = [listener.getsockname()[1] for listener in listeners]
    password = uuid.uuid4().hex
    env = {
        **os.environ,
        "DROPOUT_METRICS_DIR": str(metrics),
        "DROPOUT_PROMETHEUS_PORT": str(prometheus_port),
        "DROPOUT_ALERTMANAGER_PORT": str(alertmanager_port),
        "DROPOUT_ALERTMANAGER_CONFIG": str(ROOT / "monitoring/alertmanager.yml"),
        "DROPOUT_GRAFANA_PORT": str(grafana_port),
        "DROPOUT_GRAFANA_PASSWORD": password,
    }
    env.pop("COMPOSE_PROFILES", None)
    compose = [
        "docker", "compose", "--file", str(ROOT / "compose.monitoring.yaml"),
        "--project-name", f"dropout-monitoring-test-{uuid.uuid4().hex[:8]}",
    ]
    try:
        subprocess.run([*compose, "up", "-d"], cwd=ROOT, env=env, check=True)
        firing, delivered = set(), set()
        for _ in range(45):
            try:
                prometheus = get_json(prometheus_port, "/api/v1/alerts")["data"]["alerts"]
                received = get_json(alertmanager_port, "/api/v2/alerts")
                dashboard = get_json(grafana_port, "/api/dashboards/uid/course-withdrawal", password=password)
                source = get_json(grafana_port, "/api/datasources/uid/course-withdrawal-prometheus", password=password)
                benchmark_source = get_json(
                    grafana_port, "/api/datasources/uid/profassist-browser-benchmark", password=password
                )
            except OSError:
                time.sleep(2)
                continue
            firing = {(alert["labels"]["alertname"], alert["labels"].get("monitor")) for alert in prometheus
                      if alert["state"] == "firing"}
            delivered = {(alert["labels"]["alertname"], alert["labels"].get("monitor")) for alert in received}
            if firing == delivered == EXPECTED:
                break
            time.sleep(2)
        else:
            raise RuntimeError(f"monitoring checks timed out; firing={sorted(firing)}, received={sorted(delivered)}")

        panel_types = {panel["id"]: panel["type"] for panel in dashboard["dashboard"]["panels"]}
        if (
            not EXPECTED_GRAFANA_PANELS.items() <= panel_types.items()
            or source["url"] != "http://prometheus:9090"
            or benchmark_source["type"] != "grafana-testdata-datasource"
        ):
            raise RuntimeError("Grafana did not provision the expected panels and datasources")
        proof = {
            "status": "verified",
            "alerts": [{"name": name, "scenario": scenario} for name, scenario in sorted(EXPECTED)],
            "healthy_batch_fired_alerts": False,
            "delivered_to": "local Alertmanager",
            "grafana_dashboard": dashboard["dashboard"]["title"],
        }
        (evidence / "monitoring-verification.json").write_text(json.dumps(proof, indent=2) + "\n")
        print(json.dumps(proof))
    finally:
        subprocess.run([*compose, "down", "--volumes"], cwd=ROOT, env=env, check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", required=True, type=Path)
    verify(parser.parse_args().evidence.resolve())
