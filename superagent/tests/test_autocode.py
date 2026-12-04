# SPDX-FileCopyrightText: 2026 Mikhail Yurasov
# SPDX-License-Identifier: Apache-2.0
"""Tests for `tools/autocode.py`: starting, parking and stopping agents that run as sessions.

No test reaches a real `autocode` or `opencode` command: `autocode._run` and
`autocode._binary` are replaced. The framework must work with Autocode off,
so the last tests pin that no other tool depends on this module.
"""
from __future__ import annotations

import ast
import datetime as dt
import json
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from superagent.tools import agent_roles as ar
from superagent.tools import agents as ag
from superagent.tools import asks, cadence
from superagent.tools import autocode as ac


class Fake:
    """Stands in for the two commands: records each call and answers from a script."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.answers: dict[str, tuple[int, str, str]] = {}

    def run(self, cmd: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None,
            timeout: int = 0) -> subprocess.CompletedProcess[str]:
        self.calls.append({"cmd": cmd, "cwd": cwd, "env": env})
        key = f"{cmd[0]} {cmd[1]}"
        code, out, err = self.answers.get(key, (0, "", ""))
        return subprocess.CompletedProcess(cmd, code, out, err)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Fake:
    stand_in = Fake()
    monkeypatch.setattr(ac, "_run", stand_in.run)
    monkeypatch.setattr(ac, "_binary", lambda name: name)
    return stand_in


def _enable(ws: Path, *, model: bool = True) -> None:
    config = ws / "_memory" / "config.yaml"
    data = yaml.safe_load(config.read_text())
    block = data["preferences"]["autocode"]
    block["enabled"] = True
    if model:
        block["models"] = {"runner": {"model": "prov/big", "variant": "high"},
                           "dev": {"model": "prov/big", "variant": "xhigh"}}
    config.write_text(yaml.safe_dump(data, sort_keys=False))


def _grant(ws: Path) -> None:
    ag.grant(ws, "updater", wake="update-light", trigger="every 30m", duty="update-light",
             purpose="keep the stores current", approval="yes")


def _row(ws: Path, name: str) -> dict[str, Any]:
    rows = yaml.safe_load((ws / "_memory" / "agents.yaml").read_text())["agents"]
    return next(r for r in rows if r.get("name") == name)


# ------------------------------------------------------------- start prompt

def test_start_prompt_of_an_agent_with_a_granted_wake(initialized_workspace: Path) -> None:
    ws = initialized_workspace
    _grant(ws)
    text = ac.start_prompt(ws, ac.FRAMEWORK, "updater")
    assert "under exactly this id: `sa:updater`" in text and "`id_taken`" in text
    assert "Never register under another id" in text
    assert "Read `superagent/rules/autocode.md`" in text
    assert "Read your role file `superagent/agents/updater.agent.md`." in text
    assert ("name `update-light`; trigger `every 30m`; check `sh superagent/tools/wake_check.sh "
            "updater update-light --wake update-light`") in text
    assert "and no other periodic wake" in text and "Run the skill `update`" in text
    assert "Send one message to `sa:superagent`: `Started: updater`." in text
    ag.change_grants(ws, "updater", action="suspend")
    assert "Set no wake: none is granted to you" in ac.start_prompt(ws, ac.FRAMEWORK, "updater"), (
        "a suspended grant is not set")


def test_start_prompts_of_the_lead_a_project_agent_and_a_dev_twin(initialized_workspace: Path) -> None:
    ws = initialized_workspace
    lead = ac.start_prompt(ws, ac.FRAMEWORK, "superagent")
    assert "`sa:superagent`" in lead and "Tell the owner in one report message" in lead
    with pytest.raises(ar.AgentError, match="has no registry row: create the agent first"):
        ac.start_prompt(ws, ac.FRAMEWORK, "project:kitchen")
    ag.set_row(ws, "project:kitchen")
    ag.grant(ws, "project:kitchen", wake="permit", trigger="every 1d until 2027-03-01",
             purpose="look at the permit portal", approval="daily until March 1")
    project = ac.start_prompt(ws, ac.FRAMEWORK, "project:kitchen")
    assert "`sa:project:kitchen`" in project and "Your project is `project:kitchen`" in project
    assert "check `sh superagent/tools/wake_check.sh project:kitchen --wake permit`" in project
    assert "Wake `permit`: look at the permit portal. Do that, then park." in project
    for name, dev in (("updater", True), ("updater:dev", False)):
        twin = ac.start_prompt(ws, ac.FRAMEWORK, name, dev=dev)
        assert "`sa:updater:dev`" in twin and "updater.agent.dev.md" in twin
        assert "rules/framework-changes.md" in twin and "Set no wake. A dev twin wakes on a message." in twin
    with pytest.raises(ar.AgentError, match="no role named 'ghost'"):
        ac.start_prompt(ws, ac.FRAMEWORK, "ghost")


def test_the_start_prompt_registers_with_the_description_on_the_row(initialized_workspace: Path) -> None:
    ws = initialized_workspace
    ag.set_row(ws, "project:kitchen")
    first = ac.start_prompt(ws, ac.FRAMEWORK, "project:kitchen")
    assert 'action `register`; description: "Project: kitchen").' in first, (
        "a row with no description: a short form from the project")
    ag.set_row(ws, "project:kitchen", description="Kitchen bids, permit, schedule")
    assert 'action `register`; description: "Kitchen bids, permit, schedule").' in ac.start_prompt(
        ws, ac.FRAMEWORK, "project:kitchen")
    role = next(r for r in ar.collect(ac.FRAMEWORK, ws)[0] if r.name == "updater")
    assert f'description: "{role.description[:160]}")' in ac.start_prompt(ws, ac.FRAMEWORK, "updater")
    ag.set_row(ws, "updater", description="Fetches mail and bank feeds")
    assert 'description: "Fetches mail and bank feeds").' in ac.start_prompt(ws, ac.FRAMEWORK, "updater")
    assert f'description: "{role.description[:160]}")' in ac.start_prompt(ws, ac.FRAMEWORK, "updater:dev"), (
        "the dev twin keeps the role's line")


# -------------------------------------------------------------------- start

def test_start_is_refused_while_autocode_mode_is_off(initialized_workspace: Path, fake: Fake,
                                                     capsys: pytest.CaptureFixture[str]) -> None:
    ws = initialized_workspace
    assert ac.main(["start", "updater", "--workspace", str(ws)]) == 2
    assert "Autocode mode is off" in capsys.readouterr().err
    assert fake.calls == [], "nothing was started"
    assert ac.main(["start", "updater", "--print", "--workspace", str(ws)]) == 0, "a dry run only shows"
    assert "opencode run --title @sa:updater --auto" in capsys.readouterr().out and fake.calls == []


def test_start_runs_opencode_with_the_tier_model_and_marks_the_row(
        initialized_workspace: Path, fake: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = initialized_workspace
    _enable(ws)
    _grant(ws)
    monkeypatch.setenv("AUTOCODE_TOKEN", "do-not-leak")
    monkeypatch.setenv("AUTOCODE_SESSION", "ses_parent")
    monkeypatch.setenv("OPENCODE_SESSION_ID", "ses_parent")
    done = ac.start(ws, ac.FRAMEWORK, "updater")
    assert done == {"id": "sa:updater", "name": "updater", "status": "active", "host": "testbox",
                    "model": "prov/big#high", "follows_starter": False}, "the start says which model it gave"
    call = fake.calls[0]
    assert call["cmd"][:7] == ["opencode", "run", "--title", "@sa:updater", "--auto", "--model", "prov/big#high"]
    assert call["cmd"][-1] == ac.start_prompt(ws, ac.FRAMEWORK, "updater")
    assert call["cwd"] == ac.FRAMEWORK.parent, "the session opens in the checkout"
    assert not [k for k in call["env"] if k.startswith(("AUTOCODE_", "OPENCODE"))], (
        "the starting session's identity never leaks into the one it starts")
    row = _row(ws, "updater")
    assert (row["status"], row["host"]) == ("active", "testbox") and len(row["wakes"]) == 1
    assert ag.may_fetch(ws) == (True, ""), "this machine is now the one that fetches"
    # A project agent with no grant is started idle, a dev twin leaves no row.
    ag.set_row(ws, "project:kitchen")
    assert ac.start(ws, ac.FRAMEWORK, "project:kitchen")["status"] == "dormant"
    twin = ac.start(ws, ac.FRAMEWORK, "updater", dev=True, auto=False)
    assert twin["status"] is None and "prov/big#xhigh" in fake.calls[-1]["cmd"]
    assert "--auto" not in fake.calls[-1]["cmd"]


def test_a_failed_start_changes_nothing(initialized_workspace: Path, fake: Fake,
                                        capsys: pytest.CaptureFixture[str]) -> None:
    ws = initialized_workspace
    _enable(ws, model=False)
    fake.answers["opencode run"] = (1, "", "provider not found")
    before = (ws / "_memory" / "agents.yaml").read_text()
    assert ac.main(["start", "updater", "--workspace", str(ws)]) == 3
    assert "ended with exit 1: provider not found" in capsys.readouterr().err
    assert (ws / "_memory" / "agents.yaml").read_text() == before
    assert "--model" not in fake.calls[0]["cmd"], "no model configured: the harness's own default"


# ------------------------------------------------------ park, stop, retire

def test_park_stop_and_retire_send_a_message_then_mark_the_row(initialized_workspace: Path,
                                                             fake: Fake) -> None:
    ws = initialized_workspace
    ag.set_row(ws, "project:kitchen", status="active", host="testbox")
    ag.grant(ws, "project:kitchen", wake="permit", trigger="every 1d", purpose="p", approval="yes")
    assert ac.tell(ws, ac.FRAMEWORK, "project:kitchen", "park") == {"id": "sa:project:kitchen",
                                                                    "status": "dormant"}
    cmd = fake.calls[-1]["cmd"]
    assert cmd[:3] == ["autocode", "send", "sa:project:kitchen"] and cmd[3].startswith("Park: write your state")
    assert cmd[-2:] == ["--subject", "Park"]
    assert ac.tell(ws, ac.FRAMEWORK, "project:kitchen", "retire")["status"] == "retired"
    row = _row(ws, "project:kitchen")
    assert row["status"] == "retired" and row["wakes"][0]["status"] == "suspended"
    assert ac.tell(ws, ac.FRAMEWORK, "project:kitchen", "stop")["status"] == "off"


def test_a_message_that_was_not_sent_leaves_the_row(initialized_workspace: Path, fake: Fake,
                                                   capsys: pytest.CaptureFixture[str]) -> None:
    ws = initialized_workspace
    ag.set_row(ws, "updater", status="active", host="testbox")
    fake.answers["autocode send"] = (1, "", "refused (unknown_agent): no agent sa:updater")
    assert ac.main(["stop", "updater", "--workspace", str(ws)]) == 1
    err = capsys.readouterr().err
    assert "was not sent" in err and "`autocode agents rm sa:updater`" in err
    assert _row(ws, "updater")["status"] == "active", "a row must not say `off` while the session runs"


# ------------------------------------------------------------ wakes, status

def test_wakes_are_audited_against_the_grants(initialized_workspace: Path, fake: Fake,
                                              capsys: pytest.CaptureFixture[str]) -> None:
    ws = initialized_workspace
    _grant(ws)
    ag.grant(ws, "updater", wake="update-full", trigger="every 1d", duty="update-full",
             purpose="the full tier", approval="yes")
    fake.answers["autocode wakes"] = (0, json.dumps([
        {"agent": "sa:updater", "name": "update-light", "trigger": "every 15m"},
        {"agent": "sa:updater", "name": "extra", "trigger": "cron \"0 * * * *\""},
        {"agent": "sa:updater", "name": "once", "trigger": "in 45m"},
        {"agent": "sa:superagent", "name": "idle-tidy", "trigger": "idle 30m"},
        {"agent": "other:agent", "name": "x", "trigger": "every 1m"},
    ]), "")
    findings = {(f["agent"], f["wake"]): f["finding"] for f in ac.audit_wakes(ws, ac.FRAMEWORK)}
    assert findings == {("sa:updater", "update-light"): "differs", ("sa:updater", "extra"): "unknown",
                        ("sa:updater", "update-full"): "missing", ("sa:superagent", "idle-tidy"): "unknown"}, (
        "a one-time wake needs no grant, and another prefix is not ours")
    assert ac.main(["wakes", "updater", "--workspace", str(ws)]) == 1
    assert fake.calls[-1]["cmd"] == ["autocode", "wakes", "sa:updater", "--json"]
    assert "sa:updater  extra  unknown: set as" in capsys.readouterr().out
    fake.answers["autocode wakes"] = (2, "", "refused: this command needs the owner")
    assert ac.main(["wakes", "--workspace", str(ws)]) == 3
    assert "needs the owner's shell" in capsys.readouterr().err


def test_status_sets_the_roster_against_what_is_registered(initialized_workspace: Path, fake: Fake) -> None:
    ws = initialized_workspace
    ag.set_row(ws, "updater", status="active", host="testbox")
    fake.answers["autocode agents"] = (0, json.dumps([
        {"id": "sa:superagent", "status": "idle", "machine": "testbox"},
        {"id": "sa:superagent:dev", "status": "working", "machine": "testbox"},
        {"id": "sa:project:ghost", "status": "idle", "machine": "testbox"},
    ]), "")
    rows = {r["id"]: r for r in ac.status(ws, ac.FRAMEWORK)}
    assert fake.calls[-1]["cmd"] == ["autocode", "agents", "sa:*", "--json"]
    assert rows["sa:updater"]["note"] == "the row says it runs, and it is not registered"
    assert rows["sa:superagent"]["note"] == "registered, and the row says `off`"
    assert rows["sa:superagent:dev"]["note"] == "" and rows["sa:bookkeeper"]["note"] == ""
    assert rows["sa:project:ghost"]["note"] == "registered, with no registry row"


def _described(ws: Path) -> None:
    ag.set_row(ws, "project:kitchen", status="dormant", description="Kitchen bids, permit, schedule")
    ag.set_row(ws, "project:garden", status="dormant", description="Garden beds and irrigation")
    ag.set_row(ws, "project:attic", status="dormant")
    ag.set_row(ws, "project:shed", status="retired")
    ag.set_row(ws, "updater", status="active")
    ag.grant(ws, "project:kitchen", wake="permit", trigger="every 1d until 2027-03-01",
             purpose="look at the permit portal", approval="daily until March 1")


def test_describe_in_the_owners_shell_names_each_description_that_differs(
        initialized_workspace: Path, fake: Fake, capsys: pytest.CaptureFixture[str]) -> None:
    ws = initialized_workspace
    _described(ws)
    fake.answers["autocode agents"] = (0, json.dumps([
        {"id": "sa:project:kitchen", "description": "One agent for one Project: keeps its charter",
         "session": "ses_k1", "status": "idle"},
        {"id": "sa:project:garden", "description": "Garden beds and irrigation", "session": "ses_g1"},
        {"id": "sa:updater", "description": "anything", "session": "ses_u1"},
    ]), "")
    rows = {r["name"]: r for r in ac.describe(ws, ac.FRAMEWORK)}
    assert fake.calls[-1]["cmd"] == ["autocode", "agents", "sa:*", "--json"]
    assert sorted(rows) == ["project:attic", "project:garden", "project:kitchen"], (
        "the agents whose description is theirs (a row that carries one, and every project agent) "
        "and that a session holds; an agent that ended is listed only when it is named")
    assert [r["state"] for r in ac.describe(ws, ac.FRAMEWORK, "project:shed")] == ["not registered"]
    assert rows["project:garden"]["state"] == "same" and "command" not in rows["project:garden"]
    assert (rows["project:attic"]["state"], rows["project:attic"]["wanted"]) == ("not registered", "Project: attic")
    assert rows["project:kitchen"]["state"] == "differs"
    assert rows["project:kitchen"]["command"] == (
        "autocode agents rm sa:project:kitchen && autocode agents register sa:project:kitchen "
        "--session ses_k1 --description 'Kitchen bids, permit, schedule'"), (
        "unregister, then register on the same session: Autocode keeps a registered description")
    assert ac.main(["describe", "--workspace", str(ws)]) == 1, "something is left to do"
    out = capsys.readouterr().out
    assert ('sa:project:kitchen  registered as "One agent for one Project: keeps its charter"; its row gives '
            '"Kitchen bids, permit, schedule"') in out
    assert "  the owner's shell: autocode agents rm sa:project:kitchen && autocode agents register " in out
    assert "An agent never unregisters itself." in out
    assert ac.main(["describe", "project:garden", "--workspace", str(ws)]) == 0
    assert capsys.readouterr().out == 'sa:project:garden  "Garden beds and irrigation"\n'
    assert ac.main(["describe", "updater", "--workspace", str(ws)]) == 2
    assert "is no agent with a description of its own" in capsys.readouterr().err
    assert not any(c["cmd"][1:3] in (["agents", "rm"], ["agents", "register"]) for c in fake.calls), (
        "without --apply it only reads")
    line = ac.owner_command("sa:x", "ses_1", "it's short")
    assert [shlex.split(part) for part in line.split(" && ")] == [
        ["autocode", "agents", "rm", "sa:x"],
        ["autocode", "agents", "register", "sa:x", "--session", "ses_1", "--description", "it's short"]]
    assert "<its session id>" in ac.owner_command("sa:x", None, "short")


def _owners_shell(fake: Fake, listed: list[dict[str, Any]], *, fail: str | None = None) -> Any:
    """Stands in for the owner's shell: lists `listed`; `fail` names the `agents` action that is refused."""
    def run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        fake.calls.append({"cmd": cmd})
        if cmd[1] == "agents" and cmd[2] in ("rm", "register"):
            code = 1 if cmd[2] == fail else 0
            return subprocess.CompletedProcess(cmd, code, "", "error: refused" if code else "")
        if cmd[1] == "send":
            return subprocess.CompletedProcess(cmd, 1 if fail == "send" else 0, "", "")
        return subprocess.CompletedProcess(cmd, 0, json.dumps(listed), "")
    return run


