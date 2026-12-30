"""inside.py against real git repositories and a scripted `hc`."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

import pytest

from orchard import inside

HC = r'''#!{python}
import json, os, sys
state = os.environ["FAKE_HC"]
data = json.load(open(state))
data["log"].append(sys.argv[1:])
def out(x, rc=0):
    json.dump(data, open(state, "w")); print(json.dumps(x), file=sys.stderr if rc else sys.stdout); sys.exit(rc)
cmd, rest = sys.argv[1], sys.argv[2:]
terms = data["terms"]
if cmd == "ls": out({{"terminals": [{{"address": k, "name": v.get("name")}} for k, v in terms.items()]}})
if cmd == "run":
    a = "t%d" % (len(terms) + 1)
    labels = dict(rest[i + 1].split("=", 1) for i, w in enumerate(rest) if w == "--label")
    argv = rest[rest.index("--") + 1:]
    terms[a] = {{"address": a, "name": rest[rest.index("--name") + 1], "cwd": rest[rest.index("--cwd") + 1], "labels": labels,
                "argv": argv, "state": data.get("new_state", "live"), "foreground": {{"argv": argv[4:], "pid": 4242}}, "status": data.get("new_status")}}
    out({{"address": a}})
if rest[0] not in terms: out({{"error": {{"kind": "not_found", "message": "no terminal"}}}}, 3)
if cmd == "get": out(terms[rest[0]])
if cmd == "read": out({{"text": data.get("screen", "")}})
if cmd == "send": out({{"started": True, "status": "working"}})
out({{}})
'''


def sh(cwd, *argv):
    return subprocess.run(argv, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A workspace home: ~/work/iac cloned from a bare "GitHub"."""
    for k, v in {"HOME": tmp_path, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                 "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t", "FAKE_HC": tmp_path / "hc.json",
                 "CLAUDE_CONFIG_DIR": tmp_path / "claude"}.items():
        monkeypatch.setenv(k, str(v))
    (tmp_path / "bin").mkdir()
    hc = tmp_path / "bin" / "hc"
    hc.write_text(HC.format(python=sys.executable))
    hc.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    hc_state(tmp_path, terms={})
    work = tmp_path / "work"
    monkeypatch.setattr(inside, "HOME", str(tmp_path))
    monkeypatch.setattr(inside, "WORK", str(work))
    monkeypatch.setattr(inside, "TREES", str(work / ".worktrees"))
    monkeypatch.setattr(inside, "processes_in", lambda: set())
    work.mkdir()
    sh(tmp_path, "git", "init", "-q", "--bare", "-b", "trunk", "hub.git")
    sh(work, "git", "clone", "-q", str(tmp_path / "hub.git"), "iac")
    iac = work / "iac"
    (iac / "a").write_text("1\n")
    (iac / ".gitignore").write_text(".env\n")
    sh(iac, "git", "checkout", "-q", "-b", "trunk")
    sh(iac, "git", "add", ".")
    sh(iac, "git", "commit", "-qm", "one")
    sh(iac, "git", "push", "-q", "-u", "origin", "trunk")
    sh(iac, "git", "remote", "set-head", "origin", "trunk")
    return tmp_path


def hc_state(home, **kw):
    path = home / "hc.json"
    data = json.loads(path.read_text()) if path.exists() else {"log": []}
    data.update(kw)
    path.write_text(json.dumps(data))
    return data


def launch(**kw):
    return inside.v_launch({"id": "l-1", "by": "gateway", "agent": "claude", "prompt": "Fix the search timeout, please",
                            "default_repo": "iac", "settle": 0, **kw})


# -- worktrees ---------------------------------------------------------------------


