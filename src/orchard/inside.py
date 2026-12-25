"""What `dev agent` runs inside a workspace, as the workspace user.

The host sends this file's text to the workspace's own python3 (`python3 -c`),
so it must stand alone: standard library only, nothing from orchard. One
verb per run, its input as a JSON object on stdin, one JSON object on stdout.
A failure is `{"error": {"code", "message"}}` with exit status 1.

The terminals belong to herdr-core (`hc`), which keeps them alive, knows what
state each agent is in, and is what Heeler and `hc attach` connect to."""

from __future__ import annotations

import filecmp
import glob
import json
import os
import pwd
import re
import signal
import subprocess
import sys
import time
import uuid

AGENTS = ("claude", "codex", "pi")
APPS = {"claude-code": "claude", "codex": "codex", "pi": "pi"}
HOME = os.path.expanduser("~")
WORK = os.path.join(HOME, "work")
TREES = os.path.join(WORK, ".worktrees")
PROC = "/proc"
TAIL_BYTES = 4 << 20  # how much of a transcript's end is searched
PROMPT_CHARS = 600
RECAP_CHARS = 1200  # also for an agent's last reply
SCREEN_CHARS = 60_000
ANSWER_CHARS = 100_000
YOUNG = 3600  # a worktree this fresh may still be waiting for its agent


class Fail(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def run(argv, cwd=None, timeout=30, input=None):
    try:
        return subprocess.run(argv, cwd=cwd, timeout=timeout, input=input, capture_output=True, text=True,
                              errors="replace", **({} if input is not None else {"stdin": subprocess.DEVNULL}))
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", f"{argv[0]}: no answer in {timeout} s")
    except FileNotFoundError:
        return subprocess.CompletedProcess(argv, 127, "", f"{argv[0]}: not installed in this workspace")


def last_line(proc):
    lines = (proc.stderr or proc.stdout or "").strip().splitlines()
    return lines[-1] if lines else f"exit status {proc.returncode}"


def git(cwd, *args, timeout=30):
    return run(["git", "-C", cwd, *args], timeout=timeout)


def git_out(cwd, *args):
    p = git(cwd, *args)
    return p.stdout.strip() if p.returncode == 0 else None


def hc(*args, timeout=30):
    p = run(["hc", *args], timeout=timeout)
    # Errors are JSON too, on stderr.
    text = p.stdout.strip() or (p.stderr.strip() if p.returncode else "")
    try:
        data = json.loads(text) if text else {}
    except ValueError:
        data = {}
    if p.returncode != 0 or (isinstance(data, dict) and data.get("error")):
        err = data.get("error") if isinstance(data, dict) else None
        if isinstance(err, dict):
            raise Fail(str(err.get("kind") or "hc"), str(err.get("message") or "hc failed"))
        raise Fail("timeout" if p.returncode == 124 else "hc", last_line(p))
    return data


def iso(ms):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ms / 1000)) if ms else None


def clip(text, n):
    text = text.strip()
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


# -- which agent, which conversation --------------------------------------------


def foreground_agent(term):
    """The agent whose program is in front right now, or None (a shell, or
    an agent that has quit back to one)."""
    argv = (term.get("foreground") or {}).get("argv") or []
    for word in argv[:2]:  # `claude …`, or `node /…/codex …`
        name = os.path.basename(word)
        if name in AGENTS:
            return name
    return None


def agent_of(term):
    app = (term.get("status") or {}).get("app")
    return foreground_agent(term) or APPS.get(app) or (term.get("labels") or {}).get("orchard.agent")


def config_dir():
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(HOME, ".claude")


def conversation(term):
    """Claude Code's id for the conversation in this terminal. `/clear` and
    `/resume` change it, so its own per-process record comes first and the id
    it was started with is only a fallback."""
    pid = (term.get("foreground") or {}).get("pid") or term.get("pid")
    try:
        with open(os.path.join(config_dir(), "sessions", f"{pid}.json")) as f:
            sid = json.load(f).get("sessionId")
        if sid:
            return sid
    except (OSError, ValueError, AttributeError):
        pass
    argv = term.get("argv") or []
    return argv[argv.index("--session-id") + 1] if "--session-id" in argv[:-1] else None