def test_describe_apply_renews_the_registration_and_tells_the_agent(
        initialized_workspace: Path, fake: Fake, capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch) -> None:
    ws = initialized_workspace
    _described(ws)
    ag.set_row(ws, "project:attic", status="dormant", description="Attic insulation quotes")
    listed = [{"id": "sa:project:kitchen", "description": "old", "session": "ses_k1", "status": "idle"},
              {"id": "sa:project:garden", "description": "old", "session": None, "status": "idle"},
              {"id": "sa:project:attic", "description": "old", "session": "ses_a1", "status": "working"}]
    monkeypatch.setattr(ac, "_run", _owners_shell(fake, listed))
    rows = {r["name"]: r for r in ac.describe(ws, ac.FRAMEWORK, apply=True)}
    changed = [c["cmd"] for c in fake.calls if c["cmd"][1] != "agents" or c["cmd"][2] in ("rm", "register")]
    assert [c[:4] for c in changed] == [
        ["autocode", "agents", "rm", "sa:project:kitchen"],
        ["autocode", "agents", "register", "sa:project:kitchen"],
        ["autocode", "send", "sa:project:kitchen", changed[2][3]]], (
        "argument lists, no shell; an agent with no session and one that is working are not touched")
    assert changed[1][4:] == ["--session", "ses_k1", "--description", "Kitchen bids, permit, schedule"]
    message = changed[2][3]
    assert changed[2][4:] == ["--subject", ac.RENEWED_SUBJECT]
    assert 'show on Autocode as "Kitchen bids, permit, schedule"' in message
    assert "removed your wakes and jobs and released your locks" in message
    assert ("name `permit`; trigger `every 1d until 2027-03-01`; check `sh superagent/tools/wake_check.sh "
            "project:kitchen --wake permit`") in message, "the granted wake, as the start prompt names it"
    assert rows["project:kitchen"]["applied"] is True and rows["project:kitchen"]["told"] is True
    assert rows["project:garden"]["applied"] is False and "no session" in rows["project:garden"]["error"]
    assert rows["project:attic"]["applied"] is False and "it is working" in rows["project:attic"]["error"]
    assert not ac.describe_open(rows["project:kitchen"]) and ac.describe_open(rows["project:attic"])
    assert "No periodic wake is granted to you, so set none." in ac.renewed_text(
        ws, ac.FRAMEWORK, "project:garden", "Garden beds and irrigation")
    # the command line: what was done, and exit 1 while something is left
    assert ac.main(["describe", "--apply", "--workspace", str(ws)]) == 1
    out = capsys.readouterr().out
    assert 'sa:project:kitchen  now "Kitchen bids, permit, schedule" (was "old")' in out
    assert "  it was told to set its wakes again" in out
    assert "  not applied: it is working: run this again when it is idle" in out
    listed[:] = [{"id": "sa:project:kitchen", "description": "old", "session": "ses_k1", "status": "idle"}]
    assert ac.main(["describe", "project:kitchen", "--apply", "--workspace", str(ws)]) == 0


