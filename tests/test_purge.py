from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from agent_telegram import i18n, purge


@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    for env, directory in (
        ("USERPROFILE", "profile/home"), ("HOME", "profile/home"),
        ("LOCALAPPDATA", "profile/local"), ("APPDATA", "profile/roaming"),
        ("CLAUDE_CONFIG_DIR", "claude"),
    ):
        path = tmp_path / directory
        path.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv(env, str(path))
    directory = tmp_path / "state"
    (directory / "tgbridge").mkdir(parents=True)
    (directory / "tgbridge" / "config.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("AGENT_TG_VAR_DIR", str(directory))
    monkeypatch.delenv("TGBRIDGE_LOG_DIR", raising=False)
    with i18n.use("en"):
        yield directory


def _call(capsys, *args):
    code = purge.main(list(args))
    return code, json.loads(capsys.readouterr().out)


def _junction(path: Path, target: Path) -> None:
    if os.name != "nt":
        path.symlink_to(target, target_is_directory=True)
        return
    env = dict(os.environ, PURGE_LINK=str(path), PURGE_TARGET=str(target))
    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command",
         "$ErrorActionPreference = 'Stop'; New-Item -ItemType Junction -Path $env:PURGE_LINK "
         "-Target $env:PURGE_TARGET | Out-Null"],
        env=env, capture_output=True, timeout=15,
    )
    if result.returncode:
        pytest.skip("This filesystem or Windows account could not create a test junction")


def _unlink_junction(path: Path) -> None:
    if os.name == "nt":
        path.rmdir()
    else:
        path.unlink()


@pytest.mark.skipif(os.name != "nt", reason="The bridge file lock uses Windows byte-range locking")
def test_purge_check_and_delete_owned_tree(state_dir, capsys):
    (state_dir / "logs").mkdir()
    lock_path = state_dir / "logs" / "bridge.lock"
    lock_path.write_bytes(b"0")
    (state_dir / "jobs").mkdir()
    (state_dir / "codex-app-pipe.json").write_text("{}", encoding="utf-8")
    code, result = _call(capsys, "check")
    assert code == 0 and Path(result["path"]) == state_dir.resolve()
    assert _call(capsys, "delete", "--expect", result["path"]) == (0, result)
    assert not state_dir.exists() and not lock_path.exists()


def test_purge_refuses_unexpected_entries(state_dir, capsys):
    for i in range(7):
        (state_dir / f"unrelated-{i}.txt").touch()
    code, result = _call(capsys, "check")
    assert code != 0 and "Unexpected entries" in result["error"]
    assert result["error"].count("unrelated-") == 5
    assert state_dir.is_dir()


@pytest.mark.parametrize("directory", ["agent_context", "web-lineage"])
def test_purge_refuses_entries_the_standalone_does_not_create(state_dir, capsys, directory):
    archive = state_dir / directory / "antigravity_archive"
    archive.mkdir(parents=True)
    transcript = archive / "saved.jsonl"
    transcript.write_bytes(b"keep")
    config = state_dir / "tgbridge" / "config.json"
    code, result = _call(capsys, "check")
    assert code != 0 and directory in result["error"]
    assert transcript.read_bytes() == b"keep" and config.read_bytes() == b"{}"


@pytest.mark.skipif(os.name != "nt", reason="The bridge file lock uses Windows byte-range locking")
@pytest.mark.parametrize("replacement", [False, True])
def test_purge_delete_refuses_late_or_replaced_top_level_entry(state_dir, tmp_path, capsys, monkeypatch, replacement):
    path = state_dir / ("codex-app-pipe.json" if replacement else "unexpected.txt")
    if replacement:
        path.write_text("approved", encoding="utf-8")
    verify = purge._verify

    def add_after_verify(*args):
        result = verify(*args)
        incoming = tmp_path / "incoming"
        incoming.write_text("keep", encoding="utf-8")
        incoming.replace(path)
        return result

    monkeypatch.setattr(purge, "_verify", add_after_verify)
    code, refused = _call(capsys, "delete", "--expect", str(state_dir.resolve()))
    assert code != 0 and path.name in refused["error"]
    assert path.read_text(encoding="utf-8") == "keep"


