from __future__ import annotations

import copy

import pytest

from scripts.check_observability import validate, validate_rule_document


def test_checked_in_observability_contract_is_complete():
    validate()


def test_observability_contract_rejects_missing_integrity_alert():
    from scripts.check_observability import _load, RULES_PATH

    document = copy.deepcopy(_load(RULES_PATH))
    for group in document["spec"]["groups"]:
        group["rules"] = [
            rule
            for rule in group["rules"]
            if rule["alert"] != "ReportFlowAuditWriteFailure"
        ]
    with pytest.raises(ValueError, match="required alerts missing"):
        validate_rule_document(document)


def test_observability_contract_rejects_missing_image_cleanup_alert():
    from scripts.check_observability import _load, RULES_PATH

    document = copy.deepcopy(_load(RULES_PATH))
    for group in document["spec"]["groups"]:
        group["rules"] = [
            rule
            for rule in group["rules"]
            if rule["alert"] != "ReportFlowImageAssetCleanupFailure"
        ]
    with pytest.raises(ValueError, match="required alerts missing"):
        validate_rule_document(document)

def test_observability_contract_rejects_missing_api_dependency_alert():
    from scripts.check_observability import _load, RULES_PATH

    document = copy.deepcopy(_load(RULES_PATH))
    for group in document["spec"]["groups"]:
        group["rules"] = [
            rule
            for rule in group["rules"]
            if rule["alert"] != "ReportFlowApiDependenciesUnavailable"
        ]
    with pytest.raises(ValueError, match="required alerts missing"):
        validate_rule_document(document)


def test_observability_contract_rejects_missing_idempotency_window_alert():
    from scripts.check_observability import _load, RULES_PATH

    document = copy.deepcopy(_load(RULES_PATH))
    for group in document["spec"]["groups"]:
        group["rules"] = [
            rule
            for rule in group["rules"]
            if rule["alert"] != "ReportFlowIdempotencyDualWriteWindowExpired"
        ]
    with pytest.raises(ValueError, match="required alerts missing"):
        validate_rule_document(document)
