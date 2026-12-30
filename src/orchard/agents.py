"""`dev agent`: the coding agents running in workspaces.

Start one with a prompt (`launch`), see what all of them are doing
(`overview`), read, prompt or interrupt one, or ask a workspace a single
question (`task_*`). The work inside a workspace is `inside.py`, run there
as the workspace user; this side decides what is allowed, keeps the records
and never looks a workspace up by DNS name (that would create it).

A launch or a task outlives the ssh session that asked for it: a record is
written first, a detached worker does the job and updates the record. The
records are JSON files in `<state_dir>/agents`, readable by operators."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from importlib import resources
from typing import Any, Callable

from . import OrchardError, locks, names
from .incus import IncusError, IncusTimeout
from .workspace import Manager, Workspace, active_grants

SCHEMA = 1  # of every JSON answer; raise it when a field changes meaning
AGENTS = ("claude", "codex", "pi")
OPERATOR = "operator"
GATEWAY = "gateway"
PROMPT_BYTES = 64 * 1024
# A repeated request (the chat app retried) within this returns the first one.
REPEAT = timedelta(minutes=10)
# A launch still "starting" after this lost its worker.
LAUNCH_LIMIT = timedelta(minutes=15)
SHOW_ENDED = timedelta(days=1)
# An agent in one of these waits for a prompt; anything else is in a turn.
RESTING = ("idle", "done")
WAIT_SECONDS = 10  # between two looks, for `rebase --wait`
SNAPSHOT_SECONDS = 20
NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,27}")
REPO_RE = re.compile(r"[A-Za-z0-9._-]{1,100}")
BRANCH_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/-]{0,199}")
TERMINAL_RE = re.compile(r"t[0-9]{1,9}")
ID_RE = re.compile(r"[lt]-[0-9a-f]{10}")
LOCK = "_agents"  # not a valid workspace name, so never one's lock
# Through the user's own login shell, for its PATH, tokens and settings.
LOGIN = 's=$(getent passwd "$(id -u)" | cut -d: -f7); exec "${s:-/bin/sh}" -lc \'exec "$@"\' "$s" "$@"'


class AgentError(OrchardError):
    """An error with a code, so that a program can act on it."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def error_dict(e: OrchardError) -> dict[str, Any]:
    return {"schema": SCHEMA, "error": {"code": getattr(e, "code", "failed"), "message": str(e)}}