def test_launch_starts_in_a_fresh_worktree_from_github(home):
    iac = home / "work" / "iac"
    # The checkout is on another branch, behind GitHub, and dirty.
    sh(home, "git", "clone", "-q", "hub.git", "other")
    (home / "other" / "b").write_text("new\n")
    sh(home / "other", "git", "add", ".")
    sh(home / "other", "git", "commit", "-qm", "two")
    sh(home / "other", "git", "push", "-q")
    sh(iac, "git", "checkout", "-q", "-b", "mine")
    (iac / "a").write_text("half done\n")
    (iac / ".env").write_text("X=1\n")
    got = launch()
    tree = home / "work" / ".worktrees" / "iac" / "fix-the-search-timeout"
    assert got["cwd"].startswith(str(tree)) and got["branch"].startswith("agent/fix-the-search-timeout")
    tree = type(tree)(got["cwd"])
    assert (tree / "b").exists() and (tree / "a").read_text() == "1\n"
    assert got["not_copied"] == [".env"] and got["repo"] == "iac"
    assert (iac / "a").read_text() == "half done\n" and sh(iac, "git", "branch", "--show-current") == "mine"
    run = [c for c in hc_state(home)["log"] if c[0] == "run"][0]
    assert run[run.index("--cwd") + 1] == str(tree) and "orchard.by=gateway" in run and run[-1] == "Fix the search timeout, please"
    # A second one of the same name gets its own.
    assert launch()["worktree"] == got["worktree"] + "-2"


def test_launch_from_another_branch_main_checkout_or_existing_worktree(home):
    iac = home / "work" / "iac"
    sh(iac, "git", "checkout", "-q", "-b", "feature")
    (iac / "f").write_text("f\n")
    sh(iac, "git", "add", ".")
    sh(iac, "git", "commit", "-qm", "f")
    sh(iac, "git", "push", "-q", "origin", "feature")
    got = launch(base="feature", name="on-feature")
    assert os.path.exists(os.path.join(got["cwd"], "f")) and got["branch"] == "agent/on-feature"
    with pytest.raises(inside.Fail, match="no branch 'nope'"):
        launch(base="nope")
    assert launch(worktree="main")["cwd"] == str(iac)
    with pytest.raises(inside.Fail, match="already working"):
        launch(worktree="on-feature")
    hc_state(home, terms={})
    assert launch(worktree="on-feature")["cwd"] == got["cwd"]
    with pytest.raises(inside.Fail, match="no worktree 'gone'"):
        launch(worktree="gone")


def test_launch_does_not_start_from_stale_code_when_github_is_unreachable(home):
    sh(home / "work" / "iac", "git", "remote", "set-url", "origin", str(home / "nowhere"))
    with pytest.raises(inside.Fail) as e:
        launch()
    assert e.value.code == "fetch" and not (home / "work" / ".worktrees").exists()


def test_which_checkout(home):
    sh(home / "work", "git", "init", "-q", "mcps")
    with pytest.raises(inside.Fail, match="name one: iac, mcps"):
        launch(default_repo=None)
    assert launch(default_repo=None, repo="iac")["repo"] == "iac"
    with pytest.raises(inside.Fail, match="no checkout 'zzz'"):
        launch(repo="zzz")
    with pytest.raises(inside.Fail, match="not cloned"):
        launch(default_repo="gone")


def test_an_agent_that_dies_at_once_is_a_failure(home):
    hc_state(home, new_state="exited", screen="\n\nzsh: command not found: claude\n")
    with pytest.raises(inside.Fail, match="command not found") as e:
        launch()
    assert e.value.code == "agent_exited"


def test_prompts_cannot_become_options():
    for agent in inside.AGENTS:
        assert inside.argv_for(agent, "/w", "--dangerous", "id")[-1] == " --dangerous"
    assert inside.argv_for("codex", '/a.b/"c', "x", "id")[2] == 'projects={"/a.b/\\"c"={trust_level="trusted"}}'


# -- cleanup ---------------------------------------------------------------------------


def _old(tree):
    past = time.time() - 7200
    os.utime(os.path.join(tree, ".git"), (past, past))


