"""P8.8 iter11 gap tests for experiment_api helpers and experiment_export/analysis edges."""

from __future__ import annotations

import pytest

from cvsim.lab.experiment_api import (
    _ApiError,
    _content_disposition,
    _json_safe,
    _reject_forbidden,
    _require_mapping,
    _status_for_code,
)


def test_experiment_api_helpers_forbidden_mapping_and_content_disposition() -> None:
    assert _status_for_code("unknown_experiment") == 404
    assert _status_for_code("head_conflict") == 409
    assert _json_safe({"z": [1 + 2j]}) == {"z": [{"re": 1.0, "im": 2.0}]}

    # Forbidden keys inside design/project are skipped; elsewhere rejected.
    _reject_forbidden({"design": {"seed": 1}}, skip_design=True)
    with pytest.raises(_ApiError) as exc:
        _reject_forbidden([{"payload": {"db_path": "/tmp/x"}}])
    assert exc.value.code == "forbidden_field"

    with pytest.raises(_ApiError) as exc:
        _require_mapping("not-a-dict", allowed={"a"})
    assert exc.value.code == "invalid_request"
    with pytest.raises(_ApiError) as exc:
        _require_mapping({"b": 1}, allowed={"a"})
    assert exc.value.code == "invalid_request"
    assert _require_mapping({"a": 1}, allowed={"a"}) == {"a": 1}

    header = _content_disposition('报告/"test".csv')
    assert "attachment; filename=" in header
    assert "filename*=UTF-8''" in header
