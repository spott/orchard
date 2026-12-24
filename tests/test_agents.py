"""0.11: `dev agent`, the host side. `inside.py` has its own tests."""

from __future__ import annotations

import io
import json
from datetime import timedelta

import pytest

from orchard import cli, front_door
from orchard.agents import GATEWAY, AgentError, Agents
from orchard.workspace import KEY

from .conftest import FROZEN
from .test_v04 import gh, gh_cfg, gmgr  # noqa: F401


class Inside:
    """Stands in for inside.py: records what was asked, answers from `out`."""

    def __init__(self):
        self.calls = []
        self.out = {
            "snapshot": {"sessions": [], "idle_worktrees": []},
            "launch": {"terminal": "t1", "cwd": "/w", "branch": "agent/x", "worktree": "x", "not_copied": []},
            "task": {"answer": "42", "seconds": 3, "notes": [], "refused": [], "truncated": False},
            "cancel": {"stopped": True}, "read": {"text": "hello"}, "send": {"sent": True},
            "interrupt": {"result": {}}, "cleanup": {"removed": ["iac/x"], "kept": []},
        }

    def __call__(self, ws, verb, args, timeout):
        self.calls.append((ws.name, verb, args))
        got = self.out[verb]
        if isinstance(got, Exception):
            raise got
        return json.loads(json.dumps(got))

    def verbs(self):
        return [c[1] for c in self.calls]


@pytest.fixture
def inside():
    return Inside()


@pytest.fixture
def make(gmgr, inside):  # noqa: F811
    def build(**kw):
        a = Agents(gmgr, **kw)
        a._inside = inside
        return a
    return build


def _busy(launch, state="working", by=GATEWAY):
    return {"terminal": "t9", "agent": "claude", "state": state, "launch": launch, "by": by}


# -- launching --------------------------------------------------------------------


def test_launch_makes_the_workspace_and_records_the_session(make, gmgr, inc, inside):  # noqa: F811
    jobs = []
    a = make(spawn=jobs.append)
    rec = a.launch("fix.iac", "  fix it  ")
    # Answered before anything is made.
    assert rec["state"] == "starting" and rec["new_workspace"] is True and gmgr.get("fix.iac") is None
    jobs.pop()()
    assert gmgr.require("fix.iac").repos() == ["spott/iac"]
    name, verb, args = inside.calls[-1]
    assert (name, verb) == ("fix.iac", "launch")
    assert args["prompt"] == "fix it" and args["default_repo"] == "iac" and args["worktree"] == "new"
    done = a._load(rec["id"])
    assert done["state"] == "running" and done["session"] == "fix.iac/t1" and done["branch"] == "agent/x"


def test_launch_into_an_existing_workspace(make, gmgr):  # noqa: F811
    gmgr.create("iac")
    assert make().launch("iac", "go")["new_workspace"] is False


def test_a_mistyped_repository_makes_nothing(make, inc):
    with pytest.raises(AgentError, match="no repository spott/icd") as e:
        make().launch("fix.icd", "go")
    assert e.value.code == "not_found" and inc.inst == {}


def test_a_failed_clone_fails_the_launch(make, inc, inside, monkeypatch, gmgr):  # noqa: F811
    monkeypatch.setattr(gmgr, "_clone", lambda ws, repo: gmgr._note_clone(ws, "failed: no route"))
    a = make()
    rec = a._load(a.launch("fix.iac", "go")["id"])
    assert rec["state"] == "failed" and rec["error"]["code"] == "clone" and "launch" not in inside.verbs()


def test_a_repeated_launch_is_the_same_launch(make, gmgr, inside):  # noqa: F811
    gmgr.create("iac")
    a = make()
    first = a.launch("iac", "go")
    again = a.launch("iac", "go")
    assert again["id"] == first["id"] and again["repeated"] is True and inside.verbs().count("launch") == 1
    assert a.launch("iac", "something else")["id"] != first["id"]
    gmgr.now = lambda: FROZEN + timedelta(minutes=11)
    assert a.launch("iac", "go")["id"] != first["id"]


def test_a_failed_launch_may_be_repeated(make, gmgr, inside):  # noqa: F811
    gmgr.create("iac")
    inside.out["launch"] = AgentError("fetch", "offline")
    a = make()
    first = a.launch("iac", "go")
    assert a._load(first["id"])["error"] == {"code": "fetch", "message": "offline"}
    assert a.launch("iac", "go")["id"] != first["id"]