def _cleanup(**kw):
    got = inside.v_cleanup(kw)
    return got["removed"], {k["worktree"]: k["why"] for k in got["kept"]}


def test_cleanup_removes_only_finished_and_pushed_work(home):
    cwd = {n: launch(name=n)["cwd"] for n in ("clean", "dirty", "untracked", "local", "pushed", "env", "live", "young")}
    (home / "work" / ".worktrees" / "iac" / "dirty" / "a").write_text("2\n")
    open(os.path.join(cwd["untracked"], "notes"), "w").write("x")
    open(os.path.join(cwd["env"], ".env"), "w").write("x")
    for n in ("local", "pushed"):
        open(os.path.join(cwd[n], n), "w").write("x")
        sh(cwd[n], "git", "add", ".")
        sh(cwd[n], "git", "commit", "-qm", n)
    sh(cwd["pushed"], "git", "push", "-q", "origin", "HEAD")
    for n, tree in cwd.items():
        if n != "young":
            _old(tree)
    terms = {k: t for k, t in hc_state(home)["terms"].items() if t["cwd"] == cwd["live"]}
    hc_state(home, terms=terms)

    assert _cleanup(dry_run=True)[0] == ["iac/clean", "iac/pushed"] and os.path.isdir(cwd["clean"])
    removed, kept = _cleanup()
    assert removed == ["iac/clean", "iac/pushed"]
    assert kept == {"iac/dirty": "uncommitted changes", "iac/untracked": "uncommitted changes", "iac/local": "unpushed commits",
                    "iac/env": "has its own env files", "iac/live": "in use", "iac/young": "new"}
    branches = sh(home / "work" / "iac", "git", "branch", "--format=%(refname:short)").splitlines()
    assert "agent/pushed" not in branches and "agent/local" in branches
    assert "origin/agent/pushed" in sh(home / "work" / "iac", "git", "branch", "-r")


def test_cleanup_leaves_a_shell_in_the_worktree_and_foreign_worktrees_alone(home, monkeypatch):
    tree = launch(name="x")["cwd"]
    _old(tree)
    hc_state(home, terms={})
    monkeypatch.setattr(inside, "processes_in", lambda: {tree + "/sub"})
    assert _cleanup() == ([], {"iac/x": "in use"})
    monkeypatch.setattr(inside, "processes_in", lambda: set())
    sh(tree, "git", "checkout", "-q", "-b", "mine")
    assert _cleanup() == ([], {"iac/x": "not made by orchard"})


def test_cleanup_does_nothing_when_hc_is_silent(home, monkeypatch):
    tree = launch(name="x")["cwd"]
    _old(tree)
    (home / "bin" / "hc").write_text("#!/bin/sh\nexit 1\n")
    with pytest.raises(inside.Fail):
        inside.v_cleanup({})
    assert os.path.isdir(tree)


# -- sessions ---------------------------------------------------------------------------------


def _term(**kw):
    return {"address": "t1", "state": "live", "cwd": "/nowhere", "argv": ["zsh", "-lic", "x", "zsh", "claude", "--session-id", "old"],
            "foreground": {"argv": ["/bin/claude"], "pid": 77}, "status": {"app": "claude-code", "state": "working", "msg": "Running tests"},
            "status_ms": 1798048722870, "title": "Old title", **kw}


def _write_transcript(home, sid, entries):
    d = home / "claude" / "projects" / "-x"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{sid}.jsonl").write_text("not json \"type\":\"user\"\n" + "".join(json.dumps(e, separators=(",", ":")) + "\n" for e in entries))


def _user(text, **kw):
    return {"type": "user", "timestamp": "T", "origin": {"kind": "human"}, "message": {"content": text}, **kw}


