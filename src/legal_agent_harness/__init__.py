"""Legal agent calibration harness (stdlib-only).

Пакет для калибровки агентов извлечения правовой информации на наборе
экспертно-проверенных кейсов. Все компоненты работают локально, без сети.
"""

from .core import (
    AGENT_TASK_FIELDS,
    CaseValidationError,
    HarnessError,
    Redactor,
    RunEvent,
    RunResult,
    ResponseValidationError,
    build_agent_task,
    load_cases,
    load_responses,
    redact,
    run_case,
    validate_case,
    validate_temporal_consistency,
    validate_response,
    EVENTS,
    FINAL_ALWAYS_NEEDS_EXPERT_APPROVAL,
)
from .graph import GraphValidationError, validate_graph
from .calibration import (
    CalibrationError,
    analyze_records,
    analyze_sessions,
    cases_from_records,
    load_calibration_records,
    normalize_record,
    record_to_case,
    render_insights,
)
from .audit import audit_record, audit_records, render_audit_report, render_date_review
from .documents import (
    Document,
    DocumentError,
    DocumentRef,
    SUPPORTED_EXTENSIONS,
    discover_documents,
    load_document,
    load_documents,
    read_text,
    text_from_bytes,
)
from .adapters import (
    Adapter,
    AdapterError,
    LocalProcessAdapter,
    ReplayAdapter,
    get_adapter,
)
from .validation_app import build_cases

__all__ = [
    "AGENT_TASK_FIELDS",
    "CaseValidationError",
    "HarnessError",
    "GraphValidationError",
    "Redactor",
    "RunEvent",
    "RunResult",
    "ResponseValidationError",
    "build_agent_task",
    "build_cases",
    "CalibrationError",
    "Document",
    "DocumentError",
    "DocumentRef",
    "SUPPORTED_EXTENSIONS",
    "analyze_records",
    "analyze_sessions",
    "audit_record",
    "audit_records",
    "cases_from_records",
    "discover_documents",
    "load_calibration_records",
    "load_document",
    "load_documents",
    "normalize_record",
    "read_text",
    "record_to_case",
    "render_audit_report",
    "render_date_review",
    "render_insights",
    "text_from_bytes",
    "load_cases",
    "load_responses",
    "redact",
    "run_case",
    "validate_case",
    "validate_graph",
    "validate_temporal_consistency",
    "validate_response",
    "EVENTS",
    "FINAL_ALWAYS_NEEDS_EXPERT_APPROVAL",
    "Adapter",
    "AdapterError",
    "LocalProcessAdapter",
    "ReplayAdapter",
    "get_adapter",
]

__version__ = "0.1.0"