class Agents:
    def __init__(
        self,
        mgr: Manager,
        *,
        by: str = OPERATOR,
        spawn: Callable[[Callable[[], None]], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.mgr = mgr
        self.cfg = mgr.cfg
        self.by = by
        self.spawn = spawn or (lambda job: job())
        self.clock = clock
        self._script: str | None = None

    # -- into a workspace ----------------------------------------------------

    def _inside(self, ws: Workspace, verb: str, args: dict[str, Any], timeout: float) -> dict[str, Any]:
        if self._script is None:
            self._script = resources.files("orchard").joinpath("inside.py").read_text()
        cfg = self.cfg
        try:
            proc = self.mgr.inc.exec(
                ws.instance, "sh", "-c", LOGIN, "sh", "python3", "-c", self._script, verb,
                check=False, user=cfg.uid, group=cfg.gid, timeout=timeout, input=json.dumps(args),
                env={"HOME": f"/home/{cfg.user}", "USER": cfg.user, "LOGNAME": cfg.user},
            )
        except IncusTimeout:
            raise AgentError("timeout", f"{ws.name} did not answer in {timeout:g} s") from None
        # A login shell may print something first; the answer is the last line.
        lines = proc.stdout.strip().splitlines()
        try:
            data = json.loads(lines[-1])
            assert isinstance(data, dict)
        except (IndexError, ValueError, AssertionError):
            why = (proc.stderr.strip().splitlines() or [f"exit status {proc.returncode}"])[-1]
            raise AgentError("workspace", f"{ws.name}: {why}") from None
        if data.get("error"):
            raise AgentError(str(data["error"].get("code")), str(data["error"].get("message")))
        return data

    def _workspace(self, name: str) -> Workspace:
        """An existing one. Never creates."""
        names.validate(name)
        ws = self.mgr.get(name)
        if ws is None:
            raise AgentError("not_found", f"no workspace named {name!r}")
        return ws

    def _session(self, address: str) -> tuple[Workspace, str]:
        name, _, terminal = address.partition("/")
        if not TERMINAL_RE.fullmatch(terminal):
            raise AgentError("usage", f"{address!r}: use <workspace>/<terminal>, for example bkmk/t1")
        ws = self._workspace(name)
        if not ws.running:
            raise AgentError("stopped", f"{name} is stopped, so nothing is running in it")
        return ws, terminal

    # -- records -------------------------------------------------------------

    def _dir(self) -> str:
        d = os.path.join(self.cfg.state_dir, "agents")
        os.makedirs(d, exist_ok=True)
        return d

    def _save(self, rec: dict[str, Any]) -> None:
        self._write(os.path.join(self._dir(), rec["id"] + ".json"), rec)

    def _write(self, path: str, rec: dict[str, Any]) -> None:
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
        try:
            os.fchmod(fd, 0o640)
            with os.fdopen(fd, "w") as f:
                json.dump(rec, f)
            os.replace(tmp, path)
        except BaseException:
            os.unlink(tmp)
            raise

    def _update(self, rec_id: str, **fields: Any) -> dict[str, Any]:
        """Change a record unless it was cancelled meanwhile."""
        with locks.held(self.cfg.lock_dir, LOCK):
            rec = self._load(rec_id)
            if rec["state"] != "cancelled":
                rec.update(fields)
                self._save(rec)
            return rec

    def _load(self, rec_id: str) -> dict[str, Any]:
        if not ID_RE.fullmatch(rec_id):
            raise AgentError("usage", f"{rec_id!r} is not a task or launch id")
        try:
            with open(os.path.join(self._dir(), rec_id + ".json")) as f:
                return self._settle(json.load(f))
        except FileNotFoundError:
            raise AgentError("not_found", f"no record {rec_id} (they are kept {self.cfg.agents_keep_days} days)") from None

    def _records(self) -> list[dict[str, Any]]:
        out = []
        for name in os.listdir(self._dir()):
            if ID_RE.fullmatch(name.removesuffix(".json")) and name.endswith(".json"):
                try:
                    with open(os.path.join(self._dir(), name)) as f:
                        out.append(self._settle(json.load(f)))
                except (OSError, ValueError):
                    continue  # purged, or not ours
        return sorted(out, key=lambda r: r["at"])

    def _age(self, rec: dict[str, Any]) -> timedelta:
        return self.mgr.now() - datetime.fromisoformat(rec["at"])

    def _settle(self, rec: dict[str, Any]) -> dict[str, Any]:
        """A worker that died (the host restarted) cannot say so itself."""
        limit = LAUNCH_LIMIT
        if rec["kind"] == "task":
            limit += timedelta(minutes=self.cfg.agents_task_minutes)
        if rec["state"] in ("starting", "running") and rec.get("pending", True) and self._age(rec) > limit:
            rec.update(state="failed", error={"code": "lost", "message": "orchard lost track of it, probably in a restart"})
        return rec

    def _new(self, kind: str, prefix: str, **fields: Any) -> dict[str, Any]:
        return {
            "id": f"{prefix}-{secrets.token_hex(5)}", "kind": kind, "by": self.by, "state": "starting",
            "at": self.mgr.now().isoformat(timespec="seconds"), **fields,
        }

    # -- what is allowed -----------------------------------------------------

    def _check(self, prompt: str, agent: str, repo: str | None) -> str:
        prompt = prompt.strip()
        if not prompt:
            raise AgentError("usage", "the prompt is empty")
        if len(prompt.encode()) > PROMPT_BYTES:
            raise AgentError("usage", f"the prompt is over {PROMPT_BYTES // 1024} KB")
        if "\0" in prompt:
            raise AgentError("usage", "the prompt contains a NUL character")
        if agent not in AGENTS:
            raise AgentError("usage", f"unknown agent {agent!r} (one of: {', '.join(AGENTS)})")
        if repo and not REPO_RE.fullmatch(repo):
            raise AgentError("usage", f"{repo!r} is not a checkout name")
        return prompt

    def _repeat(self, kind: str, same: dict[str, Any]) -> dict[str, Any] | None:
        for rec in reversed(self._records()):
            if (rec["kind"] == kind and rec["by"] == self.by and self._age(rec) < REPEAT
                    and rec["state"] in ("starting", "running") and rec.get("request") == _digest(same)):
                return rec
        return None

    def _check_limit(self) -> None:
        """How many agents the gateway may have at work at once. An agent
        that finished its turn and waits for a prompt does not count."""
        limit = self.cfg.agents_gateway_limit
        if self.by != GATEWAY or not limit:
            return
        busy = [r for r in self._records() if r["by"] == GATEWAY and r["state"] in ("starting", "running") and r.get("pending", True)]
        started = {r["id"] for r in busy}
        for _, data in self._snapshots([w for w in self.mgr.list() if w.running], brief=True):
            for s in data.get("sessions") or []:
                if s.get("by") == GATEWAY and s.get("launch") not in started and s["state"] not in ("done", "idle"):
                    busy.append(s)
        if len(busy) >= limit:
            raise AgentError("limit", f"{len(busy)} agents started this way are at work, and the limit is {limit}; wait for one or interrupt it")

    # -- seeing ----------------------------------------------------------------

    def _snapshots(self, wss: list[Workspace], brief: bool = False) -> list[tuple[Workspace, dict[str, Any]]]:
        """Ask all at once; one that is stuck costs its own answer only."""
        def one(ws: Workspace) -> dict[str, Any]:
            try:
                return self._inside(ws, "snapshot", {"brief": brief}, SNAPSHOT_SECONDS)
            except OrchardError as e:
                return {"error": error_dict(e)["error"]}

        if not wss:
            return []
        self._script = self._script or resources.files("orchard").joinpath("inside.py").read_text()
        with ThreadPoolExecutor(max_workers=min(16, len(wss))) as pool:
            return list(zip(wss, pool.map(one, wss)))

    def overview(self, name: str | None = None) -> dict[str, Any]:
        wss = [self._workspace(name)] if name else self.mgr.list()
        records = [r for r in self._records() if name is None or r["workspace"] == name]
        prompts = {r["id"]: r["prompt"] for r in records if r["kind"] == "launch"}
        answers = {w.name: d for w, d in self._snapshots([w for w in wss if w.running])}
        live = set()
        spaces = []
        for ws in wss:
            data = answers.get(ws.name, {})
            for s in data.get("sessions") or []:
                s["session"] = f"{ws.name}/{s.pop('terminal')}"
                launch = s.get("launch")
                live.add(launch)
                if launch in prompts:
                    s["original_prompt"] = prompts[launch][:600]
            spaces.append({
                "name": ws.name, "status": ws.status.lower(), "repo": ws.repo,
                "grants": [f"{g['kind']}:{g['value']}" for g in active_grants(ws.grants, self.mgr.now())],
                "sessions": data.get("sessions") or [], "idle_worktrees": data.get("idle_worktrees") or [],
                **({"error": data["error"]} if data.get("error") else {}),
            })
        launches, tasks = [], []
        for r in records:
            brief = {k: v for k, v in r.items() if k not in ("answer", "kind", "pending", "request")}
            brief["prompt"] = r["prompt"][:300]
            if r["kind"] == "task" and (r["state"] in ("starting", "running") or self._age(r) < SHOW_ENDED):
                tasks.append(brief)
            # One that is up shows as its session.
            elif r["kind"] == "launch" and r["id"] not in live and (r["state"] == "starting" or self._age(r) < SHOW_ENDED):
                if r["state"] == "running":
                    asked = answers.get(r["workspace"])
                    brief["state"] = "ended" if asked is not None and not asked.get("error") else "unknown"
                launches.append(brief)
        return {"schema": SCHEMA, "workspaces": spaces, "launches": launches, "tasks": tasks}

    def read(self, address: str, lines: int = 0) -> dict[str, Any]:
        ws, terminal = self._session(address)
        got = self._inside(ws, "read", {"terminal": terminal, "lines": max(0, min(lines, 2000))}, 30)
        return {"schema": SCHEMA, "session": address, "text": got["text"]}

    # -- acting ----------------------------------------------------------------

    def send(self, address: str, text: str) -> dict[str, Any]:
        text = self._check(text, "claude", None)
        ws, terminal = self._session(address)
        self.mgr.log(f"agent: {self.by} sends {len(text)} characters to {address}")
        got = self._inside(ws, "send", {"terminal": terminal, "text": text}, 40)
        return {"schema": SCHEMA, "session": address, **got}

    def interrupt(self, address: str) -> dict[str, Any]:
        ws, terminal = self._session(address)
        self.mgr.log(f"agent: {self.by} interrupts {address}")
        return {"schema": SCHEMA, "session": address, **self._inside(ws, "interrupt", {"terminal": terminal}, 40)}

    def _default_repo(self, ws: Workspace) -> str | None:
        m = re.fullmatch(r"https://github\.com/[^/]+/([^/]+?)(?:\.git)?/?", ws.repo or "")
        return m.group(1) if m else None

    def launch(
        self, name: str, prompt: str, *, agent: str = "claude", worktree: str = "new",
        label: str | None = None, base: str | None = None, repo: str | None = None,
    ) -> dict[str, Any]:
        prompt = self._check(prompt, agent, repo)
        if label and not NAME_RE.fullmatch(label):
            raise AgentError("usage", f"{label!r}: a name is lowercase letters, digits and dashes, at most 28")
        if base and (not BRANCH_RE.fullmatch(base) or ".." in base):
            raise AgentError("usage", f"{base!r} is not a branch name")
        if base and worktree != "new":
            raise AgentError("usage", "a starting branch only applies to a new worktree")
        if worktree not in ("new", "main") and (not REPO_RE.fullmatch(worktree) or worktree.startswith(".")):
            raise AgentError("usage", f"{worktree!r} is not a worktree name")
        names.validate(name)
        new = self.mgr.get(name) is None
        if new:
            if repo or worktree not in ("new", "main"):
                raise AgentError("not_found", f"no workspace named {name!r}, so it has no checkout or worktree to use")
            full = self.mgr._repo_for(name, None)
            if full and not self.mgr._repo_reachable(full):
                raise AgentError("not_found", f"no workspace named {name!r}, and no repository {full} to make it from")
        same = {"workspace": name, "prompt": prompt, "agent": agent, "worktree": worktree, "base": base, "repo": repo}
        with locks.held(self.cfg.lock_dir, LOCK):
            rec = self._repeat("launch", same)
            if rec is not None:
                return {"schema": SCHEMA, "repeated": True, **_public(rec)}
            self._check_limit()
            rec = self._new("launch", "l", request=_digest(same), **same, name=label, new_workspace=new, pending=True)
            self._save(rec)
        self.mgr.log(f"agent: {self.by} launches {agent} in {name} ({rec['id']}, {'new' if new else 'existing'} workspace)")
        self.spawn(lambda: self._launch_job(rec))
        return {"schema": SCHEMA, "repeated": False, **_public(rec)}

    def _launch_job(self, rec: dict[str, Any]) -> None:
        try:
            ws = self.mgr.create(rec["workspace"])  # or start it
            default = self._default_repo(ws)
            if rec["new_workspace"] and ws.clone and ws.clone.startswith("failed"):
                # An agent in an empty folder would invent the project.
                raise AgentError("clone", f"the repository could not be cloned: {ws.clone}")
            got = self._inside(ws, "launch", {
                "id": rec["id"], "by": rec["by"], "agent": rec["agent"], "prompt": rec["prompt"], "worktree": rec["worktree"],
                "name": rec["name"], "base": rec["base"], "repo": rec["repo"], "default_repo": default,
            }, 600)
            got["session"] = f"{ws.name}/{got.pop('terminal')}"
            self._update(rec["id"], state="running", pending=False, **got)
        except OrchardError as e:
            self.mgr.log(f"agent: launch {rec['id']} failed: {e}")
            self._update(rec["id"], state="failed", pending=False, error=error_dict(e)["error"])
        except Exception as e:  # the record is the only place anyone will look
            self._update(rec["id"], state="failed", pending=False, error={"code": "internal", "message": repr(e)})
            raise

    # -- one-shot tasks ----------------------------------------------------------

    def task_run(
        self, name: str | None, prompt: str, *, agent: str = "claude", repo: str | None = None, wait: float = 0
    ) -> dict[str, Any]:
        prompt = self._check(prompt, agent, repo)
        name = name or self.cfg.agents_default_workspace
        if not name:
            raise AgentError("usage", "name a workspace: this host has no default one for tasks")
        self._workspace(name)
        same = {"workspace": name, "prompt": prompt, "agent": agent, "repo": repo}
        with locks.held(self.cfg.lock_dir, LOCK):
            rec = self._repeat("task", same)
            fresh = rec is None
            if rec is None:
                self._check_limit()
                rec = self._new("task", "t", request=_digest(same), **same)
                self._save(rec)
        if fresh:
            self.mgr.log(f"agent: {self.by} asks {agent} in {name} ({rec['id']})")
            job = rec
            self.spawn(lambda: self._task_job(job))
        return self.task_result(rec["id"], wait)

    def _task_job(self, rec: dict[str, Any]) -> None:
        limit = self.cfg.agents_task_minutes * 60
        try:
            ws = self.mgr.start(rec["workspace"])  # NotFound rather than create, should it be gone by now
            if self._update(rec["id"], state="running")["state"] == "cancelled":
                return
            got = self._inside(ws, "task", {
                "id": rec["id"], "agent": rec["agent"], "prompt": rec["prompt"], "repo": rec["repo"],
                "default_repo": self._default_repo(ws), "timeout": limit,
                "update": rec["workspace"] == self.cfg.agents_default_workspace,
            }, limit + 180)
            self._update(rec["id"], state="done", **got)
        except OrchardError as e:
            self._update(rec["id"], state="failed", error=error_dict(e)["error"])
        except Exception as e:
            self._update(rec["id"], state="failed", error={"code": "internal", "message": repr(e)})
            raise

    def _task(self, task_id: str) -> dict[str, Any]:
        rec = self._load(task_id)
        if rec["kind"] != "task":
            raise AgentError("usage", f"{task_id} is a launch, not a task; it shows in `dev agent ls`")
        return rec

    def task_result(self, task_id: str, wait: float = 0) -> dict[str, Any]:
        until = self.clock() + max(0, min(wait, 300))
        while True:
            rec = self._task(task_id)
            if rec["state"] not in ("starting", "running") or self.clock() >= until:
                return {"schema": SCHEMA, **_public(rec)}
            self.mgr.sleep(0.5)

    def task_cancel(self, task_id: str) -> dict[str, Any]:
        rec = self._task(task_id)
        was = rec["state"]
        if was in ("starting", "running"):
            self.mgr.log(f"agent: {self.by} cancels {task_id}")
            rec = self._update(task_id, state="cancelled")
            ws = self.mgr.get(rec["workspace"])
            # Marked first: a task that has not begun yet now never will.
            if was == "running" and ws is not None and ws.running:
                self._inside(ws, "cancel", {"id": task_id}, 30)
        return {"schema": SCHEMA, **_public(rec)}

    # -- over a rebase -------------------------------------------------------------
    #
    # The list of open conversations is kept here and not on the workspace's
    # volume, where a fork would inherit it and open its parent's.

    def _resume_path(self, name: str) -> str:
        return os.path.join(self._dir(), f"resume-{name}.json")

    def _pending(self, name: str) -> list[dict[str, Any]]:
        """What was open before a rebase and has not been opened again."""
        try:
            with open(self._resume_path(name)) as f:
                rec = json.load(f)
        except (OSError, ValueError):
            return []
        return [] if self._age(rec) > timedelta(days=self.cfg.agents_keep_days) else rec["sessions"]

    def _keep_pending(self, name: str, sessions: list[dict[str, Any]]) -> None:
        if sessions:
            self._write(self._resume_path(name), {"at": self.mgr.now().isoformat(timespec="seconds"), "sessions": sessions})
        elif os.path.exists(self._resume_path(name)):
            os.unlink(self._resume_path(name))

    def _survey(self, ws: Workspace, force: bool) -> dict[str, Any]:
        """What runs in a workspace that is about to stop. Refuses if some of
        it is in the middle of something."""
        try:
            got = self._inside(ws, "sessions", {}, 60)
        except OrchardError as e:
            if force:
                self.mgr.log(f"warning: could not see what is running in {ws.name}, so nothing will be reopened: {e}")
                return {"sessions": [], "others": [], "ports": []}
            raise AgentError("unseen", f"could not see what is running in {ws.name}: {e}\n--force goes ahead without looking") from None
        busy = [f"{ws.name}/{s['terminal']} {s['agent']} {s['state']}: {s.get('title') or s.get('cwd')}"
                for s in got["sessions"] if s["state"] not in RESTING]
        busy += [f"{r['id']} {r['agent']} {r['kind']}: {' '.join(r['prompt'].split())[:80]}" for r in self._records()
                 if r["workspace"] == ws.name and r["state"] in ("starting", "running") and r.get("pending", True)]
        if busy and not force:
            raise AgentError("busy", "\n  ".join([f"agents are at work in {ws.name} (--wait waits for them, --force interrupts them):", *busy]))
        return got

    def rebase(
        self, name: str, image: str | None = None, *, rollback: bool = False, restore: bool = False,
        wait: bool = False, force: bool = False,
    ) -> tuple[Workspace, str | None, dict[str, Any]]:
        """`dev rebase`, with the agents' conversations opened again after it.
        Returns what the manager does, and what became of the sessions. A
        session that does not come back never fails the rebase."""
        seen: dict[str, Any] = {}

        def before_stop(ws: Workspace) -> None:
            seen.update(self._survey(ws, force))
            if not restore:
                new = [s for s in seen["sessions"] if s["conversation"]]
                ids = {s["conversation"] for s in new}
                self._keep_pending(name, new + [s for s in self._pending(name) if s["conversation"] not in ids])

        told = False
        while True:
            try:
                if rollback:
                    ws, old = self.mgr.rebase_rollback(name, restore=restore, before_stop=before_stop)
                else:
                    ws, old = self.mgr.rebase(name, image, before_stop=before_stop)
                break
            except AgentError as e:
                if e.code != "busy" or not wait:
                    raise
                # Not while holding the workspace's lock: people log in meanwhile.
                if not told:
                    self.mgr.log("waiting for" + "\n ".join(["", *str(e).splitlines()[1:]]))
                    told = True
                self.mgr.sleep(WAIT_SECONDS)
            except OrchardError:
                if seen and self._pending(name):
                    self.mgr.log(f"once {name} runs again, `dev agent resume {name}` opens its conversations")
                raise
        report: dict[str, Any] = {"sessions": [], "ended": []}
        if old is None:
            return ws, old, report
        for s in seen.get("sessions") or []:
            why = "its conversation went back to the snapshot, so it was not reopened" if restore and s["conversation"] else s.get("why")
            if restore or not s["conversation"]:
                report["sessions"].append(_reopened(name, s, {"result": "not_reopened", "message": why}))
        report["ended"] = [f"{name}/{o['terminal']} {o['command']}" for o in seen.get("others") or []]
        report["ended"] += [f"port {p['port'] or 'unknown'}: {p['command']}" for p in seen.get("ports") or []]
        if not restore and self._pending(name):
            try:
                report["sessions"] = self.resume(name)["sessions"] + report["sessions"]
            except OrchardError as e:
                self.mgr.log(f"warning: the conversations were not reopened: {e}; `dev agent resume {name}` tries again")
        return ws, old, report

    def resume(self, name: str) -> dict[str, Any]:
        """Open what was open before the last rebase and is not open now."""
        if self.by == GATEWAY:
            raise AgentError("refused", "only an operator reopens conversations")
        self._workspace(name)
        with locks.held(self.cfg.lock_dir, f"{LOCK}-resume-{name}"):
            pending = self._pending(name)
            if not pending:
                raise AgentError("not_found", f"nothing to reopen in {name}")
            ws = self.mgr.start(name)
            self.mgr.log(f"reopening {len(pending)} conversation{'s' if len(pending) > 1 else ''} in {name}")
            got = self._inside(ws, "resume", {"sessions": pending}, 240)["sessions"]
            self._keep_pending(name, [s for s, r in zip(pending, got) if r["result"] == "failed"])
        return {"schema": SCHEMA, "workspace": name, "sessions": [_reopened(name, s, r) for s, r in zip(pending, got)]}

    # -- housekeeping (`dev gc`) -----------------------------------------------------

    def gc(self, dry_run: bool = False) -> list[str]:
        """Forget old records; remove worktrees whose agent is gone and whose
        work is all on GitHub. Anything else stays."""
        out = []
        for rec in self._records():
            if self._age(rec) > timedelta(days=self.cfg.agents_keep_days):
                out.append(f"record {rec['id']}")
                if not dry_run:
                    os.unlink(os.path.join(self._dir(), rec["id"] + ".json"))
        for ws in self.mgr.list():
            if not ws.running:
                continue
            try:
                keep = [s["cwd"] for s in self._pending(ws.name)]
                got = self._inside(ws, "cleanup", {"dry_run": dry_run, "keep": keep}, 120)
            except (AgentError, IncusError) as e:
                self.mgr.log(f"worktrees in {ws.name} not checked: {e}")
                continue
            out += [f"worktree {ws.name}:{t}" for t in got["removed"]]
        return out


def _digest(request: dict[str, Any]) -> str:
    """What was asked, to recognise a repeat. The record's own fields will not
    do: the result replaces some of them (`new` becomes the worktree's name)."""
    return hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()


def _reopened(name: str, s: dict[str, Any], r: dict[str, Any]) -> dict[str, Any]:
    return {
        "was": f"{name}/{s['terminal']}", "session": f"{name}/{r['terminal']}" if r.get("terminal") else None,
        "agent": s["agent"], "title": s.get("title"), "cwd": s.get("cwd"), "conversation": s["conversation"],
        "interrupted": s["state"] not in RESTING, "result": r["result"], "message": r.get("message"),
    }


def _public(rec: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in rec.items() if k not in ("kind", "pending", "request")}