def test_snapshot_says_what_an_agent_is_doing(home):
    (home / "claude" / "sessions").mkdir(parents=True)
    (home / "claude" / "sessions" / "77.json").write_text('{"sessionId": "after-clear"}')
    _write_transcript(home, "old", [_user("stale")])
    _write_transcript(home, "after-clear", [
        _user("zero"), _user("one"),
        {"type": "system", "subtype": "away_summary", "timestamp": "R", "content": "Goal: x. Next: y. (disable recaps in /config)"},
        {"type": "pr-link", "prUrl": "https://github.com/a/b/pull/1"},
        _user([{"type": "text", "text": "two"}]),
        _user([{"type": "tool_result", "content": "output"}]),
        _user("<task-notification>x", origin={"kind": "task-notification"}),
        _user("This session is being continued", isCompactSummary=True, origin=None),
        _user('<pasted_content id="1">\nyes, merge it\n</pasted_content>'),
    ])
    hc_state(home, terms={"t1": _term(), "t2": _term(address="t2", status={}, foreground={"argv": ["zsh"]})})
    got = inside.v_snapshot({})
    assert len(got["sessions"]) == 1  # t2 is only a shell
    s = got["sessions"][0]
    assert [p["text"] for p in s["recent_prompts"]] == ["one", "two", "yes, merge it"]
    assert s["recap"] == {"at": "R", "text": "Goal: x. Next: y."} and s["pull_request"].endswith("/1")
    assert s["activity"] == "Running tests" and s["title"] == "Old title" and s["state"] == "working"
    assert "screen_tail" not in s


def test_snapshot_without_a_transcript_shows_the_screen(home):
    hc_state(home, terms={"t1": _term()}, screen="line\n\n\n\n\nlast\n")
    s = inside.v_snapshot({})["sessions"][0]
    assert s["screen_tail"] == "line\n\nlast" and "recent_prompts" not in s


