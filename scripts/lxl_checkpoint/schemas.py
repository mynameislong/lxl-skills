"""跨模块共享的核心数据结构 TypedDict 定义（仅依赖 Python 3.11+ 标准库 typing）。"""
from __future__ import annotations

from typing import Any, Literal, NotRequired, TypedDict

RouteKind = Literal["L1", "L2"]
BaselineKind = Literal["git", "non_git"]
VerificationGoal = Literal["business", "probe", "artifact"]
CaseMode = Literal["read_only", "write_isolated", "shared_fixture", "dependent"]
StageName = Literal[
    "authorized",
    "requirement_reviewing",
    "awaiting_confirmation",
    "implementing",
    "reviewing",
    "test_preparation",
    "test_reviewing",
    "verifying",
    "blocked",
    "completed",
    "cancelled",
]


class ManifestFileMeta(TypedDict):
    path: str
    sha256: str
    count: NotRequired[int]
    bytes: NotRequired[int]


class ManifestMeta(TypedDict):
    baseline: ManifestFileMeta
    current: ManifestFileMeta


class AuthorizationScope(TypedDict):
    files: list[str]
    side_effects: NotRequired[list[str]]


class ConfirmationRecord(TypedDict):
    plan_source: str
    decisions: list[dict[str, Any]]
    ddl: dict[str, Any]


class StageEvidenceRow(TypedDict):
    stage: str
    next_status: str
    result: str
    summary: str
    basis: list[str]
    rules_read: list[dict[str, Any]]
    requirement_revision: int
    manifest_sha256: str
    timestamp: str
    review_mode: NotRequired[str | None]
    quality: NotRequired[str]
    executor: NotRequired[str]
    source: NotRequired[str]
    execution: NotRequired[dict[str, Any]]
    cause: NotRequired[str]
    new_evidence: NotRequired[str]
    approval: NotRequired[str]


class StateDict(TypedDict):
    state_version: int
    task_id: str
    status: StageName
    route: RouteKind
    project_root: str
    scan_root: str
    baseline_type: BaselineKind
    branch: str | None
    baseline_head: str | None
    baseline_dirty_files: list[str]
    untracked_files: list[str]
    planned_files: list[str]
    changed_files: list[str]
    manifest_meta: ManifestMeta
    requirement_revision: int
    test_code_changed: bool | Literal["unknown"]
    authorization_scope: AuthorizationScope
    authorization_text: str
    retry_counts: dict[str, int]
    next_action: str
    generation: int
    stage_evidence: list[StageEvidenceRow]
    blocked_from: str | None
    compact: NotRequired[bool]
    review_risk: NotRequired[str]
    verification_goal: NotRequired[VerificationGoal]
    evidence_version: NotRequired[int]
    confirmation: NotRequired[ConfirmationRecord]
    project_requirements: NotRequired[list[dict[str, Any]]]
    acceptance_ids: NotRequired[list[str]]
    pending_renewal: NotRequired[bool]
    cancel_cleanup: NotRequired[dict[str, Any]]
    baseline_acknowledgements: NotRequired[list[dict[str, Any]]]


class AuthConfig(TypedDict):
    url: str
    extract: dict[str, str]
    method: NotRequired[Literal["GET", "POST"]]
    headers: NotRequired[dict[str, str]]
    body: NotRequired[Any]
    timeout_seconds: NotRequired[int]
    noproxy: NotRequired[bool]


class ExpectedSpec(TypedDict, total=False):
    status: int | list[int]
    empty_body: bool
    text_contains: list[str]
    text_not_contains: list[str]
    not_null: list[str]
    json_equals: dict[str, Any]
    lists: dict[str, Any]
    lengths: dict[str, Any]
    order: dict[str, Any]
    exit_code: int


class HttpCaseSpec(TypedDict):
    id: str
    acceptance_id: str
    name: str
    mode: CaseMode
    method: str
    path: str
    expected: ExpectedSpec
    headers: NotRequired[dict[str, str]]
    body: NotRequired[Any]
    depends_on: NotRequired[list[str]]
    extract: NotRequired[dict[str, str]]
    timeout_seconds: NotRequired[int]
    data_writes: NotRequired[bool]
    fixture_fix_reason: NotRequired[str]


class HttpCleanupSpec(TypedDict):
    id: str
    method: str
    path: str
    expected: ExpectedSpec
    headers: NotRequired[dict[str, str]]
    body: NotRequired[Any]
    depends_on: NotRequired[list[str]]
    run_if_passed: NotRequired[list[str]]
    run_if_extracted: NotRequired[list[str]]
    verify: NotRequired[dict[str, Any]]
    timeout_seconds: NotRequired[int]


class SuiteSpec(TypedDict):
    base_url: str
    config_source: str
    report: str
    cases: list[HttpCaseSpec]
    task_id: NotRequired[str]
    requirement_revision: NotRequired[int]
    auth: NotRequired[AuthConfig]
    cleanup: NotRequired[list[HttpCleanupSpec]]
    redact: NotRequired[list[str]]
    noproxy: NotRequired[bool]
    timeout_seconds: NotRequired[int]
    batch_timeout_seconds: NotRequired[int]
    incremental: NotRequired[bool]
    report_sha256: NotRequired[str]
    allow_large_suite: NotRequired[bool]
    delivery: NotRequired[str]
    fixture_fix_reason: NotRequired[str]


class HttpCaseRow(TypedDict):
    case_id: str
    acceptance_id: str
    name: str
    result: Literal["passed", "failed", "skipped"]
    checks: list[dict[str, Any]]
    response: str
    elapsed_ms: float | int
    status: NotRequired[int | None]
    exit_code: NotRequired[int]
    stderr: NotRequired[str]
    reason: NotRequired[str]
    request: NotRequired[str]
    command: NotRequired[str]
    selected: NotRequired[dict[str, Any]]


class HttpSuiteResult(TypedDict):
    result: Literal["passed", "failed"]
    report: str
    report_sha256: str
    passed: int
    failed: int
    skipped: int
    cleanup_passed: int
    cleanup_failed: int
    cleanup_pending: int
    data_cleanup: str


class AuxCmdResult(TypedDict):
    exit_code: int
    ok: bool
    stdout: str
    stderr: str
    _json: NotRequired[Any]


class ServiceVerifySpec(TypedDict, total=False):
    root: str
    cwd: str
    task_id: str
    requirement_revision: int
    start_cmd: str | list[str]
    build_cmd: str | list[str]
    setup_cmd: str | list[str]
    verify_cmd: str | list[str]
    cleanup_cmd: str | list[str]
    ready_url: str
    ports: list[int]
    cases: list[dict[str, Any]]
    http_suite: dict[str, Any]
    timeout: float
    ready_timeout: float
    setup_timeout: float
    verify_timeout: float
    cleanup_timeout: float
    env: dict[str, str]
    dotnet_env: dict[str, str]
    data_writes: bool


class ServiceVerifyResult(TypedDict, total=False):
    ok: bool
    result: str
    final_result: str
    started: bool
    ready: bool
    stop_method: str
    ports_released: bool
    data_cleanup: str
    failures: list[str]
    cases: list[dict[str, Any]] | None
    http_suite: dict[str, Any] | None
    verify_cmd: AuxCmdResult | None
    cleanup_cmd: AuxCmdResult | None
    verification_sources: list[str]
    timing_ms: dict[str, float]
