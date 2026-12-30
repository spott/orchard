# orchard

Per-workspace dev containers on [Incus](https://linuxcontainers.org/incus/),
behind one ssh front door.

```
ssh foo.orchard
```

lands you in workspace `foo`. If it does not exist it is created from the
configured image; if it is stopped it is started. Nothing to provision, no
chatter on stdout, and your ssh client authenticates against the container
with your own key. Orchard never sees it.

Orchard is a small Python package (standard library only) plus a NixOS module:

| Piece | What |
|---|---|
| `dev` | the operator CLI: `create`, `ls`, `status`, `start`, `stop`, `restart`, `rename`, `rm`, `gc`, `fork`, `rebase`, `update`, `grant`, `revoke`, `token`, `secrets`, `proxy` |
| `orchard-front-door` | the sshd `ForceCommand` for the jump user; speaks `proxy <host>` and `dev <args>` |
| `orchard-dns` | the wake resolver: serves the workspace zone, starts or creates what is looked up |
| `orchard-authorized-keys` | sshd `AuthorizedKeysCommand`: the workspaces' self-service keys |
| `services.orchard` | NixOS module: jump user, sshd `Match` block, config file, resolver service, daily `gc` timer |

## How it works

- A **workspace is an Incus instance** with the workspace's name. Its only
  metadata are `user.orchard.*` config keys on the instance (`managed`,
  `created`, `repo`, `agent`, `parent`, `grants`, `clone`). There is no
  database; `dev ls` is a filtered `incus list`.
- A workspace name is **`name` or `name.repo`**. The repo part matters
  only at create: `blah.iac` clones `<owner>/iac` into `~/work/iac` and
  seeds the workspace's grants with that repository (see below). A bare
  name that is one of the owner's repositories does the same: `iac` (or
  `ssh iac.orchard`) clones `<owner>/iac`; a bare name the App's
  installation does not list is a plain, empty workspace — so a scratch
  workspace just needs a name that is not one of your repositories. From then
  on `blah.iac` is just its name: what it may reach is its grant list,
  which may drift from the name (a `blah.iac` can lose `iac` and gain
  `orchard`; renaming is optional). Incus instance names cannot contain
  dots, so the instance and volume are `blah--iac` and `ws-blah--iac`;
  `--` is therefore reserved inside a name. Forks of `blah.iac` are
  `blah-N.iac`.
- Each workspace has a **custom storage volume `ws-<name>`** mounted at
  `~/work` inside the container (idmapped, owned by the workspace user). The
  root filesystem is disposable and comes from the image; the volume is the
  thing that persists. `rm` renames the volume to `trash-<name>-<stamp>` and
  `gc` deletes it after the grace period, so a mistaken `rm` is recoverable.
- The **front door** is a dedicated user (default `dev`) whose every ssh
  login runs `orchard-front-door`. For `proxy foo.orchard` it strips the
  suffix, takes a per-workspace lock, creates or starts `foo`, waits for its
  sshd, then relays bytes between the ssh connection and the container's
  port 22. Two clients racing to create the same workspace serialise on the
  lock; the loser just attaches.
- **`fork PARENT [--as CHILD]`** copies a workspace: the parent is stopped
  for the volume copy (so databases on it are consistent) and started
  again, then the child is made from the parent's *own* image fingerprint
  with the copy attached and `user.orchard.parent` set. Identity is fresh:
  new host keys, new self-service key, new address. Default child name
  `<parent>-N`; `fork_limit` caps the children per parent; `rm --tree`
  removes a workspace with its forks.
- **`rebase NAME [--image ALIAS]`** moves a workspace onto another image
  keeping its volume, address, metadata and identity (host keys,
  machine-id, self-service key are copied over). The volume gets a
  `pre-rebase-<stamp>` snapshot first and the old instance is parked,
  stopped and unmanaged, as `<name>-old-<stamp>`. `rebase --rollback NAME`
  swaps the parked instance back (`--restore` also resets the volume to the
  snapshot); `rebase --prune NAME` deletes parked instances and snapshots.
  Same image as the current one: no-op.
  **Agent sessions come back:** every open Claude Code and codex conversation
  is reopened in its old folder, where it waits for a prompt; nothing carries
  on by itself. If an agent is in the middle of a turn, or a one-shot task is
  running, the rebase is refused: `--wait` waits for them, `--force`
  interrupts them. The answer lists what came back, what did not (pi, and
  anything nobody had written in yet) and which other terminals and servers
  ended. Background commands, unsent text and `/tmp` are lost. A failed
  reopen does not fail the rebase; `dev agent resume NAME` tries again.
  After `--rollback --restore` nothing is reopened.
