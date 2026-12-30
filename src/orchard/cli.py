"""`dev`: the operator CLI. Exit 0 ok, 1 failure, 2 usage. `--json` everywhere."""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import syslog
from typing import Any

from datetime import timedelta

from . import OrchardError, __version__, agents
from .config import READ_ALL, Config
from .incus import Incus
from .workspace import Manager, Workspace, active_grants, GRANT_KINDS


def _emit(args: argparse.Namespace, data: Any, human: str) -> None:
    if args.json:
        print(json.dumps(data, indent=2, sort_keys=True))
    elif human:
        print(human)


def _grants_cell(ws: Workspace) -> str:
    cells = []
    for g in ws.grants:
        live = g in active_grants(ws.grants)
        label = g["value"] if g.get("kind") == "github" and g["value"] != READ_ALL else f"{g.get('kind')}:{g['value']}"
        cells.append(f"{label}{'' if live else ' (expired)'}")
    return ",".join(cells) or "-"


def _row(ws: Workspace) -> str:
    return f"{ws.name:<24} {ws.status:<8} {ws.ip or '-':<15} {ws.parent or '-':<16} {ws.image or '-':<12} {_grants_cell(ws)}"


def cmd_ls(mgr: Manager, args: argparse.Namespace) -> int:
    wss = mgr.list()
    header = f"{'NAME':<24} {'STATUS':<8} {'IP':<15} {'PARENT':<16} {'IMAGE':<12} GRANTS"
    _emit(args, [w.as_dict() for w in wss], "\n".join([header, *map(_row, wss)]) if wss else "")
    return 0


def cmd_status(mgr: Manager, args: argparse.Namespace) -> int:
    ws = mgr.require(args.name)
    _emit(args, ws.as_dict(), _row(ws))
    return 0


def cmd_create(mgr: Manager, args: argparse.Namespace) -> int:
    ws = mgr.create(args.name, repo=args.repo, agent=args.agent, image=args.image)
    _emit(args, ws.as_dict(), f"{ws.name} {ws.status} {ws.ip}")
    return 0


def cmd_start(mgr: Manager, args: argparse.Namespace) -> int:
    ws = mgr.start(args.name)
    _emit(args, ws.as_dict(), f"{ws.name} {ws.status} {ws.ip}")
    return 0


def cmd_stop(mgr: Manager, args: argparse.Namespace) -> int:
    ws = mgr.stop(args.name, force=args.force)
    _emit(args, ws.as_dict(), f"{ws.name} {ws.status}")
    return 0


def cmd_restart(mgr: Manager, args: argparse.Namespace) -> int:
    ws = mgr.restart(args.name)
    _emit(args, ws.as_dict(), f"{ws.name} {ws.status} {ws.ip}")
    return 0


def cmd_rename(mgr: Manager, args: argparse.Namespace) -> int:
    ws = mgr.rename(args.old, args.new)
    _emit(args, ws.as_dict(), f"{ws.name} {ws.status} {ws.ip or '-'}")
    return 0


def cmd_rm(mgr: Manager, args: argparse.Namespace) -> int:
    removed = mgr.rm(args.name, now=args.now, tree=args.tree)
    _emit(args, {"removed": removed}, "\n".join(f"removed {n}" for n in removed) or f"no workspace named {args.name!r}")
    return 0


def cmd_gc(mgr: Manager, args: argparse.Namespace) -> int:
    reaped = mgr.gc(dry_run=args.dry_run) + agents.Agents(mgr).gc(dry_run=args.dry_run)
    verb = "would delete" if args.dry_run else "deleted"
    _emit(args, {"deleted": reaped, "dry_run": args.dry_run}, "\n".join(f"{verb} {v}" for v in reaped))
    return 0


def cmd_fork(mgr: Manager, args: argparse.Namespace) -> int:
    ws = mgr.fork(args.parent, args.as_name)
    _emit(args, ws.as_dict(), f"{ws.name} {ws.status} {ws.ip} (fork of {ws.parent})")
    return 0


