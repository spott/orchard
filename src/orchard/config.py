"""Runtime configuration, written by the NixOS module as JSON."""

from __future__ import annotations

import dataclasses
import json
import os
from dataclasses import dataclass, field
from typing import Any

from . import OrchardError

DEFAULT_PATH = "/etc/orchard/config.json"
# Repository permissions for grants that name none: enough to push, open
# pull requests and edit workflows; nothing administrative.
# The one github grant that is not a repository: every repository the App is
# installed on, always read-only. Never merged with other github grants: a
# token has a single permission set, so one write grant beside it would make
# every repository writable.
READ_ALL = "read-all"
READ_ALL_PERMISSIONS = ["contents", "metadata", "pull_requests"]
DEFAULT_PERMISSIONS = {"contents": "write", "pull_requests": "write", "workflows": "write", "metadata": "read"}

ENV_VAR = "ORCHARD_CONFIG"


class ConfigError(OrchardError):
    pass


@dataclass
class Config:
    # The account inside every workspace that ssh lands on; the work volume
    # is mounted at its ~/work and owned by uid/gid.
    user: str = "spott"
    uid: int = 1000
    gid: int = 100
    # Incus side.
    incus: str = "incus"
    pool: str = "default"
    image: str = "workspace"
    profiles: list[str] = field(default_factory=lambda: ["default"])
    volume_size: str = "50GiB"
    # `ssh foo.orchard` -> workspace `foo`. Longest suffix wins.
    suffixes: list[str] = field(default_factory=lambda: [".orchard"])
    fork_limit: int = 5
    rm_grace_days: int = 7
    ssh_wait_seconds: int = 120
    lock_dir: str = "/run/orchard"
    # event name -> executable path; see README "Hooks".
    hooks: dict[str, str] = field(default_factory=dict)
    # Public keys the front door treats as the operator. Anything else that
    # authenticates is a workspace's self-service key or is refused.
    operator_keys: list[str] = field(default_factory=list)
    # Public keys that may run `dev agent` and nothing else (an MCP server).
    gateway_keys: list[str] = field(default_factory=list)
    # `dev agent`: where a one-shot task runs when it names no workspace
    # (empty: it must), how long one may take, how many agents a gateway key
    # may have at work at once (0: any number), and how long answers are kept.
    agents_default_workspace: str = ""
    agents_task_minutes: int = 30
    agents_gateway_limit: int = 5
    agents_keep_days: int = 7
    # Static addresses: every workspace gets a DHCP reservation from this
    # inclusive range (its `ipv4.address` on eth0), so its name has an answer
    # while it is stopped. Empty = dynamic leases only.
    address_start: str = ""
    address_end: str = ""
    # Self-service from inside a workspace (`dev rename|rm|stop` in the
    # container): the host address the container's `dev` client sshes to
    # (the Incus bridge), and the host key it pins. Empty = not installed.
    self_host: str = ""
    self_hostkey_file: str = "/etc/ssh/ssh_host_ed25519_key.pub"
    ssh_keygen: str = "ssh-keygen"
    # ssh user CA (OpenSSH private key on the host): `dev token ssh` signs a
    # short-lived certificate for the principals in a workspace's `ssh`
    # grants and pushes key + certificate into its tmpfs. Empty = off.
    ssh_ca_key_file: str = ""
    ssh_cert_minutes: int = 60
    # What the principals mean, for `dev --help` (principal -> one line).
    # Descriptive only: which principals a host accepts is that host's
    # AuthorizedPrincipalsFile, and `dev grant` takes any name.
    ssh_principals: dict[str, str] = field(default_factory=dict)
    # Kubernetes: `k8s:<role>` grants. A role is a ServiceAccount in a
    # namespace ({"namespace": ..., "serviceAccount": ..., and optionally
    # "description": a line for `dev --help`}); k8s_token_file
    # holds a token that may only create tokens for those accounts, and
    # `dev token k8s <role>` hands a workspace a short-lived one. The
    # workspace's kubeconfig (<secrets_path>/kubeconfig, one context per
    # granted role) calls that as a credential plugin. Empty server = off.
    k8s_server: str = ""
    k8s_ca_file: str = ""
    k8s_token_file: str = ""
    k8s_roles: dict[str, dict[str, str]] = field(default_factory=dict)
    k8s_token_minutes: int = 60
    # Deploy window. While a workspace holds an active `ssh` grant for
    # deploy_principal (which must carry an expiry of at most
    # deploy_max_hours), the host reads deploy_env (env var -> op://
    # reference) with the service account token in deploy_token_file — a
    # second, wider account than the one behind secrets_env — and pushes
    # them, plus that token as OP_SERVICE_ACCOUNT_TOKEN, into
    # <secrets_path>/deploy.env. The file is removed when the grant goes
    # (`dev sweep`, a timer). Empty token file = off.
    deploy_token_file: str = ""
    deploy_env: dict[str, str] = field(default_factory=dict)
    # Files the window carries (an ssh key for a remote builder, say):
    # name -> op:// reference, pushed to <secrets_path>/deploy/<name>, mode 0600.
    deploy_files: dict[str, str] = field(default_factory=dict)
    deploy_principal: str = "deploy"
    deploy_max_hours: int = 4
    # Secret grants: `secret:<name>` hands a workspace a bundle of credentials
    # for as long as it holds the grant. name -> {"description": a line for
    # `dev grants`, "env": {VAR: op:// reference, or a literal value},
    # "files": {file name: op:// reference}, "token_file": the 1Password
    # service account token that reads the references, "max_hours": 0 lets
    # the grant stand, otherwise it needs --for of at most that}. Pushed to
    # <secrets_path>/secret/<name>/ (env + files, 0600) and removed when the
    # grant goes (revoke, or `dev sweep` on expiry). Empty = no such grants.
    secret_grants: dict[str, dict[str, Any]] = field(default_factory=dict)
    # The wake resolver (`orchard-dns`): a lookup of `<name>.<zone>` starts
    # a stopped workspace, or creates a missing one when dns_create is set.
    dns_listen: str = ""
    dns_port: int = 53
    dns_zone: str = ""
    dns_reverse_zone: str = ""
    dns_upstream: str = ""
    dns_upstream_port: int = 53
    dns_ttl: int = 5
    dns_create: bool = True
    # `gc` also removes workspaces that a lookup created (origin "dns") and
    # that nobody has logged into after this many hours: typos.
    untouched_hours: int = 24
    # Host-side state that is not in Incus: minted tokens, cached lists.
    state_dir: str = "/var/lib/orchard"
    # GitHub App: orchard mints per-workspace installation tokens narrowed to
    # the repositories in the workspace's grants. Empty app id = off.
    github_app_id: str = ""
    github_key_file: str = ""
    github_owner: str = ""
    github_api: str = "https://api.github.com"
    # What a grant means when it names no permissions (a `name.repo`
    # create, a bare `dev grant`). Empty = the App's full set.
    github_default_permissions: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_PERMISSIONS))
    # What `github:read-all` may read. Names only: the level is always
    # `read`. The App must hold each of them, or the mint fails.
    github_read_all_permissions: list[str] = field(default_factory=lambda: list(READ_ALL_PERMISSIONS))
    openssl: str = "openssl"
    # Secrets pushed into every workspace's tmpfs at start: environment
    # variable -> `op://` reference, read with the 1Password service account
    # token in secrets_token_file, cached under secrets_cache.
    secrets_env: dict[str, str] = field(default_factory=dict)
    # Files every workspace gets alongside the env: name -> op:// reference,
    # cached under secrets_cache/files and pushed to <secrets_path>/files/<name>.
    secrets_files: dict[str, str] = field(default_factory=dict)
    secrets_token_file: str = ""
    secrets_cache: str = "/run/orchard/secrets"
    op: str = "op"
    # One custom volume attached to every workspace (idmapped, read-write) for
    # state that all of them share, such as agent logins. Empty = off.
    logins_volume: str = ""
    logins_size: str = "1GiB"

    @classmethod
    def load(cls, path: str | None = None) -> "Config":
        path = path or os.environ.get(ENV_VAR, DEFAULT_PATH)
        try:
            with open(path) as f:
                data = json.load(f)
        except FileNotFoundError:
            data = {}
        except (OSError, json.JSONDecodeError) as e:
            raise ConfigError(f"cannot read {path}: {e}") from e
        known = {f.name for f in dataclasses.fields(cls)}
        unknown = sorted(set(data) - known)
        if unknown:
            raise ConfigError(f"{path}: unknown keys {', '.join(unknown)}")
        return cls(**data)

    def work_path(self) -> str:
        return f"/home/{self.user}/work"

    def secrets_path(self) -> str:
        """Where the secrets land inside a workspace: the user's runtime tmpfs."""
        return f"/run/user/{self.uid}/orchard"

    def logins_path(self) -> str:
        return f"/home/{self.user}/.orchard/logins"

    def github_enabled(self) -> bool:
        return bool(self.github_app_id and self.github_key_file and self.github_owner)

    def ssh_ca_enabled(self) -> bool:
        return bool(self.ssh_ca_key_file)

    def k8s_enabled(self) -> bool:
        return bool(self.k8s_server and self.k8s_ca_file and self.k8s_token_file)

    def kubeconfig_path(self) -> str:
        return f"{self.secrets_path()}/kubeconfig"

    def client_path(self) -> str:
        """The self-service `dev` client inside a workspace."""
        return f"/home/{self.user}/.local/bin/dev"

    def deploy_enabled(self) -> bool:
        return bool(self.ssh_ca_key_file and self.deploy_token_file)

    def secrets_files_path(self) -> str:
        return f"{self.secrets_path()}/files"

    def deploy_files_path(self) -> str:
        return f"{self.secrets_path()}/deploy"

    def secret_grants_path(self) -> str:
        return f"{self.secrets_path()}/secret"

    def secret_grant_path(self, name: str) -> str:
        """Where `secret:<name>` lands: its env file and its files."""
        return f"{self.secret_grants_path()}/{name}"

    def ssh_cert_dir(self) -> str:
        """Where a workspace's ssh certificate lands: next to the secrets env."""
        return f"{self.secrets_path()}/ssh"