def test_describe_apply_says_so_when_a_step_is_refused(
        initialized_workspace: Path, fake: Fake, capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch) -> None:
    ws = initialized_workspace
    _described(ws)
    listed = [{"id": "sa:project:kitchen", "description": "old", "session": "ses_k1", "status": "idle"}]
    # the id cannot be removed: nothing else is tried
    monkeypatch.setattr(ac, "_run", _owners_shell(fake, listed, fail="rm"))
    row = ac.describe(ws, ac.FRAMEWORK, "project:kitchen", apply=True)[0]
    assert (row["applied"], row["error"], row.get("unregistered")) == (False, "error: refused", None)
    assert [c["cmd"][2] for c in fake.calls if c["cmd"][1] == "agents"] == ["sa:*", "rm"]
    # removed, and not registered again: said loudly, with the line that mends it
    fake.calls.clear()
    monkeypatch.setattr(ac, "_run", _owners_shell(fake, listed, fail="register"))
    assert ac.main(["describe", "project:kitchen", "--apply", "--workspace", str(ws)]) == 1
    out = capsys.readouterr().out
    assert ("  IT IS UNREGISTERED NOW (error: refused). The owner's shell: autocode agents register "
            "sa:project:kitchen --session ses_k1 --description 'Kitchen bids, permit, schedule'") in out
    assert not any(c["cmd"][1] == "send" for c in fake.calls)
    # renewed, and the message could not be sent
    monkeypatch.setattr(ac, "_run", _owners_shell(fake, listed, fail="send"))
    assert ac.main(["describe", "project:kitchen", "--apply", "--workspace", str(ws)]) == 1
    assert "IT COULD NOT BE TOLD" in capsys.readouterr().out


def test_describe_in_an_agents_shell_sees_that_agent_only(
        initialized_workspace: Path, fake: Fake, capsys: pytest.CaptureFixture[str]) -> None:
    ws = initialized_workspace
    _described(ws)
    fake.answers["autocode agents"] = (2, "", "in an agent's shell the CLI has only me, fire and send")
    fake.answers["autocode me"] = (0, json.dumps({
        "registered": True, "session": "ses_k1",
        "agent": {"id": "sa:project:kitchen", "description": "old label", "status": "working"}}), "")
    rows = ac.describe(ws, ac.FRAMEWORK)
    assert [(r["name"], r["state"], r["session"]) for r in rows] == [("project:kitchen", "differs", "ses_k1")]
    assert rows[0]["command"].startswith("autocode agents rm sa:project:kitchen && autocode agents register ")
    assert ac.main(["describe", "--workspace", str(ws)]) == 1
    assert "Hand the owner the line" in capsys.readouterr().out
    # it cannot see another agent, and it cannot apply
    assert ac.main(["describe", "project:garden", "--workspace", str(ws)]) == 3
    assert "the others need the owner's shell" in capsys.readouterr().err
    assert ac.main(["describe", "--apply", "--workspace", str(ws)]) == 3
    assert "needs the owner's shell" in capsys.readouterr().err
    assert not any(c["cmd"][1:3] in (["agents", "rm"], ["agents", "register"]) for c in fake.calls)
    # a shell that is nobody's
    fake.answers["autocode me"] = (0, json.dumps({"registered": False}), "")
    assert ac.main(["describe", "--workspace", str(ws)]) == 3
    assert "no registered agent's and not the owner's" in capsys.readouterr().err
    # the description on Autocode is the row's already
    fake.answers["autocode me"] = (0, json.dumps({
        "registered": True, "agent": {"id": "sa:project:kitchen", "session": "ses_k1",
                                      "description": "Kitchen bids, permit, schedule"}}), "")
    assert ac.main(["describe", "--workspace", str(ws)]) == 0
    assert capsys.readouterr().out == 'sa:project:kitchen  "Kitchen bids, permit, schedule"\n'


def test_me_settings_and_lock_names(initialized_workspace: Path, fake: Fake,
                                    capsys: pytest.CaptureFixture[str]) -> None:
    ws = initialized_workspace
    fake.answers["autocode me"] = (0, json.dumps({"registered": True, "agent": {"id": "sa:updater"}}), "")
    assert ac.me() == "sa:updater" and ac.main(["me", "--workspace", str(ws)]) == 0
    fake.answers["autocode me"] = (0, json.dumps({"registered": False}), "")
    assert ac.me() is None and ac.main(["me", "--workspace", str(ws)]) == 1
    capsys.readouterr()
    lines = ac.settings_lines(ws, ac.FRAMEWORK)
    assert "autocode settings set question_mode agent:sa:superagent --match 'sa:updater'" in lines
    assert "autocode settings set question_mode agent:sa:superagent --match 'sa:project:*'" in lines
    assert "autocode settings set expire_after 0 --match 'sa:*:dev'" in lines
    assert not [ln for ln in lines if "question_mode" in ln and "--match 'sa:superagent'" in ln]
    assert [ln for ln in lines if "wake_mode ask" in ln][0].startswith("# "), "optional, so commented"
    assert not [c for c in fake.calls if c["cmd"][:2] == ["autocode", "settings"]], "it only prints"
    assert ac.lock_name(ws, "browser", "schwab") == "sa:browser:schwab"
    with pytest.raises(ar.AgentError):
        ac.lock_name(ws, "browser", "Not A Profile")


# ----------------------------------------- the framework works without it

def test_no_other_tool_imports_the_autocode_module(framework_dir: Path) -> None:
    offenders: list[str] = []
    for path in sorted((framework_dir / "tools").rglob("*.py")):
        if path.name == "autocode.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [f"{node.module}.{alias.name}" for alias in node.names] + [node.module or ""]
            if any(name.endswith("tools.autocode") or name == "autocode" for name in names):
                offenders.append(path.name)
    assert not offenders, f"only the `agents` skill and the owner call tools/autocode.py: {offenders}"