- **`update [NAME...]`** runs `nix flake update nixpkgs` (and
  `nixpkgs-stable`) in every `~/work/*` project with a flake, as the
  workspace user, in the named or all running workspaces: the re-lock step
  after an image bump when the image's registry pins moved.
- All verbs are idempotent and `--json`-capable. Exit codes: 0 ok, 1 failure,
  2 usage. A failed `create` removes what it made; a volume it adopted is
  never deleted; a failed `fork` drops its copy; a failed `rebase` puts the
  old instance back.

## Agents

`dev agent` looks after the coding agents (`claude`, `codex`, `pi`) running in
the workspaces. The prompt is read from stdin, so its length and quoting do
not matter; `--json` answers carry `"schema": 1`, errors a `code`.

```
dev agent ls                                    # every agent and what it is doing
echo "fix the search timeout" | dev agent launch search.bkmk
dev agent read search.bkmk/t1 --lines 200       # its screen
echo "also add a test" | dev agent send search.bkmk/t1
dev agent interrupt search.bkmk/t1
echo "is anything failing in the cluster?" | dev agent task run --wait 60
```

- **`launch WORKSPACE`** creates the workspace if there is none of that name
  and answers at once; the rest happens in the background and shows in `ls`.
  The agent gets its own **git worktree**, `~/work/.worktrees/<repo>/<name>` on
  branch `agent/<name>`, made from the default branch on GitHub.
  `--worktree main` uses the main checkout, `--worktree NAME` an existing
  worktree, `--base BRANCH` another starting point. The same request within
  ten minutes returns the first launch.
- **`ls`** gives evidence, not a verdict, because session titles go stale:
  the agent's state and current step, Claude Code's latest recap (for
  codex and pi, which write none, their last reply), the last three prompts,
  branch, pull request, original prompt.
- **`task run [WORKSPACE]`** asks one question without a session, in an
  existing workspace (default: `agents.defaultWorkspace`). `task result ID`
  fetches a later answer. Nobody can approve anything for it, so what would
  need approval is refused and listed.
- **`dev gc`** removes a worktree once nothing runs in it, nothing in it is
  uncommitted and all its commits are on GitHub. Everything else stays.

Sessions run under [herdr-core](https://herdr.dev) (`hc`) inside the
workspace; the image needs `hc`, `python3` and `git`. An agent started outside
it, in a plain ssh session, is not seen.

`gatewayKeys` are ssh keys that may run `dev agent` and nothing else, for a
service such as an MCP server; at most `agents.gatewayLimit` of its agents
work at once. Such a key cannot grant anything, but a prompt acts with
whatever the prompted workspace holds, including an open deploy window.
Launches, prompts, interrupts and tasks are logged to syslog with their target,
without the text.

## Grants and GitHub tokens

What a workspace may reach is a list of **grants** on its manifest
(`user.orchard.grants`, JSON: kind, value, optional permissions and expiry,
who granted it and when). Grants are data, never derived from the name at
request time: a workspace that renames itself to `iac` does not become iac.
Forks inherit the parent's grants. Kinds: `github` (a repository, or `read-all`) and `ssh` (a certificate principal, below).

```
dev grant blah.iac orchard                      # + spott/orchard (owner from config)
dev grant blah.iac spott/mcps --for 2h          # expires on its own
dev grant blah.iac iac --permissions contents=read
dev grant lab.iac github:read-all               # every repository, read-only
dev revoke blah.iac orchard                     # and revokes the workspace's live tokens
dev ls                                          # GRANTS column
```

With `services.orchard.github` the host holds a **GitHub App**'s private
key and mints **installation tokens** per workspace, narrowed to the
repositories in its active grants and to the union of their permissions. A
grant that names none means the host's default set (`github.defaultPermissions`:
contents, pull requests and workflows read-write, metadata read), so a
`name.repo` workspace never gets the App's administrative permissions unless
an operator grants them. `create` and `grant` refuse a repository the App's
installation does not reach (the wake resolver answers NXDOMAIN for the
same). Tokens live one
hour, are cached on the host until shortly before they expire, and are
revoked whenever the grant list changes or the workspace is removed:

```
dev token github blah.iac           # operator, on the host
dev token github                    # from inside: this workspace only
dev token github --git              # git credential-helper output
```

`github:read-all` covers every repository the App is installed on, including
ones added later, and only ever reads (`github.readAllPermissions` names
what). A token has one permission set for all its repositories, so a write
grant beside it would make everything writable; therefore granting it drops
the workspace's other github grants, and while it stands `dev grant` refuses
to add one.