@pytest.mark.skipif(os.name != "nt", reason="The bridge file lock uses Windows byte-range locking")
def test_purge_refuses_while_bridge_lock_is_held(state_dir, capsys):
    code, result = _call(capsys, "check")
    assert code == 0
    lock_path = state_dir / "logs" / "bridge.lock"
    lock_path.parent.mkdir()
    lock_path.write_bytes(b"0")
    config = state_dir / "tgbridge" / "config.json"
    log = lock_path.with_name("bridge.log")
    log.write_bytes(b"log")
    before = {path: path.read_bytes() for path in (config, log, lock_path)}
    lock = purge.single_instance_lock(lock_path)
    assert lock is not None
    with lock:
        code, refused = _call(capsys, "delete", "--expect", result["path"])
        assert code != 0 and "bridge is running" in refused["error"]
    assert {path: path.read_bytes() for path in state_dir.rglob("*") if path.is_file()} == before


@pytest.mark.skipif(os.name != "nt", reason="The bridge file lock uses Windows byte-range locking")
def test_purge_uses_external_bridge_lock_without_removing_external_logs(state_dir, tmp_path, capsys, monkeypatch):
    logs = tmp_path / "external-logs"
    logs.mkdir()
    log = logs / "bridge.log"
    log.write_text("keep", encoding="utf-8")
    lock_path = logs / "bridge.lock"
    lock_path.write_bytes(b"pre-existing lock contents")
    monkeypatch.setenv("TGBRIDGE_LOG_DIR", str(logs))
    lock = purge.single_instance_lock(lock_path)
    assert lock is not None
    with lock:
        code, result = _call(capsys, "delete", "--expect", str(state_dir.resolve()))
        assert code != 0 and "bridge is running" in result["error"]
        assert (state_dir / "tgbridge" / "config.json").read_bytes() == b"{}"
    assert _call(capsys, "delete", "--expect", str(state_dir.resolve()))[0] == 0
    assert not state_dir.exists()
    assert sorted(logs.iterdir()) == sorted([log, lock_path])
    assert log.read_text(encoding="utf-8") == "keep"
    assert lock_path.read_bytes() == b"pre-existing lock contents"


@pytest.mark.skipif(os.name != "nt", reason="The bridge file lock uses Windows byte-range locking")
@pytest.mark.parametrize("relative_logs", ["diagnostics", "diagnostics/bridge"])
def test_purge_accepts_configured_log_directory_inside_state(state_dir, capsys, monkeypatch, relative_logs):
    logs = state_dir / relative_logs
    logs.mkdir(parents=True)
    lock_path = logs / "bridge.lock"
    lock_path.write_bytes(b"0")
    (logs / "custom-name.txt").write_text("keep until purge", encoding="utf-8")
    monkeypatch.setenv("TGBRIDGE_LOG_DIR", str(logs))
    code, result = _call(capsys, "check")
    assert code == 0
    assert _call(capsys, "delete", "--expect", result["path"]) == (0, result)
    assert not state_dir.exists() and not lock_path.exists()


def test_purge_refuses_state_root_as_log_directory(state_dir, capsys, monkeypatch):
    monkeypatch.setenv("TGBRIDGE_LOG_DIR", str(state_dir))
    for args in (("check",), ("delete", "--expect", str(state_dir.resolve()))):
        code, result = _call(capsys, *args)
        assert code != 0
        assert "Unset TGBRIDGE_LOG_DIR or delete the directory by hand" in result["error"]
    assert (state_dir / "tgbridge" / "config.json").read_bytes() == b"{}"


def test_purge_requires_tgbridge_directory(state_dir, capsys):
    (state_dir / "tgbridge" / "config.json").unlink()
    (state_dir / "tgbridge").rmdir()
    (state_dir / "tgbridge").touch()
    assert _call(capsys, "check")[0] != 0
    (state_dir / "tgbridge").unlink()
    code, result = _call(capsys, "check")
    assert code != 0 and "no tgbridge subdirectory" in result["error"]


