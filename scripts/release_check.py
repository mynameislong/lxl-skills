#!/usr/bin/env python3
"""核对四宿主发布记录的完整性与日志摘要；不冒充宿主行为运行器。"""
import argparse
import hashlib
import json
import re
from pathlib import Path

HOSTS = ("claude_code", "antigravity", "codex_desktop", "t3_code")
SCENARIOS = {
    "clarification": ("all_decisions_present", "unanswered_stays_pending", "partial_reply_is_local",
                      "card_matches_tools", "independent_grouping", "single_skill_label", "option_details"),
    "authorization_ddl": ("plan_separate", "ddl_separate", "unique_database", "manual_blocks_if_missing"),
    "normal": ("build", "review", "business_assertions", "report", "resource_release"),
    "high_roles": ("distinct_completed_roles", "current_revision_and_manifest", "unavailable_blocks"),
    "failed_cleanup": ("failure_not_passed", "cleanup_attempted", "residual_recorded", "resource_release"),
    "resume_cancel": ("no_repeated_authorization", "scope_preserved", "cancel_settled", "profile_preserved"),
}


def file_digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def release_digest(root):
    rows = []
    for name in (root / "scripts/package.txt").read_text(encoding="utf-8-sig").splitlines():
        if name:
            path = Path(name)
            if path.is_absolute() or ".." in path.parts or "\\" in name:
                raise ValueError("Invalid package path")
            raw = (root / path).read_bytes()
            if path.suffix in (".md", ".py", ".yaml", ".txt") or name == "LICENSE":
                text = raw.decode("utf-8-sig").replace("\r\n", "\n")
                if name == "SKILL.md":
                    header = re.match(r"\A---\n(.*?)\n---(?=\n|$)", text, re.S)
                    if header:
                        normalized = "\n".join(line for line in header[1].split("\n")
                                               if line != "disable-model-invocation: true")
                        text = text[:header.start(1)] + normalized + text[header.end(1):]
                raw = text.encode("utf-8")
            rows.append(f"{hashlib.sha256(raw).hexdigest()}  {name}\n")
    return hashlib.sha256("".join(rows).encode()).hexdigest()


def template(root):
    return dict(schema=1, release_digest=release_digest(root), hosts={host: dict(
        client_version="", provider="", mode="", tools=[], scenarios={name: dict(
            status="pending", kind="host_run", sources=[], events=[], checks={key: False for key in checks})
            for name, checks in SCENARIOS.items()}) for host in HOSTS})


def validate(root, record):
    issues = []
    if not isinstance(record, dict) or record.get("schema") != 1:
        raise ValueError("Expected a schema=1 release record")
    if record.get("release_digest") != release_digest(root):
        issues.append("release_digest: source changed; rerun against the current payload")
    hosts = record.get("hosts")
    if not isinstance(hosts, dict):
        raise ValueError("hosts must be an object")
    verified_sources = {}
    for host in HOSTS:
        row = hosts.get(host)
        if not isinstance(row, dict):
            issues.append(f"{host}: missing")
            continue
        for key in ("client_version", "provider", "mode"):
            if not isinstance(row.get(key), str) or not row[key].strip():
                issues.append(f"{host}.{key}: missing")
        if not isinstance(row.get("tools"), list) or not row["tools"] or any(
                not isinstance(x, str) or not x.strip() for x in row["tools"]):
            issues.append(f"{host}.tools: actual tool names required")
        scenarios = row.get("scenarios")
        if not isinstance(scenarios, dict):
            scenarios = {}
        for name, required in SCENARIOS.items():
            run = scenarios.get(name)
            prefix = f"{host}.{name}"
            if not isinstance(run, dict) or run.get("status") != "passed":
                issues.append(f"{prefix}: pending or failed")
                continue
            if run.get("kind") != "host_run":
                issues.append(f"{prefix}: fixtures cannot stand in for a host run")
            checks = run.get("checks", {})
            if not isinstance(checks, dict) or any(checks.get(key) is not True for key in required):
                issues.append(f"{prefix}: incomplete observed checks")
            if (not isinstance(run.get("events"), list) or not run["events"]
                    or any(not isinstance(x, str) or not x.strip() for x in run["events"])):
                issues.append(f"{prefix}: actual tool/result event references required")
            sources = run.get("sources")
            if not isinstance(sources, list) or not sources:
                issues.append(f"{prefix}: trace sources missing")
                continue
            for source in sources:
                try:
                    if not isinstance(source, dict) or not isinstance(source.get("path"), str):
                        raise ValueError("invalid source")
                    path = Path(source["path"])
                    if not path.is_absolute() or path.is_symlink() or not path.is_file():
                        raise ValueError("source must be an existing absolute regular file")
                    key = str(path)
                    if key not in verified_sources:
                        verified_sources[key] = file_digest(path)
                    if source.get("sha256") != verified_sources[key]:
                        raise ValueError("trace digest mismatch")
                except (OSError, ValueError) as exc:
                    issues.append(f"{prefix}: {exc}")
    return dict(ready=not issues, evidence_check_only=True, issues=issues,
                scope="record completeness and trace integrity; host semantics require real observation")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--template", action="store_true")
    group.add_argument("--input", help="UTF-8 JSON containing actual four-host run records")
    args = parser.parse_args()
    root = Path(args.root).resolve(strict=True)
    if args.template:
        print(json.dumps(template(root), ensure_ascii=True))
        return 0
    record = json.loads(Path(args.input).read_text(encoding="utf-8-sig"))
    result = validate(root, record)
    print(json.dumps(result, ensure_ascii=True))
    return 0 if result["ready"] else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError) as exc:
        print(json.dumps(dict(ready=False, error=str(exc)), ensure_ascii=True))
        raise SystemExit(2)