The image's git credential helper and `gh` wrapper call the last form, so a
grant made from the phone applies within the hour and a revoke at once.
Pushes and pull requests appear as the App (`<app>[bot]`), a different
actor than the operator. Mint requests are signed with `openssl dgst` (RS256);
the key never enters a workspace.

A lookup of `name.repo` for a repository the App does not reach answers
NXDOMAIN and creates nothing (the installation's repository list is cached
for an hour; one that is not on it is looked up again, at once for `dev grant`
and `--repo`, at most once a minute for lookups and bare names); a typo in the name part still creates, and `gc` reaps it. A
bare name is never refused: it clones when the (cached) list has a
repository of that name and is a plain workspace otherwise — including when
the list cannot be fetched at all, so a GitHub outage degrades to "no clone",
not "no workspace".

## Grants and ssh certificates

With `services.orchard.sshCA` the host holds an **ssh user CA** and signs,
per workspace, a short-lived **certificate** (default one hour) for the
**principals** in its active `ssh` grants. Principals are roles the hosts
map to users themselves (`TrustedUserCAKeys` + `AuthorizedPrincipalsFile`):
for example `ro` → a read-only user everywhere, `printers` → `ops` on the
printer hosts, `deploy` → `ops` on every host. Which principal reaches what
is the fleet's business; orchard only signs what was granted.

```
dev grant blah.iac ssh:ro                 # diagnose anywhere (`--kind ssh ro` is the long form)
dev grant blah.iac ssh:printers --for 4h  # operate one host group, for a while
dev grant iac ssh:deploy --for 2h         # the time-boxed deploy window
dev revoke blah.iac ssh:printers          # certificate dropped at once
dev token ssh blah.iac                           # operator; `dev token ssh` from inside
```