def test_a_missing_command_is_reported_not_raised(initialized_workspace: Path,
                                                  monkeypatch: pytest.MonkeyPatch,
                                                  capsys: pytest.CaptureFixture[str]) -> None:
    def missing(name: str) -> str:
        raise ac.Unavailable(f"the `{name}` command is not installed on this machine")

    monkeypatch.setattr(ac, "_binary", missing)
    assert ac.main(["status", "--workspace", str(initialized_workspace)]) == 3
    assert "is not installed on this machine" in capsys.readouterr().err
    assert ag.main(["list", "--workspace", str(initialized_workspace)]) == 0, "the roster needs no Autocode"


# ---------------------------------------------- setup: what the start skill asks

def _config(ws: Path) -> Path:
    return ws / "_memory" / "config.yaml"


def test_set_config_edits_one_line_and_keeps_its_comment(initialized_workspace: Path) -> None:
    ws = initialized_workspace
    before = _config(ws).read_text().splitlines()
    assert ac.set_config(ws, "enabled", True) is True
    after = _config(ws).read_text().splitlines()
    changed = [(a, b) for a, b in zip(before, after, strict=True) if a != b]
    assert len(changed) == 1 and changed[0][0].strip() == "enabled: false"
    assert changed[0][1].strip() == "enabled: true" and ar.autocode_enabled(ws) is True
    assert ac.set_config(ws, "enabled", True) is False, "nothing to change, nothing written"
    assert ac.set_config(ws, "work_hours", "06:00-23:00") is True
    line = next(ln for ln in _config(ws).read_text().splitlines() if "work_hours:" in ln)
    assert line.startswith('    work_hours: "06:00-23:00"') and line.rstrip().endswith("null = any hour"), (
        "the value changes and the comment stays")
    assert ac.set_config(ws, "daily_usd", 5.0) is True and ac.set_config(ws, "runner_model", "prov/big") is True
    prefs = yaml.safe_load(_config(ws).read_text())["preferences"]
    assert prefs["update"]["work_hours"] == "06:00-23:00" and prefs["autocode"]["daily_usd"] == 5.0
    assert prefs["autocode"]["models"]["runner"] == {"model": "prov/big", "variant": None}
    assert prefs["autocode"]["models"]["dev"] == {"model": None, "variant": None}, "the other tier is untouched"
    assert ac.set_config(ws, "work_hours", None) is True
    assert yaml.safe_load(_config(ws).read_text())["preferences"]["update"]["work_hours"] is None


def test_set_config_adds_a_missing_key_and_refuses_what_it_cannot_edit(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "_memory").mkdir(parents=True)
    _config(ws).write_text("preferences:\n  autocode:\n    id_prefix: \"fam\"   # ours\n\n"
                           "  # The update cycle.\n  update:\n    drop_folders: []\n\nother: 1\n")
    assert ac.set_config(ws, "enabled", True) is True
    assert _config(ws).read_text() == (
        "preferences:\n  autocode:\n    id_prefix: \"fam\"   # ours\n    enabled: true\n\n"
        "  # The update cycle.\n  update:\n    drop_folders: []\n\nother: 1\n")
    with pytest.raises(ac.ConfigError, match="no `preferences.autocode.models.runner` block"):
        ac.set_config(ws, "runner_model", "prov/big")
    _config(ws).write_text("preferences:\n  update:\n    work_hours:\n      - odd\n")
    with pytest.raises(ac.ConfigError, match="over several lines"):
        ac.set_config(ws, "work_hours", "07:00-22:00")
    assert _config(ws).read_text() == "preferences:\n  update:\n    work_hours:\n      - odd\n"
    _config(ws).write_text("preferences: [unclosed\n")
    with pytest.raises(ac.ConfigError, match="cannot be read"):
        ac.set_config(ws, "enabled", True)


@pytest.mark.parametrize("value, trigger", [
    ("08:30", 'cron "30 8 * * *"'), ("Sunday 18:00", 'cron "0 18 * * 0"'),
    ("Monday 07:05", 'cron "5 7 * * 1"'), ("1st 09:00", 'cron "0 9 1 * *"'),
    ("every 30 minutes", "every 30m"), ("every 2 hours", "every 2h"), ("every 90 days", "every 90d"),
    ("every 90 minutes", "every 90m"), ("every 1 week", "every 7d"),
])
def test_a_cadence_value_becomes_a_trigger(value: str, trigger: str) -> None:
    assert ac.trigger_for(cadence.parse_schedule(value)) == trigger


def test_setup_state_proposes_wakes_from_the_duties(initialized_workspace: Path, fake: Fake) -> None:
    ws = initialized_workspace
    ag.set_row(ws, "project:kitchen")
    state = ac.setup_state(ws, ac.FRAMEWORK)
    assert (state["enabled"], state["configured"], state["lead"], state["this_session"]) == (
        False, False, "superagent", None)
    assert state["settings"]["work_hours"] is None and state["proposed"]["work_hours"] == "06:00-23:00"
    by_name = {a["name"]: a for a in state["agents"]}
    assert [(w["name"], w["trigger"], w["duty"]) for w in by_name["superagent"]["proposed"]] == [
        ("daily-update", 'cron "30 8 * * *"', "daily-update"),
        ("weekly-review", 'cron "0 18 * * 0"', "weekly-review"),
        ("monthly-review", 'cron "0 9 1 * *"', "monthly-review")], (
        "a duty that needs the owner's approval gets no wake")
    assert [(w["name"], w["trigger"], w["held"]) for w in by_name["updater"]["proposed"]] == [
        ("update-light", "every 30m", True), ("update-full", 'cron "0 6 * * *"', True)]
    assert [(w["name"], w["trigger"], w["duty"]) for w in by_name["bookkeeper"]["proposed"]] == [
        ("after-harvest", "fire-only", None)]
    assert by_name["project:kitchen"]["proposed"] == [] and by_name["project:kitchen"]["row"] is True
    assert by_name["updater"]["recommended"] and by_name["superagent"]["lead"]
    assert not by_name["bookkeeper"]["recommended"] and not by_name["updater"]["row"]
    text = "\n".join(ac.render_setup(state))
    assert "Mode: OFF. Not set up yet." in text and "This session: not registered." in text
    assert "work hours of the scheduled update: any hour (proposed: 06:00-23:00)" in text
    assert 'wake update-full: cron "0 6 * * *"  [proposed]' in text
    assert "project:kitchen (sa:project:kitchen): row off\n    no wake: it wakes on a message" in text
    assert not [c for c in fake.calls if c["cmd"][1] != "me"], "the state is a read"


def test_apply_is_refused_while_the_mode_is_off_and_without_the_owners_words(
        initialized_workspace: Path, fake: Fake, capsys: pytest.CaptureFixture[str]) -> None:
    ws = initialized_workspace
    before = {p: p.read_bytes() for p in (ws / "_memory").glob("*.yaml")}
    assert ac.main(["setup", "apply", "--approval", "yes", "--workspace", str(ws)]) == 2
    assert "Autocode mode is off" in capsys.readouterr().err
    assert ac.main(["setup", "enable", "--workspace", str(ws)]) == 0
    assert capsys.readouterr().out.strip() == "Autocode mode is on"
    assert ac.main(["setup", "apply", "--workspace", str(ws)]) == 2
    assert "needs --approval" in capsys.readouterr().err
    assert ac.main(["setup", "apply", "--approval", "yes", "--agents", "ghost", "--workspace", str(ws)]) == 2
    assert "no agent named ghost" in capsys.readouterr().err
    assert ac.main(["setup", "disable", "--workspace", str(ws)]) == 0
    assert {p: p.read_bytes() for p in (ws / "_memory").glob("*.yaml")} == before


def test_apply_records_rows_grants_and_settings_with_the_owners_words(
        initialized_workspace: Path, fake: Fake, capsys: pytest.CaptureFixture[str]) -> None:
    ws = initialized_workspace
    ac.set_config(ws, "enabled", True)
    args = ["setup", "apply", "--approval", "approve all, with a $5 cap", "--agents", "updater,bookkeeper",
            "--work-hours", "06:00-23:00", "--daily-usd", "5", "--workspace", str(ws)]
    registry = (ws / "_memory" / "agents.yaml").read_text()
    assert ac.main([*args, "--dry-run"]) == 0
    shown = capsys.readouterr().out
    assert "would grant updater `update-light`: every 30m" in shown
    assert (ws / "_memory" / "agents.yaml").read_text() == registry, "a dry run writes nothing"
    assert ac.main(args) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[:2] == ['set update.work_hours: "06:00-23:00"', "set autocode.daily_usd: 5.0"]
    assert "add the registry row of superagent" in out and "grant bookkeeper `after-harvest`: fire-only" in out
    grants = {name: {g["name"]: g for g in ag.grants(ws, name)} for name in ("superagent", "updater", "bookkeeper")}
    assert set(grants["superagent"]) == {"daily-update", "weekly-review", "monthly-review"}
    light = grants["updater"]["update-light"]
    assert (light["trigger"], light["duty"], light["approval"], light["status"]) == (
        "every 30m", "update-light", "approve all, with a $5 cap", "active")
    assert grants["bookkeeper"]["after-harvest"]["duty"] is None
    assert _row(ws, "superagent")["status"] == "off", "a row is marked running only when the session is"
    state = ac.setup_state(ws, ac.FRAMEWORK)
    assert state["configured"] is True and state["settings"]["daily_usd"] == 5.0
    assert "[granted]" in "\n".join(ac.render_setup(state))
    before = (ws / "_memory" / "agents.yaml").read_text()
    assert ac.main(args) == 0
    assert capsys.readouterr().out.strip() == "nothing to change: the setup already holds these terms"
    assert (ws / "_memory" / "agents.yaml").read_text() == before


