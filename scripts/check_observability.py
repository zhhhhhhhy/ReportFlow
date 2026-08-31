#!/usr/bin/env python3
"""Validate ReportFlow scrape and Prometheus alerting contracts."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
RULES_PATH = ROOT / "deploy/observability/prometheus-rules.yaml"
API_DEPLOYMENT_PATH = ROOT / "deploy/kubernetes/base/api-deployment.yaml"
NETWORK_POLICY_PATH = ROOT / "deploy/kubernetes/base/network-policy.yaml"

REQUIRED_ALERTS = {
    "ReportFlowApiMetricsMissing",
    "ReportFlowApiHigh5xxRate",
    "ReportFlowApiDependenciesUnavailable",
    "ReportFlowApiP95LatencyHigh",
    "ReportFlowRateLimitSourceSaturation",
    "ReportFlowHttpBoundarySaturation",
    "ReportFlowInvalidHostFlood",
    "ReportFlowIdentityProviderUnavailable",
    "ReportFlowLlmCircuitFallbacks",
    "ReportFlowIdempotencyDualWriteWindowExpiring",
    "ReportFlowIdempotencyDualWriteWindowExpired",
    "ReportFlowWorkerMetricsMissing",
    "ReportFlowWorkerDependenciesUnavailable",
    "ReportFlowGenerationQueueBacklog",
    "ReportFlowGenerationPendingHigh",
    "ReportFlowGenerationOldestJobStale",
    "ReportFlowDeadLetterPresent",
    "ReportFlowOutboxStuck",
    "ReportFlowGenerationFinalFailure",
    "ReportFlowGenerationLeaseLost",
    "ReportFlowDocumentRenderTimeout",
    "ReportFlowGenerationCapacityRejectionsHigh",
    "ReportFlowArtifactDownloadCapacityRejected",
    "ReportFlowArtifactDownloadIntegrityFailure",
    "ReportFlowAuditWriteFailure",
    "ReportFlowSecurityEventWriteFailure",
    "ReportFlowArtifactRollbackFailure",
    "ReportFlowArtifactCleanupFailure",
    "ReportFlowRetentionCleanupLeaseFailure",
    "ReportFlowRetentionCleanupClaimLost",
    "ReportFlowImageAssetCleanupFailure",
}
KNOWN_METRICS = {
    "reportflow_process_info",
    "reportflow_worker_dependency_ready",
    "reportflow_http_requests_total",
    "reportflow_http_request_duration_seconds_bucket",
    "reportflow_api_dependency_ready",
    "reportflow_rate_limit_rejections_total",
    "reportflow_http_boundary_rejections_total",
    "reportflow_authentication_failures_total",
    "reportflow_llm_refiner_requests_total",
    "reportflow_idempotency_dual_write_deadline_seconds",
    "reportflow_generation_queue_depth",
    "reportflow_generation_queue_pending",
    "reportflow_generation_oldest_active_age_seconds",
    "reportflow_generation_dead_letter_depth",
    "reportflow_outbox_pending",
    "reportflow_generation_jobs_total",
    "reportflow_generation_lease_events_total",
    "reportflow_document_render_total",
    "reportflow_generation_capacity_rejections_total",
    "reportflow_artifact_downloads_total",
    "reportflow_audit_write_failures_total",
    "reportflow_security_event_write_failures_total",
    "reportflow_artifact_write_rollback_total",
    "reportflow_artifact_cleanup_total",
    "reportflow_image_asset_cleanup_total",
}
METRIC_PATTERN = re.compile(r"reportflow_[a-z0-9_]+")


class UniqueLoader(yaml.SafeLoader):
    pass


def _construct_mapping(loader, node, deep=False):
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise ValueError(f"duplicate YAML key: {key}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


UniqueLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_mapping,
)


def _load(path: Path) -> dict:
    try:
        value = yaml.load(path.read_text(encoding="utf-8"), Loader=UniqueLoader)
    except (OSError, yaml.YAMLError, ValueError) as exc:
        raise ValueError(f"invalid YAML: {path}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"YAML document must be a mapping: {path}")
    return value


def validate_rule_document(document: dict) -> None:
    if document.get("apiVersion") != "monitoring.coreos.com/v1" or document.get("kind") != "PrometheusRule":
        raise ValueError("observability rules must be a monitoring.coreos.com/v1 PrometheusRule")
    groups = document.get("spec", {}).get("groups")
    if not isinstance(groups, list) or not groups:
        raise ValueError("PrometheusRule must contain groups")
    alerts: set[str] = set()
    referenced_metrics: set[str] = set()
    for group in groups:
        rules = group.get("rules") if isinstance(group, dict) else None
        if not isinstance(rules, list) or not rules:
            raise ValueError("every PrometheusRule group must contain rules")
        for rule in rules:
            if not isinstance(rule, dict):
                raise ValueError("Prometheus rule must be a mapping")
            alert = rule.get("alert")
            expression = rule.get("expr")
            if not isinstance(alert, str) or not alert.startswith("ReportFlow"):
                raise ValueError("alert name must start with ReportFlow")
            if alert in alerts:
                raise ValueError(f"duplicate alert: {alert}")
            if not isinstance(expression, str) or not expression.strip():
                raise ValueError(f"alert has no expression: {alert}")
            severity = (rule.get("labels") or {}).get("severity")
            if severity not in {"warning", "critical"}:
                raise ValueError(f"alert has invalid severity: {alert}")
            annotations = rule.get("annotations") or {}
            if not annotations.get("summary") or not annotations.get("runbook"):
                raise ValueError(f"alert lacks summary/runbook annotations: {alert}")
            alerts.add(alert)
            referenced_metrics.update(METRIC_PATTERN.findall(expression))
    missing = REQUIRED_ALERTS - alerts
    if missing:
        raise ValueError(f"required alerts missing: {sorted(missing)}")
    unknown = referenced_metrics - KNOWN_METRICS
    if unknown:
        raise ValueError(f"alert rules reference unknown ReportFlow metrics: {sorted(unknown)}")


def validate() -> None:
    validate_rule_document(_load(RULES_PATH))
    deployment = _load(API_DEPLOYMENT_PATH)
    annotations = deployment.get("spec", {}).get("template", {}).get("metadata", {}).get("annotations", {})
    expected = {
        "prometheus.io/scrape": "true",
        "prometheus.io/path": "/metrics",
        "prometheus.io/port": "9091",
    }
    if any(annotations.get(key) != value for key, value in expected.items()):
        raise ValueError("API Deployment lacks the Prometheus scrape contract")
    network_policy = NETWORK_POLICY_PATH.read_text(encoding="utf-8")
    if 'reportflow.network/metrics: "true"' not in network_policy or "port: 9091" not in network_policy:
        raise ValueError("NetworkPolicy does not isolate the API metrics port")


def main() -> None:
    validate()
    print("OBSERVABILITY_POLICY_OK")


if __name__ == "__main__":
    main()
