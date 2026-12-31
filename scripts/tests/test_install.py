"""Installer, backup, shadow detection, and host sync tests."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from tests.helpers import (
    HTTP_SCRIPT,
    SCRIPT,
    SCRIPTS_DIR,
    SERVICE_SCRIPT,
    advance_to_review,
    checkpoint,
    file_implementation,
    finish_artifact,
    fixture_confirmation,
    fixture_request,
    init_task,
    run_git,
    service_verify,
    transition,
    write,
)


def test_shadow_detection_compatibility():
    """显式授权的忽略项和 Git 已跟踪的构建目录源码都参与判定。"""
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp).resolve()
        run_git(project, "init", "-q")
        write(project / ".gitignore", "private/\n")
        write(project / "src/build/rules.py", "基线规则\n")
        write(project / "src/main.py", "基线入口\n")
        write(project / "private/settings.json", '{"environment":"development"}')
        run_git(project, "add", ".gitignore", "src")
        state = dict(task_id="shadow", status="authorized", route="L1",
                     scan_root=".", baseline_type="git", requirement_revision=1,
                     planned_files=["private/settings.json", "private/new.json"],
                     test_code_changed="unknown",
                     authorization_scope={"files": ["private/settings.json", "private/new.json", "src/main.py"]},
                     authorization_text="核对开发配置和构建规则", retry_counts={})
        checkpoint(project, "init", payload={"state": state})
        path = project / ".lxl-skills/state/shadow.md"
        before = path.read_bytes()
        write(project / "private/settings.json", '{"environment":"test"}')
        write(project / "src/build/rules.py", "修改规则\n")
        normal = checkpoint(project, "check", "shadow")["result"]
        detailed = checkpoint(project, "check", "shadow", extra=["--diagnostics"])["result"]
        diagnostics = detailed.pop("diagnostics")
        assert detailed == normal, (normal, detailed)
        assert normal["changed_since_checkpoint"] == ["private/settings.json", "src/build/rules.py"]
        assert normal["authorization_violations"] == ["src/build/rules.py"]
        assert not normal["manifest_matches_checkpoint"]
        assert {x["path"] for x in diagnostics["shadow_detection"]["paths"]} == {"private/new.json"}
        assert all(value >= 0 for value in diagnostics["timing_ms"].values())
        assert path.read_bytes() == before
        (project / "private/settings.json").unlink()
        deleted = checkpoint(project, "check", "shadow", extra=["--diagnostics"])["result"]
        assert "private/settings.json" in deleted["changed_since_checkpoint"]
        assert path.read_bytes() == before


def test_install_source_aliases_preserve_guards():
    """源码联接可安装和维护，写入目标及包内路径仍拒绝联接。"""
    if os.name != "nt":
        print("SKIP Windows 源码联接安装测试：当前宿主不是 Windows")
        return
    import shutil

    original = SCRIPT.resolve().parents[1]
    package = (original / "scripts/package.txt").read_text(encoding="utf-8").splitlines()
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp).resolve()
        links = []

        def copy_source(destination, omit_references=False):
            for relative in package + ["scripts/install.ps1"]:
                if omit_references and relative.startswith("references/"):
                    continue
                target = destination / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(original / relative, target)

        def junction(path, target):
            quote = lambda value: "'" + str(value).replace("'", "''") + "'"
            result = subprocess.run(["powershell.exe", "-NoProfile", "-Command",
                "$ErrorActionPreference='Stop'\nNew-Item -ItemType Junction -Path "
                + quote(path) + " -Target " + quote(target) + " | Out-Null"],
                capture_output=True, timeout=30)
            assert result.returncode == 0, result.stderr
            links.append(path)

        def run(installer, *arguments, success=True, message=""):
            result = subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(installer), *map(str, arguments)], capture_output=True, timeout=60)
            output = (result.stdout + result.stderr).decode("utf-8", errors="replace")
            assert (result.returncode == 0) is success, output
            assert message in output, output
            return output

        try:
            source = project / "real" / "lxl-skills"
            copy_source(source)
            alias = project / "source-alias"
            parent_alias = project / "parent-alias"
            chain = project / "chain-alias"
            junction(alias, source)
            junction(parent_alias, source.parent)
            junction(chain, alias)
            installer = alias / "scripts/install.ps1"
            run(installer, "-Validate", message="源文件校验通过")
            run(source / "scripts/install.ps1", "-Source", alias, "-Validate")
            run(parent_alias / "lxl-skills/scripts/install.ps1", "-Validate")
            run(chain / "scripts/install.ps1", "-Validate")
            print("PASS source aliases: direct, explicit, ancestor, chain")

            claude, codex = project / "claude-skills", project / "codex-skills"
            options = ["-ClaudeDir", claude, "-CodexDir", codex]
            run(installer, *options)
            marker = dict(line.split("=", 1) for line in
                (claude / "lxl-skills/.lxl-skills-install").read_text(encoding="utf-8").splitlines())
            assert Path(marker["source"]) == source
            assert (codex / "lxl-skills").resolve() != source
            assert (codex / "lxl-skills/.lxl-skills-install").is_file()
            run(installer, *options, "-Doctor")
            write(claude / "lxl-skills/references/intake.md", "drifted")
            run(installer, *options, "-Sync")
            run(installer, *options, "-Doctor")
            backups = list(project.glob("claude-skills.lxl-skills-backups/*/previous/references/intake.md"))
            assert len(backups) == 1 and backups[0].read_text(encoding="utf-8") == "drifted"
            run(installer, *options, "-PruneBackups", "-Keep", "1", "-DryRun")
            print("PASS alias install/doctor/sync/prune: canonical marker, backup preserved")

            protected = project / "protected"
            write(protected / "sentinel.txt", "must survive")
            before = {p.relative_to(protected): p.read_bytes() for p in protected.rglob("*") if p.is_file()}
            target_alias = project / "target-alias"
            junction(target_alias, protected)
            guard_codex = project / "guard-codex"
            run(installer, "-ClaudeDir", target_alias, "-CodexDir", guard_codex,
                success=False, message="路径必须是普通目录")
            junction(project / "guard-skills.lxl-skills-backups", protected)
            run(installer, "-ClaudeDir", project / "guard-skills", "-CodexDir", guard_codex,
                success=False, message="路径必须是普通目录")
            run(installer, "-ClaudeDir", source.parent, "-CodexDir", guard_codex,
                success=False, message="安装路径与技能源码重叠")
            foreign = project / "foreign-skills"
            write(foreign / "lxl-skills/owner.txt", "foreign owner")
            run(installer, "-ClaudeDir", foreign, "-CodexDir", guard_codex, "-Sync",
                success=False, message="已有内容不属于本安装器")
            bad_source = project / "bad-source"
            copy_source(bad_source, omit_references=True)
            junction(bad_source / "references", source / "references")
            run(bad_source / "scripts/install.ps1", "-Validate",
                success=False, message="路径必须是普通目录")
            assert {p.relative_to(protected): p.read_bytes() for p in protected.rglob("*") if p.is_file()} == before
            assert (foreign / "lxl-skills/owner.txt").read_text(encoding="utf-8") == "foreign owner"
            assert not guard_codex.exists() and not (project / "guard-skills").exists()
            print("PASS guards: target link, backup link, overlap, foreign owner, package link; sentinels unchanged")
        finally:
            # 仅移除本临时目录中的联接目录项，避免清理夹具时遍历其目标。
            for link in reversed(links):
                assert link.parent.resolve().is_relative_to(project), link
                if os.path.lexists(link):
                    os.rmdir(link)


def test_install_recovery_diagnostics():
    """只读诊断必须保留未知锁和暂存备份，不触发安装或恢复。"""
    if os.name != "nt":
        print("SKIP Windows 安装诊断：当前宿主不是 Windows")
        return
    installer = SCRIPT.with_name("install.ps1")
    with tempfile.TemporaryDirectory() as temp:
        # CI 的 TEMP 可能是 8.3 短路径，安装器输出长路径；先归一化再断言。
        project = Path(temp).resolve()
        claude = project / "claude-skills"
        codex = project / "codex-skills"
        maintenance = project / "claude-skills.lxl-skills-backups"
        lock_path = maintenance / "install.lock"
        staged = maintenance / "interrupted/new/receipt.txt"
        backup = maintenance / "interrupted/previous/receipt.txt"
        write(lock_path, "未知操作锁，保留现场")
        write(staged, "待核实暂存")
        write(backup, "待核实备份")
        before = {path: path.read_bytes() for path in (lock_path, staged, backup)}
        command = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                   "-File", str(installer), "-Doctor",
                   "-ClaudeDir", str(claude), "-CodexDir", str(codex)]
        result = subprocess.run(command, capture_output=True, check=False, timeout=60)
        output = result.stdout.decode("utf-8", errors="replace")
        assert result.returncode != 0, "缺失安装不能被诊断为健康"
        for expected in (str(lock_path), str(staged.parent), str(backup.parent)):
            assert expected in output, (expected, output, result.stderr)
        assert {path: path.read_bytes() for path in before} == before
        assert not claude.exists() and not codex.exists()


def test_install_backup_folding_and_prune():
    """Doctor 折叠超过 3 条的历史备份；PruneBackups 仅清理合规纯 previous 批次，保留中断现场和未知目录。"""
    if os.name != "nt":
        print("SKIP Windows 备份治理：当前宿主不是 Windows")
        return
    installer = SCRIPT.with_name("install.ps1")
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp).resolve()
        claude = project / "claude-skills"
        codex = project / "codex-skills"
        maint = project / "claude-skills.lxl-skills-backups"
        standard = [
            "20261210T010000Z-11111111aaaaaaaa",
            "20261211T010000Z-22222222bbbbbbbb",
            "20261212T010000Z-33333333cccccccc",
            "20261213T010000Z-44444444dddddddd",
            "20261214T010000Z-55555555eeeeeeee",
        ]
        for name in standard:
            write(maint / name / "previous/marker.txt", name)
        interrupted = maint / "20261215T010000Z-66666666ffffffff"
        write(interrupted / "new/staged.txt", "staged")
        write(interrupted / "previous/prev.txt", "prev")
        foreign = maint / "manual-backup"
        write(foreign / "previous/keep.txt", "keep")

        # Doctor 默认只展示最近 3 条 previous，但展示全部 new，并提示折叠数量
        doc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", str(installer), "-Doctor",
             "-ClaudeDir", str(claude), "-CodexDir", str(codex)],
            capture_output=True, check=False, timeout=60,
        )
        doc_out = doc.stdout.decode("utf-8", errors="replace")
        assert str(interrupted / "new") in doc_out, doc_out
        assert "历史备份未展开" in doc_out, doc_out

        # DryRun 预览不删除任何文件
        dry = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", str(installer), "-PruneBackups", "-Keep", "2", "-DryRun",
             "-ClaudeDir", str(claude), "-CodexDir", str(codex)],
            capture_output=True, check=False, timeout=60,
        )
        assert dry.returncode == 0, dry.stderr.decode("utf-8", errors="replace")
        for name in standard:
            assert (maint / name).exists()

        # 正式清理保留最新 2 份标准批次，删除最旧 3 份，绝不碰中断现场和未知目录
        pruned = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", str(installer), "-PruneBackups", "-Keep", "2",
             "-ClaudeDir", str(claude), "-CodexDir", str(codex)],
            capture_output=True, check=False, timeout=60,
        )
        assert pruned.returncode == 0, pruned.stderr.decode("utf-8", errors="replace")
        for name in standard[:3]:
            assert not (maint / name).exists(), f"应清理旧备份 {name}"
        for name in standard[3:]:
            assert (maint / name).exists(), f"应保留最新备份 {name}"
        assert (interrupted / "new/staged.txt").exists() and (interrupted / "previous/prev.txt").exists()
        assert (foreign / "previous/keep.txt").exists()


def test_install_antigravity_sync_and_doctor():
    """验证 install.ps1 对 Antigravity 副本的安装、Doctor 体检、变更检测与 Sync 同步。"""
    if os.name != "nt":
        print("SKIP Windows Antigravity 安装测试：当前宿主不是 Windows")
        return
    installer = SCRIPT.with_name("install.ps1")
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp)
        claude = project / "claude-skills"
        codex = project / "codex-skills"
        agy = project / "antigravity-skills"
        base = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(installer),
                "-ClaudeDir", str(claude), "-CodexDir", str(codex), "-AntigravityDir", str(agy)]
        inst = subprocess.run(base, capture_output=True, text=True, encoding="utf-8", errors="replace")
        assert inst.returncode == 0, inst.stdout + inst.stderr
        assert "antigravity | 安装" in inst.stdout
        assert (agy / "lxl-skills" / ".lxl-skills-install").is_file()
        assert "disable-model-invocation:" not in (agy / "lxl-skills" / "SKILL.md").read_text(encoding="utf-8")
        doc = subprocess.run(base + ["-Doctor"], capture_output=True, text=True, encoding="utf-8", errors="replace")
        assert doc.returncode == 0 and "antigravity | 副本校验通过" in doc.stdout, doc.stdout + doc.stderr
        # 修改反重力副本中任意包内文件后，Doctor 应识别为待同步，-Sync 应恢复并备份。
        write(agy / "lxl-skills" / "references/intake.md", "drifted")
        stale = subprocess.run(base + ["-Doctor"], capture_output=True, text=True, encoding="utf-8", errors="replace")
        assert stale.returncode != 0 and "antigravity | 副本待同步或有本地改动" in stale.stdout, stale.stdout
        synced = subprocess.run(base + ["-Sync"], capture_output=True, text=True, encoding="utf-8", errors="replace")
        assert synced.returncode == 0 and "antigravity | 同步并备份" in synced.stdout, synced.stdout + synced.stderr
        doc2 = subprocess.run(base + ["-Doctor"], capture_output=True, text=True, encoding="utf-8", errors="replace")
        assert doc2.returncode == 0 and "antigravity | 副本校验通过" in doc2.stdout, doc2.stdout + doc2.stderr


def test_git_bash_install_arguments():
    import shutil
    git = shutil.which("git")
    if os.name != "nt" or not git:
        return
    bash = Path(git).parent.parent / "bin/bash.exe"
    if not bash.is_file():
        print("SKIP 未定位 Git Bash")
        return
    # 截获转交参数，使用真实 cygpath，不运行安装器。
    capture = 'function exec() { printf "%s\n" "$@"; exit 0; }; source scripts/install.sh --doctor "$@"'
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        env = dict(os.environ, CLAUDE_CONFIG_DIR=str(root / "C"), CODEX_HOME=str(root / "X"))
        a, b = str(root / "A custom"), str(root / "B custom")
        for args, expected in [([], {}), ([a], {"-ClaudeDir": a}), (["", b], {"-CodexDir": b}),
                               ([a, b], {"-ClaudeDir": a, "-CodexDir": b})]:
            output = subprocess.check_output([str(bash), "-c", capture, "bash", *args], env=env,
                                             cwd=SCRIPT.parent.parent).decode("utf-8").splitlines()
            assert "-Doctor" in output, output
            actual = {arg: output[i+1] for i, arg in enumerate(output) if arg in ("-ClaudeDir", "-CodexDir")}
            assert actual == expected, output
        empty = subprocess.run([str(bash), "-c", capture, "bash", "", ""], env=env,
                               cwd=SCRIPT.parent.parent, capture_output=True)
        assert empty.returncode == 1 and not empty.stdout

TESTS = [
    test_shadow_detection_compatibility,
    test_install_source_aliases_preserve_guards,
    test_install_recovery_diagnostics,
    test_install_backup_folding_and_prune,
    test_install_antigravity_sync_and_doctor,
    test_git_bash_install_arguments,
]