def test_a_lost_worker_is_reported(make, gmgr):  # noqa: F811
    gmgr.create("iac")
    a = make(spawn=lambda job: None)
    rec = a.launch("iac", "go")
    assert a._load(rec["id"])["state"] == "starting"
    gmgr.now = lambda: FROZEN + timedelta(minutes=16)
    assert a._load(rec["id"])["error"]["code"] == "lost"


@pytest.mark.parametrize("kw", [
    {"agent": "bash"}, {"label": "Not OK"}, {"label": "-x"}, {"base": "--upload-pack=x"}, {"base": "a/../b"},
    {"worktree": "../etc"}, {"worktree": ".git"}, {"worktree": "main", "base": "dev"}, {"repo": "../x"},
])
def test_launch_refuses_bad_input(make, gmgr, inside, kw):  # noqa: F811
    gmgr.create("iac")
    with pytest.raises(AgentError):
        make().launch("iac", "go", **kw)
    assert inside.calls == []


@pytest.mark.parametrize("prompt", ["", " \n", "x" * 70_000, "a\0b"])
def test_prompts_have_bounds(make, gmgr, prompt):  # noqa: F811
    gmgr.create("iac")
    for call in (lambda a: a.launch("iac", prompt), lambda a: a.task_run("iac", prompt), lambda a: a.send("iac/t1", prompt)):
        with pytest.raises(AgentError):
            call(make())


# -- the gateway's limit ----------------------------------------------------------------


def test_gateway_limit_counts_only_its_agents_at_work(make, gmgr, inside):  # noqa: F811
    gmgr.create("iac")
    gmgr.cfg.agents_gateway_limit = 2
    inside.out["snapshot"]["sessions"] = [
        _busy("l-1", "done"), _busy("l-2", "idle"), _busy("x", by="operator"), _busy(None, by=None), _busy("l-3", "blocked"),
    ]
    a = make(by=GATEWAY, spawn=lambda job: None)
    a.launch("iac", "one")  # l-3 and this one: full
    with pytest.raises(AgentError, match="limit is 2") as e:
        a.launch("iac", "two")
    assert e.value.code == "limit"
    with pytest.raises(AgentError, match="limit is 2"):
        a.task_run("iac", "question")
    make(spawn=lambda job: None).launch("iac", "two")  # an operator is not limited


def test_a_running_launch_is_counted_once(make, gmgr, inside):  # noqa: F811
    gmgr.create("iac")
    gmgr.cfg.agents_gateway_limit = 2
    a = make(by=GATEWAY)
    rec = a.launch("iac", "one")
    inside.out["snapshot"]["sessions"] = [_busy(rec["id"])]
    a.launch("iac", "two")


# -- one-shot tasks ------------------------------------------------------------------------


def test_task_returns_the_answer(make, gmgr, inside):  # noqa: F811
    gmgr.create("iac")
    got = make().task_run("iac", "what?", wait=5)
    assert got["state"] == "done" and got["answer"] == "42"
    args = inside.calls[-1][2]
    assert args["timeout"] == 1800 and args["update"] is False


def test_task_never_creates_a_workspace(make, inc):
    with pytest.raises(AgentError) as e:
        make().task_run("typo", "what?")
    assert e.value.code == "not_found" and inc.inst == {}


def test_task_starts_a_stopped_workspace(make, gmgr):  # noqa: F811
    gmgr.create("iac")
    gmgr.stop("iac")
    assert make().task_run("iac", "what?", wait=1)["state"] == "done" and gmgr.require("iac").running


def test_task_uses_the_default_workspace_and_updates_it(make, gmgr, inside):  # noqa: F811
    with pytest.raises(AgentError, match="no default"):
        make().task_run(None, "what?")
    gmgr.create("lab.iac")
    gmgr.cfg.agents_default_workspace = "lab.iac"
    assert make().task_run(None, "what?")["workspace"] == "lab.iac"
    assert inside.calls[-1][2]["update"] is True


def test_task_result_waits_only_so_long(make, gmgr):  # noqa: F811
    gmgr.create("iac")
    ticks = iter(range(100))
    a = make(spawn=lambda job: None, clock=lambda: next(ticks))
    got = a.task_run("iac", "what?", wait=3)
    assert got["state"] == "starting" and "answer" not in got
    with pytest.raises(AgentError, match="not a task"):
        a.task_result("../../etc/passwd")
    with pytest.raises(AgentError, match="no record"):
        a.task_result("t-0000000000")


