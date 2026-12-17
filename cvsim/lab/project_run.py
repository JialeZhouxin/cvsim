"""Project-level run preparation (P4A A2, reused by P4B)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from cvsim.lab.network_run import PreparedRun, prepare_run
from cvsim.tdm.hierarchy import FlatProject, flatten_project
from cvsim.tdm.project_io import ProjectDesign, parse_project

__all__ = [
    "PreparedProject",
    "prepare_project_run",
    "summarize_prepared_project",
]


def _hash_payload(payload: Any) -> str:
    text = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class PreparedProject:
    """Flattened project plus the validated P3 :class:`PreparedRun`."""

    project: ProjectDesign
    flat: FlatProject
    prepared: PreparedRun
    overrides: Mapping[str, Any] = field(default_factory=dict)
    model_choices: Mapping[str, Any] = field(default_factory=dict)
    machine: Any = None
    identity: str = ""
    setting_identities: tuple[dict[str, Any], ...] = ()
    diagnostics: tuple[dict[str, Any], ...] = ()

    @property
    def design(self) -> Any:
        return self.flat.design

    @property
    def fingerprint(self) -> str:
        return self.prepared.fingerprint

    def to_summary(self) -> dict[str, Any]:
        return summarize_prepared_project(self)


def prepare_project_run(
    project: ProjectDesign | Mapping[str, Any],
    settings: Mapping[str, Any] | None = None,
    *,
    overrides: Mapping[str, Any] | None = None,
    model_choices: Mapping[str, Any] | None = None,
    machine: Any = None,
) -> PreparedProject:
    """Flatten a project and validate it through the existing P3 prepare path.

    All validation, budget checks and compilation stay inside
    :func:`cvsim.lab.network_run.prepare_run`; this adapter only supplies the
    flattened design and records provenance/identities.
    """

    parsed = project if isinstance(project, ProjectDesign) else parse_project(project)
    flat = flatten_project(
        parsed, overrides=overrides, model_choices=model_choices
    )
    prepared = prepare_run(flat.design, settings)
    setting_identities = tuple(
        {
            "name": run.name,
            "mode": run.mode,
            "history": run.history,
            "plan_version": run.plan_version,
            "config_version": run.config_version,
            "query_version": run.query_version,
            "warmup_slots": run.warmup_slots,
            "acquisition_slots": run.acquisition_slots,
            "total_slots": run.total_slots,
        }
        for run in prepared.setting_runs
    )
    identity_payload = {
        "project_design_id": parsed.design_id,
        "project_revision": parsed.revision,
        "prepared_fingerprint": prepared.fingerprint,
        "settings": dict(prepared.settings),
        "setting_identities": list(setting_identities),
        "model_choices": {
            key: value.get("actual_model")
            for key, value in flat.model_choices.items()
        },
        "machine": machine.identity if hasattr(machine, "identity") else None,
    }
    identity = _hash_payload(identity_payload)
    diagnostics = tuple(dict(item) for item in flat.diagnostics)
    return PreparedProject(
        project=parsed,
        flat=flat,
        prepared=prepared,
        overrides=dict(overrides or {}),
        model_choices=dict(model_choices or {}),
        machine=machine,
        identity=identity,
        setting_identities=setting_identities,
        diagnostics=diagnostics,
    )


def summarize_prepared_project(prepared_project: PreparedProject) -> dict[str, Any]:
    """JSON-safe summary for the project validation endpoint."""

    if not isinstance(prepared_project, PreparedProject):
        raise TypeError("summarize_prepared_project expects PreparedProject")
    from cvsim.lab.network_run import summarize_prepared

    summary = summarize_prepared(prepared_project.prepared)
    summary.update(
        {
            "project_identity": prepared_project.identity,
            "project_schema": prepared_project.project.schema,
            "project_revision": prepared_project.project.revision,
            "expansion": dict(prepared_project.flat.expansion),
            "source_map": prepared_project.flat.source_map.to_dict(),
            "port_dependencies": prepared_project.flat.dependency_records(),
            "parameter_sources": list(prepared_project.flat.parameter_sources),
            "model_choices": {
                key: _json_safe(value)
                for key, value in prepared_project.flat.model_choices.items()
            },
            "diagnostics": list(prepared_project.diagnostics),
            "setting_identities": list(prepared_project.setting_identities),
            "definitions": [
                {
                    "definition_id": item.definition_id,
                    "version": item.version,
                    "content_hash": item.content_hash,
                }
                for item in prepared_project.project.definitions
            ],
        }
    )
    return summary


def _json_safe(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value