def _lines(path, entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    # The end can be a line that is still being written.
    path.write_text("".join(json.dumps(e, separators=(",", ":")) + "\n" for e in entries) + '{"role":"user", "UserMessage')
    return path


def _codex_item(kind, text, **kw):
    word = "text" if kind == "UserMessage" else "Text"
    return {"timestamp": "T", "type": "event_msg", "payload": {"type": "item_completed", "item": {
        "type": kind, "content": [{"type": word, "text": text}], **kw}}}


def test_snapshot_reads_codex_from_the_file_it_has_open(home, monkeypatch):
    def rollout(stamp, source, *items):
        return _lines(home / "codex" / f"rollout-{stamp}.jsonl",
                      [{"type": "session_meta", "payload": {"thread_source": source}}, *items])

    before = rollout("1", "user", _codex_item("UserMessage", "before /new"))
    now = rollout("2", "user", *[_codex_item("UserMessage", t) for t in ("zero", "one", "two", '<hc from="t1">ping</hc>')],
                  _codex_item("AgentMessage", "Done; tests pass.", phase="final_answer"),
                  _codex_item("UserMessage", "three"), _codex_item("AgentMessage", "Looking.", phase="commentary"))
    reviewer = rollout("3", "guardian_review", _codex_item("UserMessage", "Assess this action"))
    fds = home / "proc" / "77" / "fd"
    fds.mkdir(parents=True)
    for n, target in enumerate((before, now, reviewer, home / "gone" / "rollout-9.jsonl", home / "hc.json")):
        (fds / str(n)).symlink_to(target)
    monkeypatch.setattr(inside, "PROC", str(home / "proc"))
    hc_state(home, terms={"t1": _term(status={"app": "codex"}, foreground={"argv": ["codex"], "pid": 77})})
    s = inside.v_snapshot({})["sessions"][0]
    assert [p["text"] for p in s["recent_prompts"]] == ["one", "two", "three"]
    assert s["last_reply"] == {"at": "T", "text": "Done; tests pass."}
    assert "screen_tail" not in s and "recap" not in s


def _pi(home, name, cwd, *messages):
    return _lines(home / ".pi" / "agent" / "sessions" / "x" / f"{name}.jsonl", [{"type": "session", "cwd": cwd}] + [
        {"type": "message", "timestamp": "T", "message": {"role": r, "content": [{"type": "text", "text": t}], **kw}}
        for r, t, kw in messages])


def test_snapshot_reads_pi_by_label_or_when_only_one_file_fits(home):
    term = _term(status={"app": "pi"}, foreground={"argv": ["pi"], "pid": 77}, created_ms=60_000)
    cwd = term["cwd"]
    old = _pi(home, "old", cwd, ("user", "yesterday", {}))
    os.utime(old, (1, 1))
    _pi(home, "elsewhere", "/other", ("user", "not here", {}))
    a = _pi(home, "a", cwd, ("user", "fix it", {}), ("assistant", "let me look", {"stopReason": "toolUse"}),
            ("assistant", "fixed", {"stopReason": "stop"}))

    def snap(**kw):
        hc_state(home, terms={"t1": {**term, **kw}}, screen="screen")
        return inside.v_snapshot({})["sessions"][0]

    s = snap()
    assert [p["text"] for p in s["recent_prompts"]] == ["fix it"] and s["last_reply"]["text"] == "fixed"
    # Two could be it: show the screen rather than someone else's prompts.
    _pi(home, "b", cwd, ("user", "other work", {}))
    s = snap()
    assert "recent_prompts" not in s and s["screen_tail"] == "screen"
    # The label decides, unless an earlier pi left it.
    assert snap(labels={"heeler.session": json.dumps({"file": str(a), "pid": 77})})["last_reply"]["text"] == "fixed"
    assert "last_reply" not in snap(labels={"heeler.session": json.dumps({"file": str(a), "pid": 5})})
    assert "last_reply" not in snap(labels={"heeler.session": "[not json"})


def test_send_goes_to_agents_not_shells(home):
    hc_state(home, terms={"t1": _term(), "t2": _term(address="t2", foreground={"argv": ["zsh"]}), "t3": _term(address="t3", state="exited")})
    assert inside.v_send({"terminal": "t1", "text": "--force"}) == {"sent": True}
    assert hc_state(home)["log"][-1] == ["send", "t1", "--json", "--", "--force"]
    for t, code in (("t2", "not_an_agent"), ("t3", "ended"), ("t9", "not_found")):
        with pytest.raises(inside.Fail) as e:
            inside.v_send({"terminal": t, "text": "rm -rf x"})
        assert e.value.code == code


# -- one-shot tasks -------------------------------------------------------------------------------


def _agent(home, name, body):
    p = home / "bin" / name
    p.write_text(f"#!{sys.executable}\nimport sys, json, time, os\n{body}\n")
    p.chmod(0o755)


def _task(**kw):
    return inside.v_task({"id": f"t-{os.getpid()}", "agent": "claude", "prompt": "why?", "default_repo": "iac", "timeout": 20, **kw})


def test_task_answers_and_lists_refusals(home):
    _agent(home, "claude", 'print(json.dumps({"is_error": False, "result": os.getcwd() + sys.stdin.read(), '
                           '"permission_denials": [{"tool_name": "Bash", "tool_input": {"command": "rm"}}]}))')
    got = _task()
    assert got["answer"] == str(home / "work" / "iac") + "why?" and got["refused"] == ['Bash: {"command": "rm"}']
    assert not os.path.exists(inside.pid_file(f"t-{os.getpid()}"))


def test_task_error_with_a_success_subtype_is_an_error(home):
    _agent(home, "claude", 'print(json.dumps({"is_error": True, "subtype": "success", "result": "Not logged in"}))')
    with pytest.raises(inside.Fail, match="Not logged in"):
        _task()


def test_task_codex_and_pi(home):
    _agent(home, "codex", 'open(sys.argv[sys.argv.index("-o") + 1], "w").write("from codex")\nprint("noise")')
    _agent(home, "pi", 'print("pi: " + sys.stdin.read()[-4:])')
    assert _task(agent="codex")["answer"] == "from codex" and _task(agent="pi")["answer"] == "pi: why?"


def test_task_times_out_and_can_be_cancelled(home, monkeypatch):
    _agent(home, "claude", "time.sleep(60)")
    with pytest.raises(inside.Fail) as e:
        _task(timeout=1)
    assert e.value.code == "timeout"
    env = {**os.environ, "PYTHONPATH": os.path.dirname(os.path.dirname(inside.__file__))}
    p = subprocess.Popen([sys.executable, inside.__file__, "task"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)
    p.stdin.write(json.dumps({"id": "t-c", "agent": "claude", "prompt": "x", "timeout": 60}))
    p.stdin.close()
    assert inside.v_cancel({"id": "t-c", "tries": 40}) == {"stopped": True}
    assert json.loads(p.stdout.read())["error"]["code"] == "stopped" and p.wait() == 1


def test_task_updates_the_checkout_first_and_says_when_it_could_not(home):
    _agent(home, "claude", 'print(json.dumps({"result": "ok"}))')
    sh(home, "git", "clone", "-q", "hub.git", "other")
    (home / "other" / "b").write_text("new\n")
    sh(home / "other", "git", "add", ".")
    sh(home / "other", "git", "commit", "-qm", "two")
    sh(home / "other", "git", "push", "-q")
    assert _task(update=True)["notes"] == [] and (home / "work" / "iac" / "b").exists()
    sh(home / "work" / "iac", "git", "remote", "set-url", "origin", str(home / "nowhere"))
    assert "out of date" in _task(update=True)["notes"][0]


# -- over a rebase -------------------------------------------------------------------------

SID, OLD = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"


def _claude_process(home, monkeypatch, pid, sid, cwd, start="500", said=True):
    """A running claude: its own record, its /proc entry, its transcript."""
    monkeypatch.setattr(inside, "PROC", str(home / "proc"))
    (home / "proc" / str(pid)).mkdir(parents=True, exist_ok=True)
    (home / "proc" / str(pid) / "stat").write_text(f"{pid} (a b) c) S " + " ".join(["0"] * 18) + " 500 0 0\n")
    (home / "claude" / "sessions").mkdir(parents=True, exist_ok=True)
    (home / "claude" / "sessions" / f"{pid}.json").write_text(json.dumps({"sessionId": sid, "procStart": start, "cwd": str(cwd)}))
    if said:
        _lines(home / "claude" / "projects" / inside.re.sub("[^A-Za-z0-9]", "-", str(cwd)) / f"{sid}.jsonl", [{"type": "user"}])


def test_sessions_says_what_can_be_reopened(home, monkeypatch):
    iac = str(home / "work" / "iac")
    moved = str(home / "work" / "iac" / "sub_dir")
    _claude_process(home, monkeypatch, 10, SID, moved)
    _claude_process(home, monkeypatch, 11, OLD, iac, start="499")  # left by an earlier process 11
    _claude_process(home, monkeypatch, 12, "3" * 8, iac, said=False)
    front = {"argv": ["/bin/claude", "--plugin-dir", "/nix/x", "--permission-mode", "auto", "--model=opus", "--session-id", OLD, "do --model x"], "pid": 10}
    hc_state(home, terms={
        "t1": _term(cwd=iac, name="fix", title="⠸ Fix", keep=True, foreground=front, status={"app": "claude-code", "state": "working"},
                    labels={"orchard.launch": "l-1", "heeler.session": "{}", "heeler.launch-session": OLD}),
        "t2": _term(cwd=iac, foreground={"argv": ["claude"], "pid": 11}),
        "t3": _term(cwd=iac, foreground={"argv": ["claude"], "pid": 12}),
        "t4": _term(cwd=iac, foreground={"argv": ["pi"], "pid": 13}),
        "t5": _term(cwd=iac, foreground={"argv": ["-zsh"], "pid": 14}),
        "t6": _term(cwd=iac, foreground={"argv": ["npm", "run", "dev"], "pid": 15}),
        "t7": _term(cwd=iac, state="finished", foreground=None),
    })
    got = inside.v_sessions({})
    one, stale, silent, pi = got["sessions"]
    # The id after `/clear`, the folder the conversation belongs to.
    assert (one["conversation"], one["cwd"], one["state"], one["name"], one["keep"]) == (SID, moved, "working", "fix", True)
    assert one["title"] == "Fix"
    assert one["options"] == ["--permission-mode", "auto", "--model=opus"]
    assert one["labels"] == {"orchard.launch": "l-1", "heeler.launch-session": SID}
    assert [s["conversation"] for s in (stale, silent, pi)] == [None, None, None]
    assert "could not tell" in stale["why"] and "nothing had been said" in silent["why"] and "pi" in pi["why"]
    assert [o["command"] for o in got["others"]] == ["npm run dev"]


def test_sessions_takes_the_codex_conversation_used_last(home, monkeypatch):
    def rollout(sid, at):
        path = _lines(home / ".codex" / "sessions" / "2026" / "12" / "29" / f"rollout-2026-{sid}.jsonl", [{"payload": {"id": sid, "thread_source": "user"}}])
        os.utime(path, (at, at))
        return path
    monkeypatch.setattr(inside, "PROC", str(home / "proc"))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    (home / "proc" / "7" / "fd").mkdir(parents=True)
    # Gone back to the older conversation: its name sorts first.
    for n, path in enumerate([rollout(SID, 200), rollout(OLD, 100)]):
        (home / "proc" / "7" / "fd" / str(n)).symlink_to(path)
    argv = ["node", "/x/codex", "resume", "-s", "read-only", "-c", 'projects={"/x"={}}', "-c", "a=1", OLD]
    hc_state(home, terms={"t1": _term(cwd="/x", foreground={"argv": argv, "pid": 7})})
    s = inside.v_sessions({})["sessions"][0]
    assert s["conversation"] == SID and s["options"] == ["-s", "read-only", "-c", "a=1"] and "several" in s["note"]


def test_listening_names_servers_but_not_agents(home, monkeypatch):
    proc = home / "proc"
    monkeypatch.setattr(inside, "PROC", str(proc))
    (proc / "net").mkdir(parents=True)
    row = "0: 0100007F:{:04X} 0:0 {} 0:0 0:0 0 1000 0 {} 1\n"
    (proc / "net" / "tcp").write_text("head\n" + row.format(8000, "0A", 1) + row.format(9000, "0A", 2) + row.format(7000, "01", 3))
    for pid, inode, cmd in ((1, 1, "python3\0-m\0http.server\0"), (2, 2, "/bin/claude\0"), (3, 3, "curl\0")):
        (proc / str(pid) / "fd").mkdir(parents=True)
        (proc / str(pid) / "fd" / "3").symlink_to(f"socket:[{inode}]")
        (proc / str(pid) / "cmdline").write_text(cmd)
        (proc / str(pid) / "status").write_text(f"Name:\tx\nUid:\t{os.getuid()}\t0\t0\t0\n")
    assert inside.listening() == [{"port": 8000, "command": "python3 -m http.server"}]
    # Allowed to use port 80, so what it has open is hidden; so is a login's.
    for pid, cmd in ((4, "/nix/store/x/bin/python3\0serve.py\0"), (5, "sshd-session: me@notty\0"), (6, "(sd-pam)\0"), (9, "/x/sftp-server\0"), (7, "someone else's\0"),
                     (8, "/lib/systemd/systemd\0--user\0")):
        (proc / str(pid) / "fd").mkdir(parents=True)
        (proc / str(pid) / "fd" / "3").symlink_to("hidden")
        (proc / str(pid) / "cmdline").write_text(cmd)
        (proc / str(pid) / "status").write_text(f"Name:\tx\nUid:\t{os.getuid() + (pid == 7)}\t0\t0\t0\n")
    real = os.readlink

    def readlink(path):
        if real(path) == "hidden":
            raise PermissionError(path)
        return real(path)

    monkeypatch.setattr(inside.os, "readlink", readlink)
    assert inside.listening() == [{"port": None, "command": "python3 serve.py"}, {"port": 8000, "command": "python3 -m http.server"}]


def _saved(home, **kw):
    return {"agent": "claude", "conversation": SID, "cwd": str(home / "work" / "iac"), "name": "fix", "labels": {"orchard.launch": "l-1"},
            "keep": True, "options": ["--permission-mode", "auto"], **kw}


def test_resume_opens_each_conversation_once(home, monkeypatch):
    iac = home / "work" / "iac"
    _claude_process(home, monkeypatch, 4242, SID, iac)
    hc_state(home, new_status={"state": "idle"})
    got = inside.v_resume({"sessions": [_saved(home), _saved(home), _saved(home, conversation=OLD), _saved(home, cwd="/gone")], "settle": 0})["sessions"]
    assert [r["result"] for r in got] == ["open", "already_open", "gone", "already_open"]
    runs = [c for c in hc_state(home)["log"] if c[0] == "run"]
    assert len(runs) == 1 and "--keep" in runs[0] and "orchard.launch=l-1" in runs[0]
    # No prompt: it waits.
    assert runs[0][-5:] == ["claude", "--permission-mode", "auto", "--resume", SID]
    assert inside.v_resume({"sessions": [_saved(home)], "settle": 0})["sessions"][0]["result"] == "already_open"


@pytest.mark.parametrize("state, result", [
    ({"new_status": {"state": "blocked", "msg": "resume from summary"}}, "asks"),
    ({"new_status": None}, "unclear"),
    ({"new_state": "finished"}, "failed"),
])
def test_resume_says_when_an_agent_is_not_back(home, monkeypatch, state, result):
    _claude_process(home, monkeypatch, 4242, SID, home / "work" / "iac")
    hc_state(home, screen="some words", **state)
    got = inside.v_resume({"sessions": [_saved(home)], "settle": 0})["sessions"][0]
    assert got["result"] == result and ("some words" in got["message"] or "from summary" in got["message"])


def test_resume_codex_by_id_in_a_trusted_folder(home, monkeypatch):
    monkeypatch.delenv("CODEX_HOME", raising=False)
    _lines(home / ".codex" / "sessions" / "2026" / "12" / "29" / f"rollout-x-{SID}.jsonl", [{}])
    inside.v_resume({"sessions": [_saved(home, agent="codex", options=["-s", "read-only"])], "settle": 0})
    argv = [c for c in hc_state(home)["log"] if c[0] == "run"][0]
    assert argv[-7:-2] == ["codex", "resume", "-s", "read-only", "-c"] and "trusted" in argv[-2] and argv[-1] == SID


def test_cleanup_keeps_worktrees_that_wait_for_their_agent(home):
    cwd = launch()["cwd"]
    hc_state(home, terms={})
    os.utime(os.path.join(cwd, ".git"), (1, 1))
    assert inside.v_cleanup({"dry_run": True, "keep": [cwd]})["kept"][0]["why"] == "in use"
    assert inside.v_cleanup({"dry_run": True})["removed"]


def test_the_script_stands_alone(home):
    """It is sent as text to a machine without orchard."""
    text = open(inside.__file__).read()
    p = subprocess.run([sys.executable, "-I", "-c", text, "snapshot"], input="{}", capture_output=True, text=True)
    assert json.loads(p.stdout) == {"sessions": [], "idle_worktrees": []}
    p = subprocess.run([sys.executable, "-I", "-c", text, "read"], input='{"terminal": "t1", "lines": 0}', capture_output=True, text=True)
    assert p.returncode == 1 and json.loads(p.stdout)["error"]["code"] == "not_found"
