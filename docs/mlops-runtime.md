# Private model worker runtime

`make demo` builds the private worker from [`mlops/`](../mlops/README.md) in this repository and starts the app with MLflow, Prefect, and Metaflow. The Metaflow viewer reads task metadata from the worker volume at `http://localhost:58324`. Models links to Prefect when a flow run ID is available.

ProfAssist calls the model worker over the Compose-only `backend` network. The
worker listens on port 8081 inside that network; it has no published host port.
`GET /health` is a fixed liveness response. `POST /jobs/{operation}` requires a
bearer token and a version 1 envelope with a UUID `context.job_id`, a matching
`operation`, and object-valued `context` and `payload`. The HTTP shim forwards
that envelope to `python -m profassist_worker OP --input ...
--output ... --work-dir ...` and returns the CLI result. It only allows the
eight operation names implemented by the integration worker.
The worker overwrites `context.tracking_uri` from `MLFLOW_TRACKING_URI` and
sets `context.encoder_dir` to `/app/models/minilm`, so callers cannot choose a
registry endpoint or host path.

The worker writes mode-0600 request and result files to the private
`profassist_worker_data` volume. Each UUID has a stable job directory and each
scope is mapped to a SHA-256-derived directory name. Identical retries return
the stored result; reuse of a UUID with a different envelope is rejected. The
worker returns fixed error messages and does not include CLI stderr or input
data in its HTTP errors. Operations have a configurable 300-second default
timeout. The API service and Prefect runner share the bearer token and URL.
When an assignment has no active release row yet, the API uses the configured
seed as its baseline for scoring, snapshot creation, and training. Set
`PASSAGE_REUSE_MODEL_NAME` and `PASSAGE_REUSE_MODEL_VERSION` to the exact
registered name and concrete version of a worker-verified seed bundle. The
workflow stays unavailable until an active release or verified seed is
configured.

## Build and run

From the repository root, run `python3 scripts/prepare_mlops.py` to build the private worker. Setup uses the pinned Python dependencies in `mlops/` and downloads MiniLM on the first run. It compares all files with the checked-in SHA-256 manifest and verifies an offline CPU embedding before mounting the snapshot read-only. The default local model path is `mlops/models/minilm`. Set `PROFASSIST_MINILM_MODEL_DIR` to reuse a verified snapshot at another path.

Set `PROFASSIST_WORKER_TOKEN` to a private per-deployment token. To score plagiarism with a trained release, configure its concrete registered name and version through `PASSAGE_REUSE_MODEL_NAME` and `PASSAGE_REUSE_MODEL_VERSION`, or select an approved assignment release. Keep registry data and trained artifacts in private storage.

The local example MLflow server is also pinned to 3.18.0 and uses the dedicated
`mlflow` PostgreSQL database plus the `profassist/mlflow` MinIO artifact root.
Worker and Prefect containers receive the internal MLflow URL, S3-compatible
endpoint, and credentials needed for direct artifact access. The API exposes
the MLflow UI at localhost:5000 for local development; worker port 8081 remains
private.

## Runtime checks

Run `make mlops-smoke` to build the Linux worker and submit a synthetic reviewed-dataset snapshot through its real private HTTP server. The check requires Docker and first-run access to the dependency and encoder downloads. It uses no application credentials.

For the transport-only check with a fake CLI:

```sh
python3 private-worker/smoke_test.py
docker compose --profile mlops config --quiet
```

For an actual scoring rehearsal, use only the verified seed release and
synthetic or authorized fixtures. Inspect the worker and Prefect logs for
operation status; the worker volume retains immutable request/result files and
scope-local artifacts for retry and audit. Do not mount Moodle identity exports
or raw student files into the worker image.

## Browser verification

The [integration screenshots](images/mlops-integration/) show a completed
plagiarism scan, a matched passage, a live reviewed-dataset freeze, and the
Students and Models views populated with verified synthetic dropout results.