@pytest.mark.parametrize("protected", ["local", "home", "program", "root"])
@pytest.mark.parametrize("parent", [False, True])
def test_purge_refuses_protected_directories(state_dir, monkeypatch, capsys, protected, parent):
    program = state_dir.parent / "install" / "program"
    program.mkdir(parents=True)
    monkeypatch.setattr(purge, "PACKAGE_ROOT", program)
    paths = {"local": purge._local_appdata(), "home": Path.home(),
             "program": program, "root": Path(state_dir.anchor)}
    target = paths[protected].parent if parent else paths[protected]
    monkeypatch.setenv("AGENT_TG_VAR_DIR", str(target))
    code, result = _call(capsys, "check")
    assert code != 0
    reason = "filesystem root" if protected == "root" else "protected directory"
    assert reason in result["error"]


def test_purge_compares_protected_ancestor_identity(state_dir, monkeypatch, capsys):
    # Model an SMB or subst alias whose resolved name still differs on this volume.
    ancestor = state_dir.parent / "install"
    program = ancestor / "program"
    program.mkdir(parents=True)
    monkeypatch.setattr(purge, "PACKAGE_ROOT", program)
    original_stat = Path.stat

    def aliased_stat(path, *args, **kwargs):
        return original_stat(state_dir if path == ancestor else path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", aliased_stat)
    code, result = _call(capsys, "check")
    assert code != 0 and "protected directory" in result["error"]


@pytest.mark.parametrize("position", ["root", "ancestor", "nested"])
def test_purge_refuses_reparse_points(state_dir, monkeypatch, capsys, position):
    if position == "nested":
        link, target = state_dir / "tgbridge" / "link", state_dir.parent
    else:
        link = state_dir.parent / "alias"
        target = Path.home() if position == "root" else state_dir.parent
        monkeypatch.setenv("AGENT_TG_VAR_DIR", str(link if position == "root" else link / state_dir.name))
    _junction(link, target)
    try:
        code, result = _call(capsys, "check")
        assert code != 0 and "reparse point" in result["error"]
    finally:
        _unlink_junction(link)


def test_purge_delete_rechecks_after_confirmation(state_dir, tmp_path, capsys):
    sentinel = tmp_path / "unrelated"
    sentinel.mkdir()
    keep = sentinel / "keep.txt"
    keep.write_text("keep", encoding="utf-8")
    code, result = _call(capsys, "check")
    assert code == 0
    assert _call(capsys, "delete", "--expect", str(sentinel))[0] != 0
    link = state_dir / "tgbridge" / "late"
    _junction(link, sentinel)
    try:
        code, refused = _call(capsys, "delete", "--expect", result["path"])
        assert code != 0 and "reparse point" in refused["error"]
        assert keep.read_text(encoding="utf-8") == "keep"
        assert (state_dir / "tgbridge" / "config.json").is_file()
    finally:
        _unlink_junction(link)


_STUBBED_REMOVE = r"""
$ErrorActionPreference = 'Stop'
function global:Confirm-TestTask($TaskName) {
    if ($TaskName -ne $env:PURGE_TEST_TASK) { throw "Unexpected test task name" }
}
function global:Get-ScheduledTask {
    [CmdletBinding()] param([string]$TaskName)
    Confirm-TestTask $TaskName
    [IO.File]::AppendAllText($env:PURGE_TEST_EVENTS, "lookup")
    if ($env:PURGE_TEST_CASE -eq 'lookup') {
        Write-Error -Category ResourceUnavailable -Message 'Scheduler unavailable'
        return
    }
    if ($PSBoundParameters['ErrorAction'] -ne 'Stop') { throw "Lookup was not strict" }
    if ($env:PURGE_TEST_CASE -eq 'absent') {
        Write-Error -ErrorId 'CmdletizationQuery_NotFound_TaskName' -Category ObjectNotFound -Message 'Missing fixture task'
    }
    [pscustomobject]@{ Actions = @([pscustomobject]@{Arguments = '-m agent_telegram.tgbridge run'}) }
}
function global:Stop-ScheduledTask {
    param([string]$TaskName)
    Confirm-TestTask $TaskName
    if ((Get-Content -LiteralPath $env:PURGE_TEST_SETTINGS -Raw).Contains('agent_telegram.tgbridge.hook_report')) {
        throw "Stop was called before our hooks were removed"
    }
    [IO.File]::AppendAllText($env:PURGE_TEST_EVENTS, ",stop")
}
function global:Unregister-ScheduledTask {
    param([string]$TaskName, [switch]$Confirm)
    Confirm-TestTask $TaskName
    [IO.File]::AppendAllText($env:PURGE_TEST_EVENTS, ",unregister")
}
function global:Invoke-RestMethod {
    param([string]$Uri, [int]$TimeoutSec)
    if ($Uri -ne 'http://127.0.0.1:18767/status') { throw "Unexpected status URI" }
    [IO.File]::AppendAllText($env:PURGE_TEST_EVENTS, ",probe")
    if ($env:PURGE_TEST_CASE -eq 'running') { @{service = 'tgbridge'} }
}
function global:Read-Host {
    param([string]$Prompt)
    if (-not $Prompt.StartsWith('Type y to delete ')) { throw "Missing purge confirmation" }
    [IO.File]::AppendAllText($env:PURGE_TEST_EVENTS, ",prompt")
    if ($env:PURGE_TEST_CASE -eq 'no') { 'no' } else { 'y' }
}
try {
    & $env:PURGE_TEST_SCRIPT -Action Remove -Purge -TaskName $env:PURGE_TEST_TASK
    exit $LASTEXITCODE
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}
"""


@pytest.mark.skipif(os.name != "nt", reason="The installer uses Windows PowerShell")
@pytest.mark.parametrize("case", ["no", "lookup", "hooks", "running", "absent", "yes"])
def test_remove_purge_with_stubbed_scheduler(state_dir, tmp_path, monkeypatch, case):
    scripts = Path(sys.executable).parent
    if scripts.name.lower() != "scripts" or not (scripts.parent / "pyvenv.cfg").is_file():
        pytest.skip("Installer test needs the Windows virtual environment interpreter")
    bracketed_state = state_dir.with_name("state[1]")
    state_dir.rename(bracketed_state)
    state_dir = bracketed_state
    monkeypatch.setenv("AGENT_TG_VAR_DIR", str(state_dir))
    (state_dir / "tgbridge" / "config.json").write_text('{"hook_port":18767}', encoding="utf-8")
    sentinel = tmp_path / "unrelated.txt"
    sentinel.write_text("keep", encoding="utf-8")
    program = tmp_path / "installed"
    program.mkdir()
    script = program / "install_task.ps1"
    shutil.copy2(purge.PACKAGE_ROOT / script.name, script)
    claude = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "settings.json"
    hook = {"type": "command", "command": "python -m agent_telegram.tgbridge.hook_report"}
    original = "{broken" if case == "hooks" else json.dumps({"hooks": {"Stop": [{"hooks": [hook]}]}})
    claude.write_text(original, encoding="utf-8")
    events_file = tmp_path / "events.txt"
    env = dict(os.environ, PURGE_TEST_CASE=case, PURGE_TEST_TASK=f"PurgeTest-{uuid4()}",
               PURGE_TEST_SCRIPT=str(script), PURGE_TEST_EVENTS=str(events_file),
               PURGE_TEST_SETTINGS=str(claude), PYTHONPATH=str(purge.PACKAGE_ROOT / "src"),
               AGENT_TG_LANGUAGE="en")
    venv_link = program / ".venv"
    _junction(venv_link, scripts.parent)
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", _STUBBED_REMOVE],
            cwd=tmp_path, env=env, capture_output=True, timeout=45,
        )
    finally:
        _unlink_junction(venv_link)
    output = result.stdout + result.stderr
    assert sentinel.read_text(encoding="utf-8") == "keep"
    events = events_file.read_text().split(",")
    if case in {"yes", "absent"}:
        assert result.returncode == 0, output
        assert not state_dir.exists()
        assert events == (["lookup", "probe", "prompt"] if case == "absent"
                          else ["lookup", "stop", "unregister", "probe", "prompt"])
    else:
        assert result.returncode != 0 and state_dir.is_dir(), output
        assert (state_dir / "tgbridge" / "config.json").is_file()
        if case in {"hooks", "lookup"}:
            assert claude.read_text(encoding="utf-8") == original
            assert events == ["lookup"]
            assert (b"Scheduler unavailable" if case == "lookup" else b"hooks remove failed") in output
        elif case == "no":
            assert b"Purge cancelled" in output
            assert events == ["lookup", "stop", "unregister", "probe", "prompt"]
        else:
            assert b"still responding" in output
            assert events[:4] == ["lookup", "stop", "unregister", "probe"] and "prompt" not in events