def cmd_rebase(mgr: Manager, args: argparse.Namespace) -> int:
    if args.prune:
        removed = mgr.rebase_prune(args.name)
        _emit(args, {"removed": removed}, "\n".join(f"removed {n}" for n in removed) or f"nothing to prune for {args.name}")
        return 0
    ws, old, report = agents.Agents(mgr).rebase(
        args.name, args.image, rollback=args.rollback, restore=args.restore, wait=args.wait, force=args.force
    )
    lines = _reopened_lines(report["sessions"]) + [f"ended: {e}" for e in report["ended"]]
    if args.rollback:
        _emit(args, {**ws.as_dict(), "parked": old, **report}, "\n".join([f"{ws.name} {ws.status} {ws.ip} image {ws.image} (rebased instance kept as {old})", *lines]))
    elif old is None:
        _emit(args, {**ws.as_dict(), "previous": None, **report}, f"{ws.name} already on image {ws.image}")
    else:
        _emit(args, {**ws.as_dict(), "previous": old, **report}, "\n".join([f"{ws.name} {ws.status} {ws.ip} image {ws.image} (previous instance kept as {old})", *lines]))
    return 0


def _reopened_lines(sessions: list[dict[str, Any]]) -> list[str]:
    says = {"open": "reopened", "already_open": "already open", "asks": "reopened, needs you", "unclear": "reopened, look at it",
            "failed": "NOT reopened (`dev agent resume` tries again)", "gone": "NOT reopened", "not_reopened": "NOT reopened"}
    out = []
    for s in sessions:
        where = f"{s['was']} -> {s['session']}" if s["session"] else s["was"]
        extra = [s["message"]] if s["message"] else []
        if s["interrupted"]:
            extra.append("it was interrupted in the middle of a turn")
        out.append(f"{where}  {s['agent']}  {says[s['result']]}: {s['title'] or s['cwd']}" + "".join(f"; {e}" for e in extra))
    return out


def cmd_update(mgr: Manager, args: argparse.Namespace) -> int:
    report = mgr.update(args.names or None)
    human = "\n".join(f"{name}: {line}" for name, lines in report.items() for line in lines)
    _emit(args, report, human)
    return 0 if all(not line.startswith("failed") for lines in report.values() for line in lines) else 1


def cmd_proxy(mgr: Manager, args: argparse.Namespace) -> int:
    from .front_door import proxy

    return proxy(args.host, mgr.cfg)


def _detached(mgr: Manager) -> Any:
    """Run a job after this process, and the ssh session it belongs to, are gone."""
    def spawn(job: Any) -> None:
        sys.stdout.flush()
        sys.stderr.flush()
        if detach():
            return
        status = 0
        try:
            mgr.log = lambda m: syslog.syslog(m)
            job()
        except BaseException as e:
            syslog.syslog(f"agent: worker failed: {e!r}")
            status = 1
        finally:
            os._exit(status)  # never back into the caller's code
    return spawn


def _prompt(args: argparse.Namespace) -> str:
    return args.prompt if args.prompt is not None else sys.stdin.read()


def cmd_agent(mgr: Manager, args: argparse.Namespace) -> int:
    by = getattr(args, "by", agents.OPERATOR)
    syslog.openlog("orchard")
    say = mgr.log

    def log(m: str) -> None:
        # Who prompted what must be on record, whoever asked.
        syslog.syslog(m)
        if by == agents.OPERATOR:
            say(m)

    mgr.log = log
    a = agents.Agents(mgr, by=by, spawn=_detached(mgr))
    try:
        _emit(args, *args.agent_fn(a, args))
    except OrchardError as e:
        if not args.json:
            raise
        print(json.dumps(agents.error_dict(e)))
        return 1
    return 0