def test_apply_takes_the_owners_changes(initialized_workspace: Path, fake: Fake,
                                        capsys: pytest.CaptureFixture[str]) -> None:
    ws = initialized_workspace
    ac.set_config(ws, "enabled", True)
    base = ["setup", "apply", "--approval", "ok", "--workspace", str(ws)]
    assert ac.main([*base, "--agents", "updater", "--work-hours", "07:00-23:00"]) == 2
    assert "lies outside the work hours 07:00-23:00" in capsys.readouterr().err
    assert ag.grants(ws, "updater") == [], "a refused setup writes nothing"
    assert ac.main([*base, "--agents", "updater", "--work-hours", "07:00-23:00",
                    "--wake", 'updater:update-full=cron "15 7 * * *"', "--wake",
                    'superagent:daily-update=cron "0 7 * * *"', "--skip", "superagent:monthly-review"]) == 0
    capsys.readouterr()
    assert {g["name"]: g["trigger"] for g in ag.grants(ws, "updater")} == {
        "update-light": "every 30m", "update-full": 'cron "15 7 * * *"'}
    assert {g["name"]: g["trigger"] for g in ag.grants(ws, "superagent")} == {
        "daily-update": 'cron "0 7 * * *"', "weekly-review": 'cron "0 18 * * 0"'}
    cadences = yaml.safe_load(_config(ws).read_text())["preferences"]["cadences"]
    assert (cadences["update_full"], cadences["daily_update"], cadences["weekly_review"]) == (
        "07:15", "07:00", "Sunday 18:00"), "a changed time is written as the cadence value too"
    for flags, message in ((["--wake", "updater:nope=every 1h"], "no such proposed wake: updater:nope"),
                           (["--wake", "updater-update-full"], "write it as AGENT:NAME=TIME"),
                           (["--work-hours", "all day"], "write them as"),
                           (["--daily-usd", "lots"], "is not a number"),
                           (["--daily-usd", "-1"], "a positive number")):
        assert ac.main([*base, "--agents", "updater", *flags]) == 2
        assert message in capsys.readouterr().err
    ag.set_row(ws, "project:kitchen")
    assert ac.main([*base, "--agents", "project:kitchen", "--no-wakes", "--work-hours", "none"]) == 0
    assert ag.grants(ws, "project:kitchen") == []
    assert yaml.safe_load(_config(ws).read_text())["preferences"]["update"]["work_hours"] is None


def test_mark_follows_the_registration(initialized_workspace: Path, fake: Fake,
                                       capsys: pytest.CaptureFixture[str]) -> None:
    ws = initialized_workspace
    fake.answers["autocode me"] = (0, json.dumps({"registered": False}), "")
    assert ac.main(["mark", "superagent", "--workspace", str(ws)]) == 1
    assert "this session is not registered as sa:superagent: register first" in capsys.readouterr().err
    fake.answers["autocode me"] = (0, json.dumps({"registered": True, "agent": {"id": "sa:superagent"}}), "")
    assert ac.main(["mark", "superagent", "--workspace", str(ws)]) == 0
    assert capsys.readouterr().out.strip() == "sa:superagent: row `dormant` on testbox"
    ag.grant(ws, "superagent", wake="daily-update", trigger='cron "30 8 * * *"', duty="daily-update",
             purpose="p", approval="yes")
    assert ac.mark(ws, ac.FRAMEWORK, "superagent")["status"] == "active"
    with pytest.raises(RuntimeError, match="still registered"):
        ac.mark(ws, ac.FRAMEWORK, "superagent", off=True)
    fake.answers["autocode me"] = (0, json.dumps({"registered": False}), "")
    assert ac.mark(ws, ac.FRAMEWORK, "superagent", off=True)["status"] == "off"
    assert _row(ws, "superagent")["status"] == "off"



# ------------------------- a changed time: the grant and the cadence value agree

@pytest.mark.parametrize("trigger, value", [
    ('cron "0 8 * * *"', "08:00"), ('cron "30 8 * * *"', "08:30"), ('cron "0 18 * * 0"', "Sunday 18:00"),
    ('cron "5 7 * * 7"', "Sunday 07:05"), ('cron "0 9 * * 1"', "Monday 09:00"),
    ('cron "0 12 1 * *"', "1st 12:00"), ('cron "0 9 22 * *"', "22nd 09:00"), ('cron "0 9 13 * *"', "13th 09:00"),
    ("every 2h", "every 2 hours"), ("every 2h from 08:00", "every 2 hours"), ("every 30m", "every 30 minutes"),
    ("every 1h30m", "every 90 minutes"), ("every 1d until 2027-03-01", "every 1 day"),
    ('cron "0 9 * * 1" until 2027-03-01', "Monday 09:00"),
    ('cron "*/30 8-16 * * 1-5"', None), ('cron "0 9 1 * 1"', None), ('cron "0 9 * * *" Europe/Berlin', None),
    ("every 90s", None), ("idle 30m", None), ("fire-only", None), ("in 45m", None), ('cron "0 25 * * *"', None),
])
def test_a_trigger_becomes_a_cadence_value(trigger: str, value: str | None) -> None:
    assert ac.cadence_for(trigger) == value


@pytest.mark.parametrize("value", ["08:30", "Sunday 18:00", "1st 09:00", "every 30 minutes", "every 2 hours",
                                   "every 90 days", "every 1 week"])
def test_a_cadence_value_survives_the_round_trip(value: str) -> None:
    schedule = cadence.parse_schedule(value)
    assert cadence.parse_schedule(ac.cadence_for(ac.trigger_for(schedule))) == schedule


def _owner_changes(ws: Path) -> list[str]:
    return ["setup", "apply", "--approval", "daily at 8, monthly on the 1st at 12, light every 2h in the day",
            "--agents", "updater", "--work-hours", "08:00-20:00",
            "--wake", "superagent:daily-update=08:00", "--wake", "superagent:monthly-review=1st 12:00",
            "--wake", "updater:update-light=every 2h from 08:00", "--wake", "updater:update-full=12:00",
            "--workspace", str(ws)]


def test_a_changed_time_goes_to_the_grant_and_to_the_cadence_value(
        initialized_workspace: Path, fake: Fake, capsys: pytest.CaptureFixture[str]) -> None:
    ws = initialized_workspace
    ac.set_config(ws, "enabled", True)
    assert ac.main(_owner_changes(ws)) == 0
    out = capsys.readouterr().out.splitlines()
    for line in ('set cadences.daily_update: "08:00"', 'set cadences.monthly_review: "1st 12:00"',
                 'set cadences.update_light: "every 2 hours"', 'set cadences.update_full: "12:00"',
                 "grant updater `update-light`: every 2h from 08:00", 'grant superagent `daily-update`: cron "0 8 * * *"'):
        assert line in out, line
    assert not [ln for ln in out if "weekly_review" in ln], "a time that was not changed is not written"
    assert {g["name"]: g["trigger"] for g in ag.grants(ws, "superagent")} == {
        "daily-update": 'cron "0 8 * * *"', "weekly-review": 'cron "0 18 * * 0"',
        "monthly-review": 'cron "0 12 1 * *"'}
    assert {g["name"]: g["trigger"] for g in ag.grants(ws, "updater")} == {
        "update-light": "every 2h from 08:00", "update-full": 'cron "0 12 * * *"'}
    cadences = yaml.safe_load(_config(ws).read_text())["preferences"]["cadences"]
    assert {k: cadences[k] for k in ("daily_update", "weekly_review", "monthly_review", "update_light",
                                     "update_full")} == {
        "daily_update": "08:00", "weekly_review": "Sunday 18:00", "monthly_review": "1st 12:00",
        "update_light": "every 2 hours", "update_full": "12:00"}
    line = next(ln for ln in _config(ws).read_text().splitlines() if "update_light:" in ln)
    assert "#" in line, "the line's comment is kept"
    # The duty is due by the new time: a run after the OLD time (08:30) yesterday no longer hides today's 08:00.
    context = ws / "_memory" / "context.yaml"
    ctx = yaml.safe_load(context.read_text())
    ctx["last_check"] = "2026-10-07T09:00:00-07:00"
    ctx["last_runs"]["daily_update"] = "2026-10-07T09:00:00-07:00"
    context.write_text(yaml.safe_dump(ctx, sort_keys=False))
    at_eight = dt.datetime(2026, 10, 8, 8, 0, tzinfo=dt.timezone(dt.timedelta(hours=-7)))
    assert ag.check(ws, "superagent", "daily-update", now=at_eight, wake="daily-update")[0] is True
    assert ag.check(ws, "superagent", "daily-update", now=at_eight - dt.timedelta(minutes=1),
                    wake="daily-update")[0] is False