def test_cancel_before_it_begins_and_while_it_runs(make, gmgr, inside):  # noqa: F811
    gmgr.create("iac")
    jobs = []
    a = make(spawn=jobs.append)
    rec = a.task_run("iac", "what?")
    assert a.task_cancel(rec["id"])["state"] == "cancelled"
    jobs.pop()()
    assert "task" not in inside.verbs() and a.task_result(rec["id"])["state"] == "cancelled"
    # While running: stopped inside, and the worker's late report does not win.
    rec = a.task_run("iac", "again?")
    a._update(rec["id"], state="running")
    assert a.task_cancel(rec["id"])["state"] == "cancelled" and inside.verbs()[-1] == "cancel"
    assert a._update(rec["id"], state="failed")["state"] == "cancelled"


# -- seeing -----------------------------------------------------------------------------------


def test_overview_joins_sessions_with_what_was_asked(make, gmgr, inside):  # noqa: F811
    gmgr.create("iac")
    gmgr.create("asleep")
    gmgr.stop("asleep")
    a = make()
    up = a.launch("iac", "fix the thing")
    inside.out["snapshot"]["sessions"] = [_busy(up["id"], by="operator")]
    inside.out["launch"] = AgentError("fetch", "offline")
    down = a.launch("iac", "other")
    got = a.overview()
    assert got["schema"] == 1
    by_name = {w["name"]: w for w in got["workspaces"]}
    assert by_name["asleep"]["status"] == "stopped" and by_name["asleep"]["sessions"] == []
    assert by_name["iac"]["grants"] == ["github:spott/iac"]
    s = by_name["iac"]["sessions"][0]
    assert s["session"] == "iac/t9" and s["original_prompt"] == "fix the thing"
    assert [(r["id"], r["state"]) for r in got["launches"]] == [(down["id"], "failed")]
    assert "asleep" not in {c[0] for c in inside.calls}


def test_overview_survives_a_stuck_workspace(make, gmgr, inside):  # noqa: F811
    gmgr.create("iac")
    inside.out["snapshot"] = AgentError("timeout", "iac did not answer in 20 s")
    assert make().overview()["workspaces"][0]["error"]["code"] == "timeout"


def test_an_ended_launch_is_not_called_running(make, gmgr):  # noqa: F811
    gmgr.create("iac")
    a = make()
    a.launch("iac", "go")
    assert a.overview()["launches"][0]["state"] == "ended"


def test_session_addresses(make, gmgr, inc):  # noqa: F811
    gmgr.create("iac")
    a = make()
    assert a.read("iac/t1")["text"] == "hello" and a.send("iac/t1", "hi")["sent"] is True
    for bad in ("iac", "iac/", "iac/x", "iac/t1;id", "iac/--force"):
        with pytest.raises(AgentError):
            a.read(bad)
    with pytest.raises(AgentError) as e:
        a.send("nope/t1", "hi")
    assert e.value.code == "not_found" and list(inc.inst) == ["iac"]
    gmgr.stop("iac")
    with pytest.raises(AgentError) as e:
        a.send("iac/t1", "hi")
    assert e.value.code == "stopped"


def test_changes_are_logged_without_the_prompt(make, gmgr, logs):  # noqa: F811
    gmgr.create("iac")
    make(by=GATEWAY).send("iac/t1", "the secret plan")
    line = [m for m in logs if "sends" in m][0]
    assert "gateway" in line and "iac/t1" in line and "secret" not in line


def test_gc_forgets_old_records_and_reports_worktrees(make, gmgr):  # noqa: F811
    gmgr.create("iac")
    a = make()
    rec = a.task_run("iac", "what?")
    assert a.gc() == ["worktree iac:iac/x"]
    gmgr.now = lambda: FROZEN + timedelta(days=8)
    assert f"record {rec['id']}" in a.gc(dry_run=True) and a.task_result(rec["id"])
    a.gc()
    with pytest.raises(AgentError, match="no record"):
        a.task_result(rec["id"])


# -- how it reaches a workspace ------------------------------------------------------------------