def _agent_ls(a: agents.Agents, args: argparse.Namespace) -> tuple[Any, str]:
    data = a.overview(args.name)
    out = []
    for ws in data["workspaces"]:
        if ws.get("error"):
            out.append(f"{ws['name']}: {ws['error']['message']}")
        for s in ws["sessions"]:
            doing = s.get("activity") or (s.get("recap") or s.get("last_reply") or {}).get("text") or (s.get("recent_prompts") or [{}])[-1].get("text") or s.get("title") or ""
            out.append(f"{s['session']:<28} {s['agent']:<7} {s['state']:<8} {s.get('branch') or '-':<28} {' '.join(doing.split())[:110]}")
    for r in data["launches"] + data["tasks"]:
        why = f"  {r['error']['message']}" if r.get("error") else ""
        out.append(f"{r['id']:<28} {r['agent']:<7} {r['state']:<8} {r['workspace']:<28} {' '.join(r['prompt'].split())[:80]}{why}")
    return data, "\n".join(out)


def _agent_launch(a: agents.Agents, args: argparse.Namespace) -> tuple[Any, str]:
    d = a.launch(args.name, _prompt(args), agent=args.agent, worktree=args.worktree, label=args.label, base=args.base, repo=args.repo)
    kind = "new" if d["new_workspace"] else "existing"
    return d, f"{d['id']} {d['state']} in {kind} workspace {d['workspace']}{' (already asked for)' if d['repeated'] else ''}"


def _agent_read(a: agents.Agents, args: argparse.Namespace) -> tuple[Any, str]:
    d = a.read(args.session, args.lines)
    return d, d["text"]


def _agent_send(a: agents.Agents, args: argparse.Namespace) -> tuple[Any, str]:
    return a.send(args.session, _prompt(args)), f"sent to {args.session}"


def _agent_interrupt(a: agents.Agents, args: argparse.Namespace) -> tuple[Any, str]:
    d = a.interrupt(args.session)
    return d, json.dumps(d["result"])


def _agent_resume(a: agents.Agents, args: argparse.Namespace) -> tuple[Any, str]:
    d = a.resume(args.name)
    return d, "\n".join(_reopened_lines(d["sessions"]))


def _task_text(d: dict[str, Any]) -> str:
    if d["state"] == "done":
        extra = [f"note: {n}" for n in d.get("notes") or []] + [f"refused: {r}" for r in d.get("refused") or []]
        return "\n".join([d["answer"], *extra])
    return f"{d['id']} {d['state']}" + (f": {d['error']['message']}" if d.get("error") else "")


def _task_run(a: agents.Agents, args: argparse.Namespace) -> tuple[Any, str]:
    d = a.task_run(args.name, _prompt(args), agent=args.agent, repo=args.repo, wait=args.wait)
    return d, _task_text(d)


def _task_result(a: agents.Agents, args: argparse.Namespace) -> tuple[Any, str]:
    d = a.task_result(args.id, args.wait)
    return d, _task_text(d)


def _task_cancel(a: agents.Agents, args: argparse.Namespace) -> tuple[Any, str]:
    d = a.task_cancel(args.id)
    return d, _task_text(d)