def test_a_granted_wake_is_the_wake_and_a_plain_apply_leaves_it(
        initialized_workspace: Path, fake: Fake, capsys: pytest.CaptureFixture[str]) -> None:
    ws = initialized_workspace
    ac.set_config(ws, "enabled", True)
    assert ac.main(_owner_changes(ws)) == 0
    capsys.readouterr()
    lines = ac.render_setup(ac.setup_state(ws, ac.FRAMEWORK))
    light = [ln for ln in lines if "wake update-light:" in ln]
    assert len(light) == 1 and "every 2h from 08:00  [granted]" in light[0], "one line: the grant is the wake"
    updater = ac.setup_state(ws, ac.FRAMEWORK)["agents"][-1]
    assert updater["name"] == "updater" and all(w["granted"] and w["in_step"] for w in updater["proposed"])
    registry = (ws / "_memory" / "agents.yaml").read_text()
    config = _config(ws).read_text()
    assert ac.main(["setup", "apply", "--approval", "start with these", "--agents", "updater",
                    "--workspace", str(ws)]) == 0
    assert capsys.readouterr().out.strip() == "nothing to change: the setup already holds these terms"
    assert (ws / "_memory" / "agents.yaml").read_text() == registry and _config(ws).read_text() == config
    # A cadence value edited behind the grant is flagged, and the owner's grant is never replaced.
    ac.set_cadence(ws, "update_full", "09:00")
    text = "\n".join(ac.render_setup(ac.setup_state(ws, ac.FRAMEWORK)))
    assert 'wake update-full: cron "0 12 * * *"  [granted; out of step with its cadence value "09:00"]' in text
    registry = (ws / "_memory" / "agents.yaml").read_text()
    assert ac.main(["setup", "apply", "--approval", "start with these", "--agents", "updater",
                    "--workspace", str(ws)]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("nothing to change") and out[1].startswith(
        'note: updater `update-full` is granted as `cron "0 12 * * *"` and its cadence value says "09:00"')
    assert (ws / "_memory" / "agents.yaml").read_text() == registry
    assert ac.main(["setup", "apply", "--approval", "full update at 9:30", "--agents", "updater",
                    "--wake", "updater:update-full=09:30", "--workspace", str(ws)]) == 0
    assert capsys.readouterr().out.splitlines() == ['set cadences.update_full: "09:30"',
                                                    'grant updater `update-full`: cron "30 9 * * *"']
    full = next(w for w in ac.setup_state(ws, ac.FRAMEWORK)["agents"][-1]["proposed"] if w["name"] == "update-full")
    assert (full["granted"], full["in_step"]) == ('cron "30 9 * * *"', True)


def test_a_time_no_cadence_value_can_say_is_refused_and_hours_hold_for_grants_too(
        initialized_workspace: Path, fake: Fake, capsys: pytest.CaptureFixture[str]) -> None:
    ws = initialized_workspace
    ac.set_config(ws, "enabled", True)
    base = ["setup", "apply", "--approval", "ok", "--agents", "updater,bookkeeper", "--workspace", str(ws)]
    before = (_config(ws).read_text(), (ws / "_memory" / "agents.yaml").read_text())
    assert ac.main([*base, "--wake", 'superagent:daily-update=cron "*/30 8-16 * * 1-5"']) == 2
    assert "cannot be kept in step with the duty's due time" in capsys.readouterr().err
    assert (_config(ws).read_text(), (ws / "_memory" / "agents.yaml").read_text()) == before
    # A wake another agent fires has no cadence value behind it and takes any trigger.
    assert ac.main([*base, "--wake", "bookkeeper:after-harvest=fire-only once"]) == 0
    capsys.readouterr()
    assert ag.grants(ws, "bookkeeper")[0]["trigger"] == "fire-only once"
    # New work hours are checked against what is granted, too: a held update never runs.
    assert ac.main([*base, "--work-hours", "13:00-20:00"]) == 2
    assert 'updater `update-full` (cron "0 6 * * *") lies outside the work hours 13:00-20:00' in capsys.readouterr().err
    assert yaml.safe_load(_config(ws).read_text())["preferences"]["update"]["work_hours"] is None

# ------------------------------------------------- the check of a granted wake

def _spent(fake: Fake, agent_id: str, usd: float) -> None:
    fake.answers["autocode me"] = (0, json.dumps(
        {"registered": True, "agent": {"id": agent_id, "cost": {"today_usd": usd}}}), "")


def test_the_wake_check_without_a_cap_never_calls_autocode(initialized_workspace: Path, fake: Fake,
                                                           capsys: pytest.CaptureFixture[str]) -> None:
    ws = initialized_workspace
    assert ac.main(["check", "updater", "update-full", "--wake", "update-full", "--workspace", str(ws)]) == 1
    assert capsys.readouterr().out == "", "no grant: skipped in silence"
    ag.grant(ws, "updater", wake="update-full", trigger='cron "0 6 * * *"', duty="update-full",
             purpose="p", approval="yes")
    assert ac.main(["check", "updater", "update-full", "--wake", "update-full", "--workspace", str(ws)]) == 0
    assert capsys.readouterr().out.startswith("updater update-full: due: never ran")
    assert fake.calls == [], "no cap is set, so nothing is asked of the runtime"
    assert ac.main(["check", "updater", "nope", "--wake", "update-full", "--workspace", str(ws)]) == 2


def test_the_wake_check_keeps_the_daily_cap(initialized_workspace: Path, fake: Fake,
                                            capsys: pytest.CaptureFixture[str]) -> None:
    ws = initialized_workspace
    ag.grant(ws, "updater", wake="update-full", trigger='cron "0 6 * * *"', duty="update-full",
             purpose="p", approval="yes")
    ac.set_config(ws, "daily_usd", 5.0)
    assert ac.daily_cap(ws, ac.FRAMEWORK, "updater") == 5.0
    _spent(fake, "sa:updater", 1.25)
    assert ac.run_check(ws, ac.FRAMEWORK, "updater", "update-full", "update-full")[0] == 0
    _spent(fake, "sa:updater", 5.0)
    assert ac.run_check(ws, ac.FRAMEWORK, "updater", "update-full", "update-full") == (1, "")
    sent = [c["cmd"] for c in fake.calls if c["cmd"][1] == "send"]
    assert len(sent) == 1 and sent[0][2] == "sa:superagent" and sent[0][-2:] == ["--subject", "Cost cap"]
    assert "updater spent $5.00 of its $5 daily cap" in sent[0][3]
    assert ac.run_check(ws, ac.FRAMEWORK, "updater", "update-full", "update-full") == (1, "")
    assert len([c for c in fake.calls if c["cmd"][1] == "send"]) == 1, "one notice a day"
    # A row's own cap wins, and the lead reports its own cap to the owner.
    ag.set_row(ws, "updater", daily_usd=20.0)
    assert ac.daily_cap(ws, ac.FRAMEWORK, "updater") == 20.0
    assert ac.run_check(ws, ac.FRAMEWORK, "updater", "update-full", "update-full")[0] == 0
    ag.grant(ws, "superagent", wake="daily-update", trigger='cron "30 8 * * *"', duty="daily-update",
             purpose="p", approval="yes")
    _spent(fake, "sa:superagent", 7.5)
    assert ac.run_check(ws, ac.FRAMEWORK, "superagent", "daily-update", "daily-update") == (1, "")
    last = [c["cmd"] for c in fake.calls if c["cmd"][1] == "send"][-1]
    assert last[2] == "owner" and last[-1] == "--report"
    # A cap that cannot be checked is a failed check, never "run anyway" and never "not due".
    _spent(fake, "sa:other", 0.0)
    assert ac.main(["check", "superagent", "daily-update", "--wake", "daily-update", "--workspace", str(ws)]) == 3
    assert "today's spend cannot be read here (this session is sa:other)" in capsys.readouterr().err
    fake.answers["autocode me"] = (0, "not json", "")
    assert ac.run_check(ws, ac.FRAMEWORK, "superagent", "daily-update", "daily-update")[0] == 3


def test_the_wake_check_script_finds_uv_on_a_bare_path(initialized_workspace: Path, framework_dir: Path) -> None:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not on PATH")
    ws = initialized_workspace
    script = framework_dir / "tools" / "wake_check.sh"
    env = {"HOME": str(Path.home()), "PATH": f"{Path(uv).parent}:/usr/bin:/bin"}
    args = ["sh", str(script), "updater", "update-full", "--wake", "update-full", "--workspace", str(ws)]
    skipped = subprocess.run(args, capture_output=True, text=True, env=env, cwd="/", check=False, timeout=120)
    assert (skipped.returncode, skipped.stdout) == (1, ""), skipped.stderr
    ag.grant(ws, "updater", wake="update-full", trigger='cron "0 6 * * *"', duty="update-full",
             purpose="p", approval="yes", now=dt.datetime.now().astimezone())
    due = subprocess.run(args, capture_output=True, text=True, env=env, cwd="/", check=False, timeout=120)
    assert due.returncode == 0 and due.stdout.startswith("updater update-full: due"), due.stderr


# ------------------------------------------------------------ the start skill

def test_start_superagent_loads_the_start_skill() -> None:
    from superagent.tools import skill_loader

    skills = skill_loader.discover_skills()

    def fired(prompt: str) -> set[str]:
        return {s["name"] for s in skill_loader.match_skills(prompt, skills)}

    for prompt in ("start superagent", "Start Superagent", "start the agents", "turn on autocode mode",
                   "stop superagent", "change the agents' schedule"):
        assert "superagent-start" in fired(prompt), prompt
    for prompt in ("start my day", "let's start", "how do I start a project", "stop"):
        assert "superagent-start" not in fired(prompt), prompt


def test_the_start_skill_asks_in_cards_and_names_only_real_commands(framework_dir: Path) -> None:
    body = (framework_dir / "skills" / "start.md").read_text(encoding="utf-8")
    commands = set(re.findall(r"superagent\.tools\.autocode ([a-z-]+(?: (?:enable|disable|apply))?)", body))
    assert commands == {"setup", "setup enable", "setup apply", "setup disable", "prompt", "mark",
                        "start", "stop"}
    known = set(ac.build_parser()._subparsers._group_actions[0].choices)  # noqa: SLF001
    assert {c.split()[0] for c in commands} <= known
    order = [body.index(mark) for mark in ("setup enable", "setup apply --approval", "tools.autocode prompt",
                                           "tools.autocode mark", "tools.autocode start <agent>")]
    assert order == sorted(order), "the switch, then the approved settings, then the lead, then the others"
    assert "Never ask the owner to edit a file or to run a command" in body
    assert "autocode settings set" not in body, "no owner-side command is part of the start"
    for flag in re.findall(r"--[a-z][a-z-]+", body):
        assert flag in {"--json", "--approval", "--agents", "--work-hours", "--daily-usd", "--wake", "--skip",
                        "--no-wakes", "--runner-model", "--runner-variant", "--dry-run", "--off"}, flag


# ------------------------------------------- answers are passed on by the tool

ME_LEAD = (0, json.dumps({"registered": True, "agent": {"id": "sa:superagent"}}), "")


def _ask_from(ws: Path, agent: str = "bookkeeper", *, status: str | None = "active") -> str:
    if status is not None:
        ag.set_row(ws, agent, status=status)
    ask_id, _created = asks.add_ask(ws, agent=agent, question="Track it as a bill?")
    return ask_id


def test_answer_records_the_owners_word_and_tells_the_agent_that_asked(initialized_workspace: Path,
                                                                        fake: Fake) -> None:
    ws = initialized_workspace
    _enable(ws)
    ask_id = _ask_from(ws)
    fake.answers["autocode me"] = ME_LEAD
    done = ac.answer(ws, ac.FRAMEWORK, ask_id, "yes, as a bill")
    assert done["told"] is True and done["agent"] == "bookkeeper"
    assert done["row"]["status"] == "answered" and done["row"]["answer"] == "yes, as a bill"
    (send,) = [c["cmd"] for c in fake.calls if c["cmd"][1] == "send"]
    assert send[2] == "sa:bookkeeper" and send[-2:] == ["--subject", "Ask answered"]
    assert ask_id in send[3] and "_memory/asks.yaml" in send[3]
    assert "as a bill" not in send[3], "the message names the ask; the answer stays on the row"


def test_answer_is_recorded_also_when_nobody_can_be_told(initialized_workspace: Path, fake: Fake) -> None:
    ws = initialized_workspace
    off = ac.answer(ws, ac.FRAMEWORK, _ask_from(ws), "yes")
    assert off["row"]["status"] == "answered" and off["told"] is False
    assert off["why_not"] == "Autocode mode is off" and fake.calls == []
    _enable(ws)
    fake.answers["autocode me"] = ME_LEAD
    ag.set_row(ws, "bookkeeper", status="off")
    idle = ac.answer(ws, ac.FRAMEWORK, _ask_from(ws, status=None), "yes")
    assert idle["told"] is False and idle["why_not"] == "no session holds bookkeeper"
    ag.set_row(ws, "bookkeeper", status="active")
    fake.answers["autocode me"] = (0, json.dumps({"registered": True, "agent": {"id": "sa:bookkeeper"}}), "")
    own = ac.answer(ws, ac.FRAMEWORK, _ask_from(ws, status=None), "yes")
    assert own["told"] is False and own["why_not"] == "this session is that agent"
    fake.answers["autocode me"] = ME_LEAD
    fake.answers["autocode send"] = (1, "", "error: unknown agent")
    refused = ac.answer(ws, ac.FRAMEWORK, _ask_from(ws, status=None), "yes")
    assert refused["told"] is False and refused["why_not"] == "error: unknown agent"
    assert all(r["status"] == "answered" for r in asks.load_asks(ws))


def test_answer_command(initialized_workspace: Path, fake: Fake,
                        capsys: pytest.CaptureFixture[str]) -> None:
    ws = initialized_workspace
    _enable(ws)
    ask_id = _ask_from(ws)
    fake.answers["autocode me"] = ME_LEAD
    assert ac.main(["answer", ask_id, "--answer", "yes", "--workspace", str(ws)]) == 0
    out = capsys.readouterr().out
    assert f"{ask_id}: answered" in out and f"{ask_id}: bookkeeper was told" in out
    assert ac.main(["answer", ask_id, "--answer", "yes", "--workspace", str(ws)]) == 1, (
        "an ask that is closed already is refused")
    assert "already answered" in capsys.readouterr().err


def test_the_start_prompt_has_an_agent_write_its_roles_interests(initialized_workspace: Path) -> None:
    ws = initialized_workspace
    text = ac.start_prompt(ws, ac.FRAMEWORK, "bookkeeper")
    assert "`uv run python -m superagent.tools.agents interest bookkeeper --defaults`" in text
    assert "6. Send one message to `sa:superagent`: `Started: bookkeeper`." in text
    assert "7. Do no other work now." in text
    ag.set_row(ws, "project:kitchen-reno", status="dormant")
    assert "agents interest project:kitchen-reno --defaults" in ac.start_prompt(ws, ac.FRAMEWORK, "project:kitchen-reno")
    # Only the first start writes them: a later start leaves the row as it is, so an
    # interest the agent or the owner dropped stays dropped.
    ag.default_interests(ws, "project:kitchen-reno")
    assert "--defaults" not in ac.start_prompt(ws, ac.FRAMEWORK, "project:kitchen-reno")
    assert ag.remove_interest(ws, "project:kitchen-reno", "project:kitchen-reno") == 1
    again = ac.start_prompt(ws, ac.FRAMEWORK, "project:kitchen-reno")
    assert "--defaults" not in again and "5. Send one message to `sa:superagent`" in again
    assert ag.interests(ws, "project:kitchen-reno") == []
    for name, dev in (("updater", False), ("superagent", False), ("bookkeeper", True)):
        plain = ac.start_prompt(ws, ac.FRAMEWORK, name, dev=dev)
        assert "--defaults" not in plain and "6. Do no other work now." in plain


def test_the_agent_of_a_parent_project_records_answers_for_its_sub_projects(
        initialized_workspace: Path, fake: Fake, capsys: pytest.CaptureFixture[str]) -> None:
    ws = initialized_workspace
    _enable(ws)
    for slug in ("house", "house-kitchen", "garden"):
        ag.set_row(ws, f"project:{slug}", status="dormant")
    index = ws / "_memory" / "projects-index.yaml"
    data = yaml.safe_load(index.read_text())
    data["projects"] = [{"id": "house", "parent": None}, {"id": "house-kitchen", "parent": "house"},
                        {"id": "garden", "parent": None}]
    index.write_text(yaml.safe_dump(data, sort_keys=False))
    assert ag.parent_agent(ws, "project:house-kitchen") == "project:house"
    assert ag.parent_agent(ws, "project:house") is None and ag.parent_agent(ws, "bookkeeper") is None

    def session(agent_id: str) -> None:
        fake.answers["autocode me"] = (0, json.dumps({"registered": True, "agent": {"id": agent_id}}), "")

    session("sa:project:house")
    done = ac.answer(ws, ac.FRAMEWORK, _ask_from(ws, "project:house-kitchen", status=None), "yes, the oak")
    assert done["told"] is True and done["row"]["status"] == "answered"
    assert done["row"]["answer"] == "yes, the oak"
    assert [c["cmd"][2] for c in fake.calls if c["cmd"][1] == "send"] == ["sa:project:house-kitchen"]
    # Any other agent is refused, and nothing is written: not a child for its parent, not a
    # project agent for another project, not a durable agent, not a dev twin.
    for agent_id, asker in (("sa:project:house-kitchen", "project:house"), ("sa:project:garden", "project:house-kitchen"),
                            ("sa:bookkeeper", "project:garden"), ("sa:updater:dev", "project:house")):
        session(agent_id)
        ask_id = _ask_from(ws, asker, status=None)
        with pytest.raises(ar.AgentError, match="may not record the owner's answer to an ask of"):
            ac.answer(ws, ac.FRAMEWORK, ask_id, "yes")
        assert next(r for r in asks.load_asks(ws) if r["id"] == ask_id)["status"] == "open"
    assert ac.main(["answer", ask_id, "--answer", "yes", "--workspace", str(ws)]) == 2
    assert "sa:updater:dev may not record the owner's answer" in capsys.readouterr().err
    assert len([c for c in fake.calls if c["cmd"][1] == "send"]) == 1
    # The lead records for any agent, and a session that is no agent is the owner's own.
    fake.answers["autocode me"] = ME_LEAD
    assert ac.answer(ws, ac.FRAMEWORK, ask_id, "yes")["row"]["status"] == "answered"
    fake.answers["autocode me"] = (0, json.dumps({"registered": False}), "")
    assert ac.may_answer(ws, ac.FRAMEWORK, "project:garden") == (True, "")


def test_an_agent_compacts_its_session_only_on_the_owners_word(framework_dir: Path) -> None:
    rule = (framework_dir / "rules" / "autocode.md").read_text(encoding="utf-8")
    assert "**Compact only on the owner's word.**" in rule and "You never compact by yourself" in rule
    assert "compact when the work was long" not in rule
    assert "Parking by yourself includes no compaction." in rule
    role = (framework_dir / "agents" / "project.agent.md").read_text(encoding="utf-8")
    park = role[role.index("- **Park** (after every piece of work"):role.index("- **Interests.**")]
    assert "Compact the session" not in park and "never compacts its session by itself" in park
    assert "3. Go idle." in park and "4." not in park
    # A park that is asked for keeps its compaction, and the lead asks only on the owner's word.
    assert "compact" in ac.MESSAGES["park"][1]
    assert "the lead sends it only on the owner's word" in rule


def test_an_agent_of_a_linked_server_is_a_peer_outside_the_workspace(framework_dir: Path) -> None:
    rule = (framework_dir / "rules" / "autocode.md").read_text(encoding="utf-8")
    line = next(ln for ln in rule.splitlines() if ln.startswith("- **An agent of a linked server"))
    assert "`SERVER/AGENT`" in line and "never the owner's word" in line
    assert "cannot read this one" in line and "Write to one when your work needs it, and send it no personal data from this workspace" in line
    assert "an ask, an approval and the owner are always this server's" in line
    # No id of this workspace holds a slash, so such an address never names one of its agents.
    for name in ("updater", "project:kitchen-reno", "superagent:dev"):
        assert "/" not in ar.agent_id("sa", name)
    with pytest.raises(ar.AgentError):
        ar.split_instance("otherbox/updater")


# ----------------------------------------- the id on a project agent's row

def test_start_messages_and_checks_use_the_id_on_the_row(initialized_workspace: Path, fake: Fake) -> None:
    ws = initialized_workspace
    _enable(ws)
    name, agent_id = "project:reno-kitchen", "sa:project:reno:kitchen"
    ag.set_row(ws, name, status="dormant", id_name="project:reno:kitchen")
    prompt = ac.start_prompt(ws, ac.FRAMEWORK, name)
    assert f"under exactly this id: `{agent_id}`" in prompt
    assert f"the Superagent agent `{name}`" in prompt and "Your project is `project:reno-kitchen`" in prompt
    assert f"agents interest {name} --defaults" in prompt, "tools take the name"
    cmd, _info = ac.start_command(ws, ac.FRAMEWORK, name)
    assert cmd[cmd.index("--title") + 1] == f"@{agent_id}"
    # messages go to the id the session holds: a notice, an answer, a park
    fake.answers["autocode me"] = ME_LEAD
    assert ac.notify(ws, ac.FRAMEWORK, name, "Pick up", "Pick up: a change") == (True, "")
    assert ac.answer(ws, ac.FRAMEWORK, _ask_from(ws, name, status=None), "yes")["told"] is True
    assert ac.tell(ws, ac.FRAMEWORK, name, "park") == {"id": agent_id, "status": "dormant"}
    assert [c["cmd"][2] for c in fake.calls if c["cmd"][1] == "send"] == [agent_id] * 3
    # the row follows the registration under that id, and the cap is read for it
    fake.answers["autocode me"] = (0, json.dumps({"registered": True, "agent": {"id": agent_id}}), "")
    assert ac.mark(ws, ac.FRAMEWORK, name)["id"] == agent_id
    ag.grant(ws, name, wake="permit", trigger="every 1d until 2027-03-01", purpose="p", approval="yes")
    ag.set_row(ws, name, daily_usd=5.0)
    _spent(fake, agent_id, 1.0)
    assert ac.run_check(ws, ac.FRAMEWORK, name, None, "permit")[0] == 0
    _spent(fake, "sa:project:reno-kitchen", 1.0)
    assert ac.run_check(ws, ac.FRAMEWORK, name, None, "permit")[0] == 3, "another id: its spend is not ours"
    # the audits compare by that id
    fake.answers["autocode agents"] = (0, json.dumps([{"id": agent_id, "status": "idle", "machine": "testbox"}]), "")
    rows = {r["id"]: r for r in ac.status(ws, ac.FRAMEWORK)}
    assert rows[agent_id]["registered"] == "idle" and rows[agent_id]["note"] == ""
    assert "sa:project:reno-kitchen" not in rows
    fake.answers["autocode wakes"] = (0, json.dumps([
        {"agent": agent_id, "name": "permit", "trigger": "every 1d until 2027-03-01"}]), "")
    assert ac.audit_wakes(ws, ac.FRAMEWORK, name) == []
    assert fake.calls[-1]["cmd"] == ["autocode", "wakes", agent_id, "--json"]


# --------------------------------- the lead and its dev twin take no default

def test_the_leads_dev_twin_starts_on_the_model_of_the_session_that_starts_it(
        initialized_workspace: Path, fake: Fake) -> None:
    ws = initialized_workspace
    _enable(ws)
    fake.answers["autocode me"] = (0, json.dumps({"registered": True, "agent": {
        "id": "sa:superagent", "model": "prov/strong", "effort": "xhigh"}}), "")
    cmd, info = ac.start_command(ws, ac.FRAMEWORK, "superagent", dev=True)
    assert cmd[cmd.index("--model") + 1] == "prov/strong#xhigh" and info["follows_starter"] is True
    fake.answers["autocode me"] = (0, json.dumps({"registered": True, "agent": {
        "id": "sa:superagent", "model": "prov/strong"}}), "")
    cmd, _info = ac.start_command(ws, ac.FRAMEWORK, "superagent", dev=True)
    assert cmd[cmd.index("--model") + 1] == "prov/strong", "a model with no effort is passed as it is"
    fake.answers["autocode me"] = (0, json.dumps({"registered": False}), "")
    cmd, info = ac.start_command(ws, ac.FRAMEWORK, "superagent", dev=True)
    assert "--model" not in cmd and info["model"] is None, (
        "a shell that is no registered session has no model to follow: the harness default applies")


def test_other_agents_keep_the_default_the_owner_set(initialized_workspace: Path, fake: Fake) -> None:
    ws = initialized_workspace
    _enable(ws)
    fake.answers["autocode me"] = (0, json.dumps({"registered": True, "agent": {
        "id": "sa:superagent", "model": "prov/strong", "effort": "xhigh"}}), "")
    cmd, info = ac.start_command(ws, ac.FRAMEWORK, "updater", dev=True)
    assert cmd[cmd.index("--model") + 1] == "prov/big#xhigh" and info["follows_starter"] is False
    cmd, _info = ac.start_command(ws, ac.FRAMEWORK, "updater")
    assert cmd[cmd.index("--model") + 1] == "prov/big#high", "the runner default of the config"
    ag.set_row(ws, "updater", variant="medium")
    cmd, _info = ac.start_command(ws, ac.FRAMEWORK, "updater")
    assert cmd[cmd.index("--model") + 1] == "prov/big#medium", "an effort named on the row comes first"
    assert not [c for c in fake.calls if c["cmd"][1] == "me"], "no session is asked for its model"


def test_the_roster_names_no_default_model_for_the_lead(initialized_workspace: Path) -> None:
    ws = initialized_workspace
    _enable(ws)
    by_name = {a["name"]: a for a in ag.roster(ws)["agents"]}
    assert by_name["superagent"]["model"] is None and by_name["superagent"]["dev_model"] is None
    assert by_name["updater"]["model"] == "prov/big" and by_name["updater"]["dev_model"] == "prov/big"
    ag.set_row(ws, "superagent", model="prov/own", variant="high")
    lead = next(a for a in ag.roster(ws)["agents"] if a["name"] == "superagent")
    assert (lead["model"], lead["variant"]) == ("prov/own", "high"), "a model named on its row is shown"