def test_inside_runs_as_the_user_with_the_input_on_stdin(gmgr, inc, monkeypatch):  # noqa: F811
    gmgr.create("foo")
    seen = {}

    def fake_exec(name, *cmd, **kw):
        import subprocess
        seen.update(kw, name=name, cmd=cmd)
        return subprocess.CompletedProcess(cmd, 0, 'motd\n{"text": "x"}\n', "")

    monkeypatch.setattr(inc, "exec", fake_exec)
    assert Agents(gmgr).read("foo/t1")["text"] == "x"
    assert seen["user"] == 1000 and seen["env"]["USER"] == "spott" and json.loads(seen["input"])["terminal"] == "t1"
    assert not any("t1" == c for c in seen["cmd"]) and seen["timeout"]
    monkeypatch.setattr(inc, "exec", lambda *a, **k: __import__("subprocess").CompletedProcess([], 127, "", "python3: not found"))
    with pytest.raises(AgentError, match="python3: not found"):
        Agents(gmgr).read("foo/t1")


# -- the gateway key ----------------------------------------------------------------------------------


def test_gateway_key_is_recognised_and_is_the_lesser_role(tmp_path, cfg):
    cfg.gateway_keys = ["ssh-ed25519 AAAAGATE mcp"]
    cfg.operator_keys = ["ssh-ed25519 AAAAOP me", "ssh-ed25519 AAAAGATE mcp"]
    auth = tmp_path / "auth"
    auth.write_text("publickey ssh-ed25519 AAAAGATE\n")
    assert front_door.identify(str(auth), cfg) == (front_door.GATEWAY, None)
    auth.write_text("publickey ssh-ed25519 AAAAOP\n")
    assert front_door.identify(str(auth), cfg) == (front_door.OPERATOR, None)


@pytest.fixture
def gate(monkeypatch, gmgr, inside):  # noqa: F811
    monkeypatch.setattr(front_door, "identify", lambda: (front_door.GATEWAY, None))
    monkeypatch.setattr(cli.Config, "load", classmethod(lambda cls, path=None: gmgr.cfg))
    monkeypatch.setattr(cli, "Manager", lambda cfg, inc: gmgr)
    monkeypatch.setattr(cli, "_detached", lambda mgr: lambda job: job())
    monkeypatch.setattr(Agents, "_inside", lambda self, *a: inside(*a))

    def go(*argv, stdin=""):
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
        return front_door.main(list(argv))
    return go


@pytest.mark.parametrize("argv", [
    ["proxy", "iac.orchard"], ["dev", "grant", "iac", "ssh:deploy", "--for", "1h"], ["dev", "token", "github", "iac"],
    ["dev", "rm", "iac"], ["dev", "create", "x"], ["dev", "ls"], ["dev", "proxy", "iac"], ["dev", "secrets", "ls"],
    ["dev", "--json", "stop", "iac"], ["dev", "gran", "iac", "ssh:deploy"], ["bash"], [],
])
def test_gateway_gets_nothing_but_agent(gate, gmgr, inc, argv, capsys):  # noqa: F811
    gmgr.create("iac")
    before = json.dumps(inc.inst, sort_keys=True)
    assert gate(*argv) != 0
    assert json.dumps(inc.inst, sort_keys=True) == before and capsys.readouterr().out == ""


def test_gateway_runs_agent_verbs_as_itself(gate, gmgr, capsys):  # noqa: F811
    gmgr.create("iac")
    assert gate("dev", "agent", "launch", "iac", "--json", stdin="fix 'it'\n") == 0
    got = json.loads(capsys.readouterr().out)
    assert got["by"] == "gateway" and got["prompt"] == "fix 'it'"
    assert gate("dev", "agent", "task", "run", "iac", "--wait", "1", "--json", stdin="why?") == 0
    assert json.loads(capsys.readouterr().out)["answer"] == "42"
    assert gate("dev", "agent", "read", "nope/t1", "--json") == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "not_found"


def test_a_workspace_key_cannot_use_agent(gmgr):  # noqa: F811
    with pytest.raises(cli.SelfRefused):
        cli.self_argv(["agent", "ls"], "foo")


def test_grants_survive_untouched(make, gmgr, inc):  # noqa: F811
    gmgr.create("iac")
    before = inc.inst["iac"]["config"][KEY + "grants"]
    make().launch("iac", "go")
    assert inc.inst["iac"]["config"][KEY + "grants"] == before