def _agent_parser(ag: argparse.ArgumentParser, common: argparse.ArgumentParser) -> None:
    sub = ag.add_subparsers(dest="agent_cmd", required=True, metavar="ACTION")

    def add(to: Any, name: str, fn: Any, help: str, prompt: bool = False) -> argparse.ArgumentParser:
        sp = to.add_parser(name, help=help, parents=[common])
        sp.set_defaults(agent_fn=fn)
        if prompt:
            sp.add_argument("--prompt", help="the text (default: read from stdin)")
        return sp

    def agent_and_repo(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--agent", default="claude", choices=agents.AGENTS)
        sp.add_argument("--repo", help="checkout under ~/work, when the workspace has several")

    add(sub, "ls", _agent_ls, "every agent and what it is doing").add_argument("name", nargs="?", help="one workspace")
    la = add(sub, "launch", _agent_launch, "start an interactive agent with a prompt, in its own git worktree", prompt=True)
    la.add_argument("name", help="workspace; created if there is none of that name")
    agent_and_repo(la)
    la.add_argument("--worktree", default="new", help="new (default), main (the main checkout), or the name of an existing one")
    la.add_argument("--name", dest="label", help="name for the new worktree and its branch agent/<name>")
    la.add_argument("--base", help="branch on GitHub to start from (default: the repository's default branch)")
    rd = add(sub, "read", _agent_read, "a session's screen")
    rd.add_argument("session", help="<workspace>/<terminal>, as `dev agent ls` prints it")
    rd.add_argument("--lines", type=int, default=0, help="lines of history above the screen")
    add(sub, "send", _agent_send, "type a prompt into a session", prompt=True).add_argument("session")
    add(sub, "interrupt", _agent_interrupt, "press a session's stop key").add_argument("session")
    add(sub, "resume", _agent_resume, "reopen conversations that a rebase ended and could not bring back").add_argument("name", help="workspace")
    tk = sub.add_parser("task", help="ask one question, get one answer, no session").add_subparsers(dest="task_cmd", required=True, metavar="ACTION")
    tr = add(tk, "run", _task_run, "ask an existing workspace", prompt=True)
    tr.add_argument("name", nargs="?", help="workspace (default: the host's default one)")
    agent_and_repo(tr)
    tr.add_argument("--wait", type=float, default=0, metavar="SECONDS", help="wait this long for the answer")
    ts = add(tk, "result", _task_result, "the answer, if there is one yet")
    ts.add_argument("id")
    ts.add_argument("--wait", type=float, default=0, metavar="SECONDS")
    add(tk, "cancel", _task_cancel, "stop a task").add_argument("id")


def _expiry(mgr: Manager, spec: str | None) -> str | None:
    """`--for 2h|30m|3d` or an ISO timestamp -> ISO timestamp."""
    if not spec:
        return None
    units = {"m": "minutes", "h": "hours", "d": "days"}
    if spec[-1] in units and spec[:-1].isdigit():
        return (mgr.now() + timedelta(**{units[spec[-1]]: int(spec[:-1])})).isoformat(timespec="seconds")
    try:
        from datetime import datetime

        return datetime.fromisoformat(spec).isoformat(timespec="seconds")
    except ValueError:
        raise OrchardError(f"--for {spec!r}: use 30m, 2h, 3d or an ISO timestamp") from None


def _permissions(spec: str | None) -> dict[str, str] | None:
    """`contents=read,pull_requests=write` -> dict."""
    if not spec:
        return None
    out: dict[str, str] = {}
    for item in spec.split(","):
        k, _, v = item.partition("=")
        if not k or v not in ("read", "write", "admin"):
            raise OrchardError(f"--permissions {spec!r}: use name=read|write[,...]")
        out[k.strip()] = v
    return out


def _kind_value(args: argparse.Namespace) -> tuple[str, str]:
    """`ssh:printers` / `github:spott/iac` name their kind in the value, the
    way `dev ls` prints grants; `--kind` is the long form (some ssh clients
    — Blink — eat `--options` after the host, so the prefix needs no flag)."""
    kind, value = args.kind, args.value
    head, sep, rest = value.partition(":")
    if sep and head in GRANT_KINDS and "/" not in head:
        kind, value = head, rest
    return kind, value


def cmd_grant(mgr: Manager, args: argparse.Namespace) -> int:
    kind, value = _kind_value(args)
    ws = mgr.grant(args.name, kind, value, permissions=_permissions(args.permissions), expires=_expiry(mgr, args.for_))
    _emit(args, ws.as_dict(), f"{ws.name} grants: {_grants_cell(ws)}")
    return 0


def cmd_grants(mgr: Manager, args: argparse.Namespace) -> int:
    """What a workspace holds and what it could be given. Read-only, and the
    one grant verb a workspace may run on itself: an agent that is refused
    somewhere looks here and tells its operator which `dev grant` to run."""
    ws = mgr.require(args.name)
    live = active_grants(ws.grants)
    held = []
    for g in ws.grants:
        state = "expired" if g not in live else (f"until {g['expires']}" if g.get("expires") else "standing")
        perms = g.get("permissions")
        extra = "  " + ",".join(f"{k}={v}" for k, v in sorted(perms.items())) if perms else ""
        held.append({"grant": f"{g.get('kind')}:{g['value']}", "state": state, "extra": extra})
    width = max((len(h["grant"]) for h in held), default=0)
    text = [f"{ws.name} holds:"] + [f"  {h['grant'].ljust(width)}  {h['state']}{h['extra']}" for h in held]
    if not held:
        text.append("  nothing")
    text += ["", "A workspace cannot grant itself. The operator runs, on the orchard host:",
             f"  dev grant {ws.name} <kind>:<value> [--for 2h]", "", grants_help(mgr.cfg, ws.name).rstrip("\n")]
    _emit(args, {"workspace": ws.name, "grants": ws.grants, "active": live}, "\n".join(text))
    return 0


def cmd_revoke(mgr: Manager, args: argparse.Namespace) -> int:
    kind, value = _kind_value(args)
    ws = mgr.revoke(args.name, kind, value)
    _emit(args, ws.as_dict(), f"{ws.name} grants: {_grants_cell(ws)}")
    return 0


def cmd_token(mgr: Manager, args: argparse.Namespace) -> int:
    if args.role and args.kind != "k8s":
        raise OrchardError(f"dev token {args.kind} takes no role")
    tok = mgr.token(args.name, args.kind, args.role)
    if args.kind == "k8s" and args.exec_:
        # kubectl credential plugin protocol.
        print(json.dumps({
            "apiVersion": "client.authentication.k8s.io/v1", "kind": "ExecCredential",
            "status": {"token": tok["token"], "expirationTimestamp": tok["expires_at"]},
        }))
        return 0
    if args.kind == "ssh":
        _emit(args, tok, f"{tok['workspace']}: certificate for {', '.join(tok['principals'])} until {tok['expires']} at {tok['certificate']}")
        return 0
    if args.git:
        # git credential helper protocol (`get`): the token is the password.
        print(f"username=x-access-token\npassword={tok['token']}")
        return 0
    _emit(args, tok, tok["token"])
    return 0


def cmd_sweep(mgr: Manager, args: argparse.Namespace) -> int:
    touched = mgr.sweep()
    _emit(args, {"touched": touched}, f"swept: {', '.join(touched) or 'nothing to change'}")
    return 0


def cmd_secrets(mgr: Manager, args: argparse.Namespace) -> int:
    sec = mgr.secrets
    if not sec.configured:
        raise OrchardError("no secrets are configured on this host (services.orchard.secrets.env)")
    if args.action == "ls":
        keys, age = sec.cached()
        data = {"keys": keys, "age_seconds": None if age is None else int(age), "configured": sorted(sec.cfg.secrets_env)}
        human = "no secrets cached yet" if age is None else f"cached {int(age)}s ago: {', '.join(keys)}"
        _emit(args, data, human)
        return 0
    pushed: list[str] = []
    refreshed: list[str] = []
    if args.action == "refresh":
        refreshed = sec.refresh()
    targets = [mgr.require(n) for n in args.names] if args.names else [w for w in mgr.list() if w.running]
    for ws in targets:
        if not ws.running:
            mgr.log(f"{ws.name}: not running, nothing pushed")
            continue
        mgr._push_secrets(ws)
        mgr._push_deploy(ws)
        mgr._push_secret_grants(ws, fresh=True)
        pushed.append(ws.name)
    _emit(args, {"refreshed": refreshed, "pushed": pushed}, f"pushed into {', '.join(pushed) or 'no workspace'}")
    return 0


def grants_help(cfg: Config | None, workspace: str = "NAME") -> str:
    """The grant catalog for `dev --help` and `dev grant --help`: every
    value `dev grant NAME <kind>:<value>` takes on this host and what it
    lets the workspace do. Without a readable config, the kinds alone."""
    if cfg is None:
        return (f"grants (dev grant {workspace} <kind>:<value> [--for 2h]):\n"
                "  github:<repo>      a repository\n"
                f"  github:{READ_ALL}    every repository, read-only\n"
                "  ssh:<principal>    an ssh certificate principal\n"
                "  k8s:<role>         a Kubernetes role\n"
                "  secret:<name>      a bundle of credentials from the host's catalog\n")
    rows: list[tuple[str, str]] = []
    if cfg.github_enabled():
        perms = ", ".join(f"{k}={v}" for k, v in sorted(cfg.github_default_permissions.items())) or "the App's full set"
        rows.append(("github:<repo>", f"a repository under {cfg.github_owner} (or owner/repo): {perms}; --permissions narrows it"))
        rows.append((f"github:{READ_ALL}", f"every repository the GitHub App is installed on, read-only ({', '.join(cfg.github_read_all_permissions)}); replaces the workspace's other github grants"))
    else:
        rows.append(("github:<repo>", "off on this host (no GitHub App configured)"))
    if cfg.ssh_ca_enabled():
        names = dict(cfg.ssh_principals)
        if cfg.deploy_enabled():
            window = f"opens the deploy window; needs --for, at most {cfg.deploy_max_hours}h"
            mine = names.get(cfg.deploy_principal, "")
            names[cfg.deploy_principal] = f"{mine}; {window}" if mine else window
        for name in sorted(names):
            rows.append((f"ssh:{name}", names[name]))
        rows.append(("ssh:<principal>", f"any other principal the hosts accept; certificates last {cfg.ssh_cert_minutes} min"))
    else:
        rows.append(("ssh:<principal>", "off on this host (no ssh CA configured)"))
    if cfg.k8s_enabled():
        for name in sorted(cfg.k8s_roles):
            role = cfg.k8s_roles[name]
            what = role.get("description") or f"ServiceAccount {role.get('serviceAccount', '?')}"
            rows.append((f"k8s:{name}", f"{what} (namespace {role.get('namespace', '?')})"))
        if not cfg.k8s_roles:
            rows.append(("k8s:<role>", "no roles in this host's catalog"))
    else:
        rows.append(("k8s:<role>", "off on this host (no cluster configured)"))
    for name in sorted(cfg.secret_grants):
        spec = cfg.secret_grants[name]
        carries = [*sorted(spec.get("env") or {}), *sorted(spec.get("files") or {})]
        what = spec.get("description") or "a bundle of credentials"
        where = f"{cfg.secret_grant_path(name)}/ ({', '.join(carries)})" if carries else cfg.secret_grant_path(name)
        limit_h = int(spec.get("max_hours") or 0)
        when = f"; needs --for, at most {limit_h}h" if limit_h else ""
        rows.append((f"secret:{name}", f"{what}; lands in {where}{when}"))
    if not cfg.secret_grants:
        rows.append(("secret:<name>", "no secret grants in this host's catalog"))
    width = max(len(k) for k, _ in rows)
    lines = [f"grants (dev grant {workspace} <kind>:<value> [--for 2h]; dev revoke takes the same; dev grants {workspace} shows what it holds):"]
    lines += [f"  {k.ljust(width)}  {v}" for k, v in rows]
    return "\n".join(lines) + "\n"


def build_parser(cfg: Config | None = None) -> argparse.ArgumentParser:
    raw = argparse.RawDescriptionHelpFormatter
    p = argparse.ArgumentParser(prog="dev", description="Orchard workspaces on Incus.", epilog=grants_help(cfg), formatter_class=raw)
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.add_argument("--version", action="version", version=f"orchard {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="VERB")
    # `dev ls --json` must work as well as `dev --json ls`; SUPPRESS keeps the
    # subparser from overriding the top-level value when the flag is absent.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    def add(name: str, fn: Any, help: str) -> argparse.ArgumentParser:
        sp = sub.add_parser(name, help=help, parents=[common])
        sp.set_defaults(fn=fn)
        return sp

    add("ls", cmd_ls, "list workspaces")
    add("status", cmd_status, "show one workspace").add_argument("name")
    c = add("create", cmd_create, "create (or start) a workspace; `name.repo` clones owner/repo and grants it")
    c.add_argument("name")
    c.add_argument("--repo", help="repository to clone and grant (owner/repo, or repo under the configured owner)")
    c.add_argument("--agent", help="agent label recorded on the workspace")
    c.add_argument("--image", help="image alias or fingerprint (default: configured image)")
    add("start", cmd_start, "start a workspace and wait for ssh").add_argument("name")
    s = add("stop", cmd_stop, "stop a workspace")
    s.add_argument("name")
    s.add_argument("--force", action="store_true")
    add("restart", cmd_restart, "stop then start").add_argument("name")
    n = add("rename", cmd_rename, "rename a workspace (stops and restarts a running one)")
    n.add_argument("old")
    n.add_argument("new")
    r = add("rm", cmd_rm, "delete a workspace; its volume is kept for the grace period")
    r.add_argument("name")
    r.add_argument("--now", action="store_true", help="delete the volume immediately")
    r.add_argument("--tree", action="store_true", help="also delete forks of it")
    g = add("gc", cmd_gc, "delete trashed volumes past the grace period")
    g.add_argument("--dry-run", action="store_true")
    f = add("fork", cmd_fork, "copy a workspace (volume and image) into a new one with fresh identity")
    f.add_argument("parent")
    f.add_argument("--as", dest="as_name", metavar="CHILD", help="name of the fork (default: <parent>-N)")
    b = add("rebase", cmd_rebase, "move a workspace onto another image, keeping volume, address and identity")
    b.add_argument("name")
    b.add_argument("--image", help="image alias or fingerprint (default: configured image)")
    b.add_argument("--rollback", action="store_true", help="swap the previous instance back in")
    b.add_argument("--restore", action="store_true", help="with --rollback: also reset the volume to the pre-rebase snapshot")
    busy = b.add_mutually_exclusive_group()
    busy.add_argument("--wait", action="store_true", help="wait until no agent is in the middle of a turn (default: refuse)")
    busy.add_argument("--force", action="store_true", help="interrupt agents that are at work")
    b.add_argument("--prune", action="store_true", help="delete the previous instances and pre-rebase snapshots")
    u = add("update", cmd_update, "re-lock project flakes under ~/work to the image's nixpkgs")
    u.add_argument("names", nargs="*", help="workspaces (default: every running one)")
    add("proxy", cmd_proxy, "front-door path: ensure running, then relay stdio to its sshd").add_argument("host")
    gr = add("grant", cmd_grant, "let a workspace reach something (github: a repository; ssh: a principal; k8s: a role; secret: a credential bundle); tokens follow on the next mint")
    gr.epilog, gr.formatter_class = grants_help(cfg), raw
    gr.add_argument("name")
    gr.add_argument("value", help="github: owner/repo, or repo under the configured owner, or read-all; ssh: a principal such as ro, printers, deploy; k8s: a role from the host's catalog; secret: a bundle from the host's catalog. `ssh:printers` / `k8s:mcp` / `secret:ha` / `github:iac` name the kind in the value")
    gr.add_argument("--kind", default="github", choices=sorted(GRANT_KINDS))
    gr.add_argument("--for", dest="for_", metavar="DURATION", help="expire after 30m, 2h, 3d, or at an ISO timestamp")
    gr.add_argument("--permissions", help="narrow the token: contents=read,pull_requests=write,...")
    add("grants", cmd_grants, "what a workspace holds and what it could be granted (also from inside one)").add_argument("name")
    rv = add("revoke", cmd_revoke, "take a grant away and revoke the workspace's live tokens")
    rv.add_argument("name")
    rv.add_argument("value", help="as for grant; `ssh:printers` names the kind in the value")
    rv.add_argument("--kind", default="github", choices=sorted(GRANT_KINDS))
    t = add("token", cmd_token, "mint (or reuse) a short-lived token limited to the workspace's grants")
    t.add_argument("kind", choices=["github", "ssh", "k8s"])
    t.add_argument("name")
    t.add_argument("role", nargs="?", help="k8s: which granted role (optional when the workspace has one)")
    t.add_argument("--exec", dest="exec_", action="store_true", help="k8s: print a kubectl ExecCredential")
    t.add_argument("--git", action="store_true", help="print it in git credential-helper form")
    add("sweep", cmd_sweep, "re-mint narrower certificates, close lapsed deploy windows and remove lapsed secret grants as grants expire (a timer)")
    _agent_parser(add("agent", cmd_agent, "coding agents: list, launch, read, prompt, interrupt; one-shot tasks"), common)
    sc = add("secrets", cmd_secrets, "the secrets every workspace gets at start: refresh the cache, push (also re-reads secret grants), list")
    sc.add_argument("action", choices=["refresh", "push", "ls"])
    sc.add_argument("names", nargs="*", help="workspaces to push into (default: every running one)")
    return p


# What a workspace may do to itself through its self-service key.
SELF_VERBS = {"ls", "status", "grants", "stop", "rename", "rm", "token"}
# ...and which of those end its own ssh session, so they run detached.
SELF_DETACHED = {"stop", "rename", "rm"}


class SelfRefused(OrchardError):
    pass


def self_argv(argv: list[str], self_name: str) -> list[str]:
    """Rewrite a command typed inside workspace `self_name` so it can only
    act on that workspace: the name argument is implied (`dev rename bar`,
    `dev rm`) and, if given, must be its own."""
    flags = [a for a in argv if a.startswith("-")]
    words = [a for a in argv if not a.startswith("-")]
    if not words:
        return argv
    verb, rest = words[0], words[1:]
    if verb not in SELF_VERBS:
        raise SelfRefused(f"{verb!r} is not available from inside a workspace (only: {', '.join(sorted(SELF_VERBS))})")
    if verb == "ls":
        return [verb, *flags]
    if verb == "rename":
        if len(rest) == 1:
            rest = [self_name, rest[0]]
        elif len(rest) == 2 and rest[0] != self_name:
            raise SelfRefused(f"a workspace may only rename itself ({self_name})")
    elif verb == "token":
        # `dev token github` -> `dev token github <self>`;
        # `dev token k8s [role]` -> `dev token k8s <self> [role]`
        if len(rest) == 1:
            rest = [rest[0], self_name]
        elif rest[0] == "k8s" and len(rest) == 2 and rest[1] != self_name:
            rest = [rest[0], self_name, rest[1]]
        elif len(rest) >= 2 and rest[1] != self_name:
            raise SelfRefused(f"a workspace may only mint tokens for itself ({self_name})")
    else:
        if not rest:
            rest = [self_name]
        elif rest[0] != self_name:
            raise SelfRefused(f"a workspace may only act on itself ({self_name})")
    return [verb, *rest, *flags]


def detach() -> bool:
    """Double-fork. Returns True in the parent (which should exit now) and
    False in the detached child, whose stdio is /dev/null and whose log
    goes to syslog, so finishing the job does not depend on the ssh
    session that asked for it (which the job is about to end)."""
    if os.fork() > 0:
        return True
    os.setsid()
    if os.fork() > 0:
        os._exit(0)
    devnull = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(devnull, fd)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    return False


def main(argv: list[str] | None = None, self_name: str | None = None, gateway: bool = False) -> int:
    try:
        help_cfg: Config | None = Config.load()
    except OrchardError:
        help_cfg = None  # the verb reports it below; --help still works
    parser = build_parser(help_cfg)
    try:
        if self_name is not None:
            argv = self_argv(list(argv or []), self_name)
        args = parser.parse_args(argv)
        if gateway:
            # Decided on the parsed verb, so no spelling of the command line
            # gets around it.
            if args.cmd != "agent":
                raise SelfRefused(f"{args.cmd!r} is not available to a gateway key (only: agent)")
            args.by = agents.GATEWAY
    except SystemExit as e:
        return int(e.code or 0)
    except OrchardError as e:
        print(f"dev: {e}", file=sys.stderr)
        return 1
    try:
        cfg = Config.load()
        mgr = Manager(cfg, Incus(cfg.incus))
        if self_name is not None and args.cmd in SELF_DETACHED:
            what = {
                "stop": f"stopping {self_name}",
                "rm": f"removing {self_name}; its volume is kept {cfg.rm_grace_days} days as trash",
                "rename": f"renaming {self_name} to {getattr(args, 'new', '?')}; reconnect under the new name",
            }[args.cmd]
            print(f"{what}; this session ends now", file=sys.stderr, flush=True)
            if detach():
                return 0
            syslog.openlog("orchard")
            mgr.log = lambda m: syslog.syslog(f"{self_name}: {m}")
            args.json = False
            sys.stdout = open(os.devnull, "w")
        return args.fn(mgr, args)
    except OrchardError as e:
        print(f"dev: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