def prompt_text(entry):
    """What the human typed, or None for everything else a `user` line can
    be: tool results, notifications, compaction summaries, command output."""
    if entry.get("isMeta") or entry.get("isCompactSummary") or entry.get("isSidechain"):
        return None
    origin = entry.get("origin")
    if isinstance(origin, dict) and origin.get("kind") not in (None, "human"):
        return None
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, list):
        content = "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    if not isinstance(content, str):
        return None
    content = re.sub(r"</?pasted_content[^>]*>", "", content).strip()
    return None if not content or content.startswith("<") else content


def newest_lines(path):
    """The lines at the end of a session file, last one first."""
    try:
        with open(path, "rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - TAIL_BYTES))
            return f.read().split(b"\n")[::-1]
    except OSError:
        return []


def first_line(path):
    """A session file's header, or {}."""
    try:
        with open(path, "rb") as f:
            head = json.loads(f.readline(TAIL_BYTES))
        return head if isinstance(head, dict) else {}
    except (OSError, ValueError):
        return {}


def transcript(sid):
    """Recap, recent prompts and pull request from a Claude Code transcript.
    The format is Claude Code's own and undocumented: whatever is missing or
    unreadable is left out, never an error."""
    out = {}
    if not sid or not re.fullmatch(r"[0-9A-Za-z-]+", sid):
        return out
    paths = glob.glob(os.path.join(config_dir(), "projects", "*", f"{sid}.jsonl"))
    if not paths:
        return out
    prompts = []
    for raw in newest_lines(paths[0]):
        if not (b'"away_summary"' in raw or b'"pr-link"' in raw or b'"type":"user"' in raw):
            continue
        try:
            e = json.loads(raw)
            kind = e.get("type")
            if kind == "system" and e.get("subtype") == "away_summary" and "recap" not in out:
                text = re.sub(r"\s*\([^()]*recaps in /config\)\s*$", "", str(e.get("content") or ""))
                out["recap"] = {"at": e.get("timestamp"), "text": clip(text, RECAP_CHARS)}
            elif kind == "pr-link" and "pull_request" not in out and e.get("prUrl"):
                out["pull_request"] = e["prUrl"]
            elif kind == "user" and len(prompts) < 3:
                text = prompt_text(e)
                if text:
                    prompts.append({"at": e.get("timestamp"), "text": clip(text, PROMPT_CHARS)})
        except (ValueError, AttributeError, TypeError):
            continue
        if len(prompts) == 3 and "recap" in out and "pull_request" in out:
            break
    if prompts:
        out["recent_prompts"] = prompts[::-1]  # oldest first
    return out


# codex and pi write no recap. What stands in for it is the agent's last reply,
# which usually ends with where the work stands. Their formats are as
# undocumented as Claude Code's, so the same rule holds: leave out, never fail.


def codex_file(term):
    """codex keeps the file of its current conversation open. Its automatic
    reviewer and its subagents have files of their own, which are not it."""
    pid = (term.get("foreground") or {}).get("pid")
    found = set()
    for fd in glob.glob(f"{PROC}/{pid}/fd/*"):
        try:
            path = os.readlink(fd)
        except OSError:
            continue
        name = os.path.basename(path)
        if name.startswith("rollout-") and name.endswith(".jsonl"):
            head = first_line(path).get("payload")
            if isinstance(head, dict) and head.get("thread_source") in (None, "user"):
                found.add(path)
    return max(found, key=os.path.basename, default=None)  # the name starts with the time


def pi_file(term):
    """pi does not keep its file open. Heeler's extension, which the image
    installs, labels the terminal with it; without that, it is the one session
    of this folder written to since the terminal opened, if there is only one."""
    pid = (term.get("foreground") or {}).get("pid")
    try:
        label = json.loads((term.get("labels") or {}).get("heeler.session") or "{}")
        if label.get("pid") == pid and os.path.isfile(label.get("file") or ""):
            return label["file"]
    except (ValueError, AttributeError, TypeError):
        pass
    began = (term.get("created_ms") or float("inf")) / 1000
    found = []
    for path in glob.glob(os.path.join(HOME, ".pi", "agent", "sessions", "*", "*.jsonl")):
        try:
            if os.stat(path).st_mtime >= began and first_line(path).get("cwd") == term.get("cwd"):
                found.append(path)
        except OSError:
            continue
    return found[0] if len(found) == 1 else None


def codex_message(e):
    item = (e.get("payload") or {}).get("item") or {}
    if item.get("type") == "UserMessage":
        return "user", item.get("content")
    if item.get("type") == "AgentMessage" and item.get("phase") in (None, "final_answer"):
        return "reply", item.get("content")
    return None, None


def pi_message(e):
    message = e.get("message") or {}
    if message.get("role") == "user":
        return "user", message.get("content")
    if message.get("role") == "assistant" and message.get("stopReason") == "stop":
        return "reply", message.get("content")
    return None, None


def joined(content):
    if isinstance(content, str):
        return content.strip()
    # codex writes "text" for the human and "Text" for itself.
    return "\n".join(str(b.get("text") or "") for b in content or []
                     if isinstance(b, dict) and str(b.get("type")).lower() == "text").strip()


def session_file(path, message, markers):
    """Recent prompts and the last reply. `markers` tell which lines are
    worth parsing; `message` says what one of them is."""
    out, prompts = {}, []
    for raw in newest_lines(path) if path else []:
        if not any(m in raw for m in markers):
            continue
        try:
            e = json.loads(raw)
            kind, content = message(e)
            text = joined(content)
            if not text:
                continue
            if kind == "reply" and "last_reply" not in out:
                out["last_reply"] = {"at": e.get("timestamp"), "text": clip(text, RECAP_CHARS)}
            elif kind == "user" and not text.startswith("<"):  # from another agent, or a command's output
                prompts.append({"at": e.get("timestamp"), "text": clip(text, PROMPT_CHARS)})
        except (ValueError, AttributeError, TypeError):
            continue
        if len(prompts) == 3:
            break
    if prompts:
        out["recent_prompts"] = prompts[::-1]  # oldest first
    return out


def evidence(agent, term):
    if agent == "claude":
        return transcript(conversation(term))
    if agent == "codex":
        return session_file(codex_file(term), codex_message, (b'"UserMessage"', b'"AgentMessage"'))
    return session_file(pi_file(term), pi_message, (b'"role":"user"', b'"role":"assistant"'))


def checkout(cwd):
    top = git_out(cwd, "rev-parse", "--show-toplevel") if cwd and os.path.isdir(cwd) else None
    if not top:
        return {}
    dirty = git_out(top, "status", "--porcelain")
    common = git_out(top, "rev-parse", "--path-format=absolute", "--git-common-dir")
    out = {
        "repo": os.path.basename(os.path.dirname(common)) if common else os.path.basename(top),
        "branch": git_out(top, "rev-parse", "--abbrev-ref", "HEAD"),
        "uncommitted_files": len(dirty.splitlines()) if dirty else 0,
    }
    if top.startswith(TREES + "/"):
        out["worktree"] = os.path.basename(top)
    return out


def terminals():
    out = []
    for t in hc("ls").get("terminals") or []:
        try:
            term = hc("get", t["address"], "--json")
        except Fail:
            continue  # ended between the two calls
        if term.get("state") == "live" and agent_of(term):
            out.append(term)
    return out


def session(term, brief=False):
    status = term.get("status") or {}
    labels = term.get("labels") or {}
    out = {
        "terminal": term["address"],
        "agent": agent_of(term),
        "state": status.get("state") or "unknown",
        "since": iso(term.get("status_ms")),
        "launch": labels.get("orchard.launch"),
        "by": labels.get("orchard.by"),
    }
    if brief:
        return out
    if status.get("kind"):
        out["blocked_on"] = status["kind"]
    if status.get("msg"):
        out["activity"] = status["msg"]
    out["title"] = term.get("title") or None
    out["cwd"] = term.get("cwd")
    out.update(checkout(term.get("cwd")))
    out.update(evidence(out["agent"], term))
    if "recap" not in out and "recent_prompts" not in out:
        out["screen_tail"] = "\n".join(screen(term["address"], 0).splitlines()[-15:])
    return out


def screen(address, lines):
    text = str(hc("read", address, "--lines", str(lines), "--json").get("text") or "")
    text = "\n".join(ln.rstrip() for ln in text.splitlines()).strip("\n")
    return re.sub(r"\n{3,}", "\n\n", text)[-SCREEN_CHARS:]


def v_snapshot(a):
    terms = terminals()
    if a.get("brief"):
        return {"sessions": [session(t, brief=True) for t in terms]}
    sessions = [session(t) for t in terms]
    busy = {s.get("worktree") for s in sessions}
    trees = [{"name": os.path.basename(p), "repo": os.path.basename(os.path.dirname(p)),
              "branch": git_out(p, "rev-parse", "--abbrev-ref", "HEAD")}
             for p in sorted(glob.glob(os.path.join(TREES, "*", "*"))) if os.path.basename(p) not in busy]
    return {"sessions": sessions, "idle_worktrees": trees}


# -- one session ------------------------------------------------------------------


def v_read(a):
    return {"text": screen(a["terminal"], a["lines"])}


def live_agent(address):
    term = hc("get", address, "--json")
    if term.get("state") != "live":
        raise Fail("ended", f"{address} has ended")
    # A shell would run the text as a command.
    if not foreground_agent(term):
        raise Fail("not_an_agent", f"no agent is running in {address}")
    return term


def v_send(a):
    live_agent(a["terminal"])
    try:
        hc("send", a["terminal"], "--json", "--", a["text"], timeout=a.get("timeout", 20))
    except Fail as e:
        if e.code == "timeout":
            raise Fail("draft", "not sent: someone has a half-typed message in that terminal") from None
        raise
    return {"sent": True}


def v_interrupt(a):
    live_agent(a["terminal"])
    return {"result": hc("interrupt", a["terminal"], "--json")}


# -- where to work ----------------------------------------------------------------


def repositories():
    return sorted(os.path.basename(d.rstrip("/")) for d in glob.glob(os.path.join(WORK, "*", ""))
                  if os.path.exists(os.path.join(d, ".git")))


def repo_dir(a, strict):
    """The checkout to work in. `repo` is what the caller asked for,
    `default_repo` the one the workspace was made for."""
    have = repositories()
    if a.get("repo"):
        if a["repo"] not in have:
            raise Fail("no_repo", f"no checkout {a['repo']!r} in ~/work (there: {', '.join(have) or 'none'})")
        return os.path.join(WORK, a["repo"])
    if a.get("default_repo"):
        if a["default_repo"] in have:
            return os.path.join(WORK, a["default_repo"])
        if strict:
            raise Fail("no_repo", f"{a['default_repo']} is not cloned in this workspace")
    if len(have) == 1:
        return os.path.join(WORK, have[0])
    if have and strict:
        raise Fail("no_repo", f"several checkouts in ~/work, name one: {', '.join(have)}")
    return None


def slug(text):
    words = re.findall(r"[a-z0-9]+", text.lower())
    return "-".join(words[:5])[:28].strip("-") or "agent"


def unused(name, taken):
    n, i = name, 2
    while taken(n):
        n, i = f"{name[:28]}-{i}", i + 1
    return n


def approve_direnv(repo, tree):
    """direnv approves folders one at a time. Approve the worktree's .envrc
    only when it is the very file already approved in the main checkout."""
    a, b = os.path.join(repo, ".envrc"), os.path.join(tree, ".envrc")
    if not (os.path.isfile(a) and os.path.isfile(b) and filecmp.cmp(a, b, shallow=False)):
        return
    p = run(["direnv", "status", "--json"], cwd=repo)
    try:
        rc = json.loads(p.stdout)["state"]["foundRC"]
        if rc["allowed"] == 0 and os.path.realpath(rc["path"]) == os.path.realpath(a):
            run(["direnv", "allow", b])
    except (ValueError, KeyError, TypeError):
        pass


def left_behind(repo):
    p = git(repo, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory")
    return [f for f in p.stdout.splitlines()
            if re.match(r"\.env(\.|$)", os.path.basename(f)) or f.endswith(".env")][:20]


def make_worktree(repo, name, base):
    trees = os.path.join(TREES, os.path.basename(repo))
    if git(repo, "fetch", "--quiet", "origin", timeout=180).returncode != 0:
        raise Fail("fetch", "could not fetch from GitHub, so the new worktree would start from old code")
    if base:
        start = f"origin/{base}"
        if git(repo, "rev-parse", "--verify", "--quiet", f"{start}^{{commit}}").returncode != 0:
            raise Fail("no_branch", f"no branch {base!r} on GitHub")
    else:
        start = git_out(repo, "rev-parse", "--abbrev-ref", "origin/HEAD") or "origin/main"
    name = unused(name, lambda n: os.path.exists(os.path.join(trees, n))
                  or git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/agent/{n}").returncode == 0)
    tree = os.path.join(trees, name)
    os.makedirs(trees, exist_ok=True)
    # --no-track: a plain `git push` must not aim at the branch it started from.
    p = git(repo, "worktree", "add", "--quiet", "--no-track", "-b", f"agent/{name}", tree, start, timeout=180)
    if p.returncode != 0:
        raise Fail("worktree", f"could not create the worktree: {last_line(p)}")
    approve_direnv(repo, tree)
    return tree


def argv_for(agent, cwd, prompt, sid):
    # A leading dash would be an option, a leading @ a file to pi.
    if prompt[0] in "-@":
        prompt = " " + prompt
    if agent == "claude":
        return ["claude", "--permission-mode", "auto", "--session-id", sid, prompt]
    if agent == "codex":
        # It stops at a trust question in a folder it has not seen. (A dotted
        # -c key is split at every dot, also those in the path.)
        return ["codex", "-c", 'projects={%s={trust_level="trusted"}}' % json.dumps(cwd), prompt]
    return ["pi", prompt]


def wait_hc():
    for left in range(60, -1, -1):
        try:
            hc("ls", timeout=5)
            return
        except Fail as e:
            if left == 0:
                raise Fail("hc", f"herdr-core is not answering: {e}") from None
            time.sleep(1)


def v_launch(a):
    agent = a["agent"]
    wait_hc()
    repo = repo_dir(a, strict=True)
    out = {}
    where = a.get("worktree") or "new"
    if where == "main" or (repo is None and where == "new"):
        cwd = repo or WORK
    elif repo is None:
        raise Fail("no_repo", "this workspace has no repository, so it has no worktrees")
    elif where == "new":
        cwd = make_worktree(repo, a.get("name") or slug(a["prompt"]), a.get("base"))
        out["not_copied"] = left_behind(repo)
    else:
        cwd = os.path.join(TREES, os.path.basename(repo), where)
        if not os.path.isdir(cwd):
            raise Fail("no_worktree", f"no worktree {where!r} for {os.path.basename(repo)}")
        for t in terminals():
            if (t.get("cwd") or "").rstrip("/") + "/" == cwd + "/":
                raise Fail("busy", f"{t['address']} is already working in {where!r}; send it a prompt instead")
    names = {t.get("name") for t in hc("ls").get("terminals") or []}
    base = os.path.basename(cwd) if cwd.startswith(TREES) else a.get("name") or slug(a["prompt"])
    name = unused(re.sub(r"[^a-z0-9_-]", "-", base.lower())[:30], lambda n: n in names)
    sid = str(uuid.uuid4())
    shell = pwd.getpwuid(os.getuid()).pw_shell or "/bin/sh"
    term = hc("run", "--json", "--bg", "--no-parent", "--name", name, "--cwd", cwd,
              "--label", f"orchard.launch={a['id']}", "--label", f"orchard.by={a['by']}",
              "--label", f"orchard.agent={agent}",
              "--", shell, "-lic", 'exec "$@"', shell, *argv_for(agent, cwd, a["prompt"], sid))
    out.update({"terminal": term["address"], "cwd": cwd, **checkout(cwd)})
    out.pop("uncommitted_files", None)
    # An agent that cannot start is gone within moments; say so, with its last words.
    time.sleep(a.get("settle", 3))
    try:
        gone = hc("get", term["address"], "--json").get("state") != "live"
    except Fail:
        gone = True
    if gone:
        try:
            words = screen(term["address"], 50).strip().splitlines()[-5:]
        except Fail:
            words = []
        raise Fail("agent_exited", f"{agent} ended at once: " + (" / ".join(w.strip() for w in words) or "no output"))
    return out


# -- one-shot tasks -----------------------------------------------------------------

TASK_NOTE = """You are answering one question and nobody can reply to you: finish with a complete answer.
Do not change files, branches or commits: other agents may be working in this checkout.
Other work in this workspace: git worktrees are in {trees}; Claude Code conversations are the \
.jsonl files under {projects}, one folder per working directory, newest last by time; \
codex's are under {home}/.codex/sessions, one folder per day, and pi's under {home}/.pi/agent/sessions."""


def pid_file(task):
    base = f"/run/user/{os.getuid()}"
    return os.path.join(base if os.path.isdir(base) else "/tmp", f"orchard-task-{task}.pid")


def stop_group(pid):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pid, sig)
        except ProcessLookupError:
            return
        time.sleep(2 if sig == signal.SIGTERM else 0)


def v_task(a):
    agent = a["agent"]
    repo = repo_dir(a, strict=False)
    cwd = repo or WORK
    notes = []
    if a.get("update") and repo:
        p = git(repo, "pull", "--ff-only", "--quiet", timeout=90)
        if p.returncode != 0:
            notes.append(f"the {os.path.basename(repo)} checkout may be out of date: {last_line(p)}")
    note = TASK_NOTE.format(trees=TREES, projects=os.path.join(config_dir(), "projects"), home=HOME)
    outfile = None
    if agent == "claude":
        argv = ["claude", "-p", "--output-format", "json", "--permission-mode", "auto",
                "--permission-prompts", "none", "--append-system-prompt", note]
        text = a["prompt"]
    elif agent == "codex":
        outfile = pid_file(a["id"]) + ".out"
        argv = ["codex", "exec", "--skip-git-repo-check", "-o", outfile, "-"]
        text = f"{note}\n\n{a['prompt']}"
    else:
        argv = ["pi", "-p"]
        text = f"{note}\n\n{a['prompt']}"
    began = time.monotonic()
    pidf = pid_file(a["id"])
    try:
        try:
            proc = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True, errors="replace", start_new_session=True)
        except FileNotFoundError:
            raise Fail("no_agent", f"{agent} is not installed in this workspace") from None
        with open(pidf, "w") as f:
            f.write(str(proc.pid))
        try:
            stdout, stderr = proc.communicate(text, timeout=a["timeout"])
        except subprocess.TimeoutExpired:
            stop_group(proc.pid)
            raise Fail("timeout", f"stopped after {a['timeout'] // 60} minutes without an answer") from None
        out = {"seconds": round(time.monotonic() - began), "notes": notes, "refused": []}
        if proc.returncode < 0:
            raise Fail("stopped", f"{agent} was stopped (signal {-proc.returncode})")
        answer = stdout.strip()
        if agent == "claude":
            try:
                data = json.loads(stdout)
                answer = str(data.get("result") or "").strip()
                out["refused"] = [clip(f"{d.get('tool_name')}: {json.dumps(d.get('tool_input'))}", 300)
                                  for d in data.get("permission_denials") or []]
                # `subtype` says "success" even for a run that was not logged in.
                if data.get("is_error"):
                    raise Fail("agent_error", answer or str(data.get("subtype")))
            except (ValueError, AttributeError):
                raise Fail("agent_error", clip(stderr or stdout or "no output", 1000)) from None
        elif outfile and os.path.exists(outfile):
            with open(outfile, errors="replace") as f:
                answer = f.read().strip()
        if proc.returncode != 0 or not answer:
            raise Fail("agent_error", clip(stderr or answer or f"exit status {proc.returncode}", 1000))
        out["truncated"] = len(answer) > ANSWER_CHARS
        out["answer"] = answer[:ANSWER_CHARS]
        return out
    finally:
        for path in (pidf, outfile):
            if path and os.path.exists(path):
                os.unlink(path)


def v_cancel(a):
    for _ in range(a.get("tries", 10)):
        try:
            with open(pid_file(a["id"])) as f:
                pid = int(f.read())
        except (OSError, ValueError):
            time.sleep(0.5)
            continue
        stop_group(pid)
        return {"stopped": True}
    return {"stopped": False}


# -- worktrees nobody needs any more ---------------------------------------------------


def keep_reason(tree, in_use):
    if any((d + "/").startswith(tree + "/") for d in in_use):
        return "in use"
    try:
        if time.time() - os.stat(os.path.join(tree, ".git")).st_mtime < YOUNG:
            return "new"
    except OSError:
        return "not a worktree"
    status = git_out(tree, "status", "--porcelain")
    if status is None or status:
        return "uncommitted changes"
    if left_behind(tree):
        return "has its own env files"
    # Everything here must be on some branch GitHub is known to have.
    if git_out(tree, "rev-list", "--count", "HEAD", "--not", "--remotes=origin") != "0":
        return "unpushed commits"
    return None


def processes_in():
    out = set()
    for link in glob.glob("/proc/[0-9]*/cwd"):
        try:
            out.add(os.readlink(link))
        except OSError:
            pass
    return out


def v_cleanup(a):
    removed, kept = [], []
    # If hc cannot say what is running, nothing is removed.
    in_use = processes_in() | {t.get("cwd") or "" for t in terminals()}
    for tree in sorted(glob.glob(os.path.join(TREES, "*", "*"))):
        label = os.path.relpath(tree, TREES)
        branch = git_out(tree, "rev-parse", "--abbrev-ref", "HEAD")
        if not (branch or "").startswith("agent/"):
            kept.append({"worktree": label, "why": "not made by orchard"})
            continue
        why = keep_reason(tree, in_use)
        if why is None and not a.get("dry_run"):
            repo = os.path.join(WORK, os.path.basename(os.path.dirname(tree)))
            # Without --force git itself refuses anything modified or untracked.
            p = git(repo, "worktree", "remove", tree)
            if p.returncode != 0:
                why = last_line(p)
            else:
                git(repo, "branch", "-D", branch)
        (kept.append({"worktree": label, "why": why}) if why else removed.append(label))
    return {"removed": removed, "kept": kept}


VERBS = {"snapshot": v_snapshot, "read": v_read, "send": v_send, "interrupt": v_interrupt,
         "launch": v_launch, "task": v_task, "cancel": v_cancel, "cleanup": v_cleanup}


def main(argv):
    try:
        out = VERBS[argv[0]](json.loads(sys.stdin.read() or "{}"))
    except Fail as e:
        out = {"error": {"code": e.code, "message": str(e)}}
    print(json.dumps(out))
    return 1 if "error" in out else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