The key pair is generated on the host, signed (`ssh-keygen -s`, identity
`ws:<name>` so the target's sshd log names the workspace), pushed into
`/run/user/<uid>/orchard/ssh/id_ed25519{,-cert.pub}` and forgotten; the CA
key never leaves the host. A workspace with ssh grants gets a certificate
when `dev` starts it and whenever a grant changes; the image's ssh config
points at the files and re-mints through `dev token ssh` when the
certificate has lapsed, so an agent just runs `ssh ro@host`. Nothing is on
the volume: a stopped or rebased workspace holds no certificate, and a fork
inherits grants but is minted afresh. Revoking a grant drops the live
certificate; sessions already open stay open until they end.

## Kubernetes

With `services.orchard.k8s` a `k8s:<role>` grant gives a workspace a
`kubectl` that works, with nothing long-lived inside it. A **role** is one
ServiceAccount in one namespace, from the host's catalog (`k8s.roles`); what
it can do is that account's RBAC in the cluster, which orchard does not
manage. The host holds a **minter** token whose only right is creating
tokens for those accounts.

`dev grants NAME` shows what a workspace holds and what it could be given;
it also works from inside the workspace (`dev grants`), where granting does
not: an agent that is refused somewhere can tell its operator which
`dev grant` to run.

`dev --help` (and `dev grant --help`) lists every grant this host can give
and what it means: the k8s roles with their `description`, and the ssh
principals described in `sshCA.principals`.

```
dev grant blah.mcps k8s:mcp          # a context `mcp` appears in the workspace's kubeconfig
dev grant iac k8s:cluster-view --for 8h
dev revoke blah.mcps k8s:mcp         # context gone, cached token dropped
dev token k8s blah.mcps mcp          # operator; `dev token k8s [role]` from inside
```

The kubeconfig is `/run/user/<uid>/orchard/kubeconfig` (the image points
`KUBECONFIG` at it): one context per active role, default namespace the
role's, and as its user a credential plugin, `dev token k8s <role> --exec`.
Each `kubectl` call asks the host, which answers from a per-workspace cache
or with a fresh TokenRequest (`k8s.tokenMinutes`, default an hour). The file
itself holds no secret. A bound token cannot be recalled: a revoked or
expired grant stops the next mint at once, and a token already handed out
lives out its hour.

## The deploy window

Changing the lab (a Colmena switch, a Proxmox snapshot) needs more than a
certificate: the Proxmox password and the 1Password reads behind Colmena's
keys. With `services.orchard.deploy` those exist in a workspace only while it
holds an `ssh:deploy` grant, which must carry an expiry (`--for`, at most
`deploy.maxHours`):

```
dev grant iac ssh:deploy --for 2h    # open the window: certificate gains `deploy`,
                                     # /run/user/<uid>/orchard/deploy.env appears
dev revoke iac ssh:deploy            # close it now; `dev sweep` (timer) closes it on expiry
```

`deploy.env` holds `OP_SERVICE_ACCOUNT_TOKEN` (the deploy account, read-only
on the vault deploys need) and the configured `env` values; `deploy.files`
land next to it under `deploy/` (an ssh key for a remote builder, say), so an unchanged
`nix run .#switchOne.<node>` works from inside; the image's shell sources it
like the secrets env. While the window is open the workspace is as powerful
as the operator — that is the point of the time box. `dev sweep` also
re-mints a narrower certificate whenever a workspace's active principals
change, so an expired `printers` grant stops working within minutes, not at
the certificate's next re-mint.

## Secret grants

Some credentials are neither a token orchard can mint nor something every
workspace should have: an API key for one appliance, an ssh key for a box
that does not trust the CA. `services.orchard.secretGrants.<bundle>` names
a few `op://` references (plus literal values such as a URL) and the
1Password service account token that reads them; `dev grant NAME
secret:<bundle>` reads them on the host and pushes them into the workspace:

```
dev grant iac secret:ha              # /run/user/<uid>/orchard/secret/ha/{env,ssh-key} appear
dev revoke iac secret:ha             # the directory goes
```

`env` holds shell-quoted `KEY=value` lines; each `files` entry is a file next
to it, all mode 0600. A bundle with `maxHours` needs `--for` like the deploy
window, and `dev sweep` removes it when the grant lapses; without one the
grant may stand. The bundle is re-read at every start (the tmpfs is new) and
by `dev secrets push` (after a rotation); the service account token itself
never enters the workspace. A bundle that cannot be read is logged and left
out, and the next sweep tries again.

## Secrets at start

`services.orchard.secrets.env` maps environment variables to `op://`
references. `dev secrets refresh` (a timer, every 6 h by default) reads them
with a read-only 1Password service account into a cache on the host; every
start then pushes the cache into the workspace's `/run/user/<uid>/orchard/env`
(a tmpfs, mode 0600, shell-quoted `KEY=value` lines for the image's shell to
source). Starts cost no 1Password requests, a stopped workspace holds no
secrets, and nothing lands on a volume. `dev secrets push [NAME...]`
re-pushes into running workspaces; `dev secrets ls` shows the cached keys
and the cache age (never values).

## Shared logins volume

`services.orchard.logins.enable` creates one custom volume (`logins`) and
mounts it read-write into every workspace at `~/.orchard/logins`, idmapped
to the workspace user. It is for state all workspaces should share, such as
agents' OAuth login files: symlink `~/.codex/auth.json` and friends into it
from the image, and a refresh or re-login in any workspace is seen by all.
Existing workspaces get it on their next `dev start` (Incus hot-plugs the
disk); `rm`, `fork` and `rebase` never touch it.

## Image contract

Orchard does not build images. Any Incus image works that:

1. runs an sshd on port 22 that accepts the workspace user's key;
2. has the workspace user (default `spott`, uid 1000) with `~/work` present
   or creatable as a mount point;
3. brings up `eth0` with DHCP on the Incus bridge.

The reference image is a NixOS container built in
[spott/iac](https://github.com/spott/iac) (`orchard/image/`).

## Wake on lookup (no jump host)

When the workspaces are real hosts on the LAN (their Incus bridge is on a
VLAN, no NAT) the front door is optional: `services.orchard.wake` runs a
small resolver that the site's DNS forwards the workspace zone to. A lookup
of `foo.orchard.example.com` answers with `foo`'s address and, in the
background, starts `foo` if it is stopped or creates it if it does not
exist. The client's first SYN goes unanswered; the retransmit a second or
two later reaches the container's sshd (create takes a few seconds). So from
anything that can only do plain ssh or mosh, such as Blink on iOS:

```
mosh spott@foo.orchard.example.com      # creates foo if needed, then connects
```

What makes it work: ssh sends no host name, so the name must be recoverable
from the address. Every workspace therefore gets a DHCP reservation from
`services.orchard.addresses` (its eth0 `ipv4.address`; Incus's dnsmasq hands
it out), and the resolver answers it even while the workspace is stopped,
which dnsmasq alone would not. Everything that is not a workspace name
(the zone apex, `_gateway`, reverse entries dnsmasq knows) is forwarded to
dnsmasq. Answers for a known name that have no data (AAAA, ...) are empty
NOERROR, never NXDOMAIN, so a caching resolver cannot poison the A record.

The price of creating on lookup is that a typo creates a workspace. `dev gc`
(daily) removes a lookup-created workspace that nobody has ever logged into
after `untouchedHours` (24), volume to trash as usual. The first login `gc`
sees is recorded as `user.orchard.used`, so a later `rebase` (fresh instance,
empty journal) cannot make a workspace in use look like a typo. Set
`wake.createOnLookup = false` to answer NXDOMAIN for unknown names instead;
then `dev create` (from anywhere: `ssh dev@orchard.example.com dev create
foo`) stays the one explicit step.

## Self-service from inside a workspace

With `services.orchard.self.enable`, `dev` installs into every workspace a
key pair (`~/.orchard/self.key`, public half on the instance's
`user.orchard.selfkey`), the host's pinned key, and a `dev` client in
`~/.local/bin`. The host's sshd accepts those keys for the jump user
(`AuthorizedKeysCommand`) and the front door, told by `ExposeAuthInfo` which
key authenticated, lets such a session act on its own workspace only:

```
dev status            # this workspace
dev rename bar        # stop, rename instance and volume, start again; reconnect as bar
dev stop
dev rm                # volume kept for the grace period as trash-<name>-<stamp>
dev ls                # read-only view of the others
dev token github      # a token limited to this workspace's grants
```

Who a session is comes only from the key sshd reports as having
authenticated (`ExposeAuthInfo`): a key in `authorizedKeys` is the operator,
a workspace's self-service key is that workspace, and anything else is
refused with `access denied`, including a session for which sshd exposed no
auth info at all. The front door never falls back to operator access when it
cannot tell who is talking.

`rename`, `stop` and `rm` end the session they were typed in (the container
stops), so the host runs them detached after acknowledging on stderr. The
client talks to `self.host` (the Incus bridge address), which the containers
reach without crossing the site firewall. A workspace from before this
existed gets its key the next time `dev` starts it.

## Client setup

`~/.ssh/config` on a laptop, or Blink on iOS:

```
Host *.orchard
  ProxyCommand ssh -q dev@orchard.example.com proxy %h
  User spott
  StrictHostKeyChecking accept-new
```

`ssh foo.orchard` then does everything. The name is matched by this stanza,
not resolved by DNS, so no resolver setup is needed on the client.

Operator commands from anywhere:

```
ssh dev@orchard.example.com dev ls --json
ssh dev@orchard.example.com dev rm old-experiment
```

## NixOS module

```nix
{
  inputs.orchard.url = "github:spott/orchard";
  inputs.orchard.inputs.nixpkgs.follows = "nixpkgs";

  # in the host's configuration:
  imports = [ inputs.orchard.nixosModules.default ];
  virtualisation.incus.enable = true;
  services.orchard = {
    enable = true;
    authorizedKeys = [ "ssh-ed25519 AAAA..." ];
    suffixes = [ ".orchard" ".orchard.example.com" ];
    image = "workspace";          # Incus image alias
    pool = "default";
    volumeSize = "50GiB";
    rmGraceDays = 7;
    github = {                    # per-workspace tokens
      enable = true;
      appId = 1234;
      privateKeyFile = "/run/keys/orchard-github-app.pem";
      owner = "spott";
    };
    secrets = {                   # into every workspace's tmpfs at start
      env.CLAUDE_CODE_OAUTH_TOKEN = "op://dev/claude/credential";
      env.OBSIDIAN_MCP_TOKEN = "op://dev/obsidian-mcp/bearer";
      tokenFile = "/run/keys/orchard-op-token";
    };
    logins.enable = true;         # one shared volume for agent logins
    # hooks.onCreate = pkgs.writeShellScript "site-specific" "...";
  };
}
```

All options have defaults; see `nix/module.nix`. The module writes
`/etc/orchard/config.json`; the CLI reads it (override with
`ORCHARD_CONFIG=`).

## Hooks

`hooks.onCreate` is an executable run on the host after a new workspace is
reachable (and after its secrets and clone), with `ORCHARD_NAME`,
`ORCHARD_INSTANCE`, `ORCHARD_IP`, `ORCHARD_PARENT`, `ORCHARD_USER` and
`ORCHARD_EVENT` in its environment and the output going to the caller's
stderr. Anything site-specific that the options above do not cover belongs
there. A non-zero exit is logged, not fatal.

## Development

```
nix develop          # python + pytest + ruff
PYTHONPATH=src pytest
nix build            # also runs the tests
```

Tests use an in-memory fake of the `incus` CLI wrapper, so they need no
Incus. The relay has its own socketpair tests.

## Roadmap

- nightly `incus storage volume export` backups with a restore test
- an MCP server over the same library
- grant requests from inside a workspace, approved from a phone
- per-workspace keys for the MCP servers the image points at (today: shared bearers in `secrets.env`)

## License

MIT.
