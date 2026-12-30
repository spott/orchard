"""0.12: the agents' conversations over a rebase, the host side."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from orchard import cli
from orchard.agents import GATEWAY, AgentError

from .conftest import FROZEN
from .test_agents import inside, make  # noqa: F401
from .test_v04 import gh, gh_cfg, gmgr  # noqa: F401

NEW = "aaaa1111bbbb2222cccc"


def seen(sid="s1", state="done", **kw):
    return {"terminal": "t1", "agent": "claude", "state": state, "title": "Fix search", "name": "fix", "cwd": "/w/fix", "conversation": sid,
            "labels": {}, "keep": False, "options": [], "note": None, **kw}


@pytest.fixture
def ws(gmgr, inc, inside):  # noqa: F811
    gmgr.create("foo")
    inc.images["workspace"] = NEW
    inside.out["sessions"] = {"sessions": [seen()], "others": [{"terminal": "t5", "command": "npm run dev"}], "ports": [{"port": 8000, "command": "x"}]}
    inside.out["resume"] = {"sessions": [{"conversation": "s1", "terminal": "t1", "result": "open", "message": None}]}
    return "foo"


def stops(inc):
    return [c for c in inc.calls if c[0] == "stop"]


def test_rebase_reopens_what_was_open(make, inc, inside, ws):  # noqa: F811
    a = make()
    new, old, report = a.rebase(ws)
    assert old and new.fingerprint == NEW and inside.verbs() == ["sessions", "resume"]
    assert inside.calls[-1][2]["sessions"] == [seen()]
    assert [(s["was"], s["session"], s["result"], s["interrupted"]) for s in report["sessions"]] == [("foo/t1", "foo/t1", "open", False)]
    assert report["ended"] == ["foo/t5 npm run dev", "port 8000: x"]
    with pytest.raises(AgentError, match="nothing to reopen"):
        a.resume(ws)


def test_same_image_neither_looks_nor_refuses(make, gmgr, inc, inside, ws):  # noqa: F811
    inc.images["workspace"] = gmgr.require(ws).fingerprint
    inside.out["sessions"]["sessions"] = [seen(state="working")]
    assert make().rebase(ws)[1:] == (None, {"sessions": [], "ended": []})
    assert inside.calls == []


@pytest.mark.parametrize("state", ["working", "blocked", "unknown"])
def test_busy_agents_block_it_unless_forced(make, gmgr, inc, inside, ws, state):  # noqa: F811
    inside.out["sessions"]["sessions"] = [seen(state=state)]
    with pytest.raises(AgentError, match=f"foo/t1 claude {state}: Fix search") as e:
        make().rebase(ws)
    assert e.value.code == "busy" and stops(inc) == [] and gmgr.require(ws).running
    assert make().rebase(ws, force=True)[2]["sessions"][0]["interrupted"] is True


def test_a_running_task_blocks_it_too(make, inc, inside, ws):  # noqa: F811
    a = make(spawn=lambda job: None)
    a.task_run(ws, "why?")
    with pytest.raises(AgentError, match="claude task: why"):
        a.rebase(ws)
    assert stops(inc) == []


def test_wait_looks_again_until_they_are_done(make, gmgr, inside, ws, monkeypatch):  # noqa: F811
    inside.out["sessions"]["sessions"] = [seen(state="working")]
    naps = []

    def sleep(s):
        naps.append(s)
        if len(naps) == 2:
            inside.out["sessions"]["sessions"] = [seen()]

    monkeypatch.setattr(gmgr, "sleep", sleep)
    assert make().rebase(ws, wait=True)[2]["sessions"][0]["interrupted"] is False
    assert inside.verbs() == ["sessions", "sessions", "sessions", "resume"]


def test_not_being_able_to_look_needs_force(make, inc, inside, ws):  # noqa: F811
    inside.out["sessions"] = AgentError("hc", "no answer")
    with pytest.raises(AgentError, match="--force"):
        make().rebase(ws)
    assert stops(inc) == []
    assert make().rebase(ws, force=True)[1]


def test_a_failed_reopen_does_not_fail_the_rebase_and_can_be_repeated(make, inside, ws):  # noqa: F811
    a = make()
    inside.out["sessions"]["sessions"] = [seen("s1"), seen("s2"), seen(None, why="pi")]
    good = inside.out["resume"]
    inside.out["resume"] = AgentError("timeout", "no answer")
    assert [s["result"] for s in a.rebase(ws)[2]["sessions"]] == ["not_reopened"]
    inside.out["resume"] = {"sessions": [*good["sessions"], {"conversation": "s2", "result": "failed", "message": "x"}]}
    assert [s["result"] for s in a.resume(ws)["sessions"]] == ["open", "failed"]
    # Only the one that failed is left, also over the next rebase.
    assert [s["conversation"] for s in a._pending(ws)] == ["s2"]
    inside.out["resume"] = good
    a.resume(ws)
    assert a._pending(ws) == [] and a._records() == []


def test_rollback_reopens_but_not_after_the_volume_went_back(make, inc, inside, ws):  # noqa: F811
    a = make()
    a.rebase(ws)
    inside.calls.clear()
    assert a.rebase(ws, rollback=True)[2]["sessions"][0]["result"] == "open"
    inc.images["workspace"] = NEW
    a.rebase(ws)
    inside.calls.clear()
    s = a.rebase(ws, rollback=True, restore=True)[2]["sessions"]
    assert inside.verbs() == ["sessions"] and [x["result"] for x in s] == ["not_reopened"] and "snapshot" in s[0]["message"]


def test_a_failed_rebase_keeps_the_list(make, inc, inside, ws):  # noqa: F811
    inc.fail_on.add("init")
    a = make()
    with pytest.raises(Exception, match="init"):
        a.rebase(ws)
    assert [s["conversation"] for s in a._pending(ws)] == ["s1"]


def test_the_gateway_may_not_reopen(make, inside, ws):  # noqa: F811
    make()._keep_pending(ws, [seen()])
    with pytest.raises(AgentError, match="operator"):
        make(by=GATEWAY).resume(ws)
    assert inside.calls == []


def test_gc_spares_worktrees_that_wait_and_the_list_expires(make, gmgr, inside, ws):  # noqa: F811
    a = make()
    a._keep_pending(ws, [seen()])
    a.gc()
    assert inside.calls[-1][2]["keep"] == ["/w/fix"]
    gmgr.now = lambda: FROZEN + timedelta(days=a.cfg.agents_keep_days + 1)
    assert a._pending(ws) == []


def test_the_command_line(make, gmgr, inside, ws, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setattr(cli.agents, "Agents", lambda mgr, **kw: make())
    inside.out["sessions"]["sessions"] = [seen(), seen(None, terminal="t2", why="nothing had been said in it yet")]
    args = cli.build_parser(None).parse_args(["rebase", ws])
    assert args.fn(gmgr, args) == 0
    out = capsys.readouterr().out
    assert "foo/t1 -> foo/t1  claude  reopened: Fix search" in out
    assert "foo/t2  claude  NOT reopened: Fix search; nothing had been said in it yet" in out and "ended: port 8000: x" in out
    args = cli.build_parser(None).parse_args(["rebase", ws, "--json"])
    assert args.fn(gmgr, args) == 0 and json.loads(capsys.readouterr().out)["sessions"] == []
    with pytest.raises(SystemExit):
        cli.build_parser(None).parse_args(["rebase", ws, "--wait", "--force"])
