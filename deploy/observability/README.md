# ReportFlow observability baseline

`prometheus-rules.yaml` is an optional Prometheus Operator `PrometheusRule`; it is kept outside the base Kustomization because clusters without the CRD must still deploy ReportFlow.

Before applying it:

1. Label the Prometheus namespace with `reportflow.network/metrics=true` so NetworkPolicy permits API port 9091 and Worker port 9090 scrapes. The API business port 8000 remains reachable only from the labeled ingress namespace.
2. Run `python scripts/check_observability.py`; in the target platform also run `promtool check rules deploy/observability/prometheus-rules.yaml` or the Operator admission equivalent.
3. Apply `kubectl apply -f deploy/observability/prometheus-rules.yaml`.
4. Route warning/critical severities to the owning team and replace the repository-relative runbook annotation with the hosted Runbook URL if the alert manager requires absolute URLs.

Production and staging expose API metrics on the dedicated `REPORTFLOW_API_METRICS_PORT` (default 9091), not through the business API route. Run one API process per container and scale with Pod replicas so every process can bind its own metrics port. Development keeps the same-origin `/metrics` route for local diagnostics.

The checked-in thresholds are launch baselines, not measured SLOs. Recalibrate them only from staging/production traffic while preserving process-missing, source-rate-limit-saturation, HTTP upload-boundary/invalid-Host, API/Worker dependency-readiness, generation-capacity, artifact-download-capacity, artifact-download-integrity, dead-letter, audit/security-event, outbox, retention-cleanup lease/claim fencing, image-retention-cleanup, and artifact-write-integrity alerts.
