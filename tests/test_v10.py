"""0.10: `github:read-all`, every repository and never a write."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from orchard import OrchardError
from orchard.cli import grants_help
from orchard.github import GitHubError
from orchard.workspace import KEY

from .conftest import FROZEN
from .test_v04 import gh, gh_cfg, gmgr  # noqa: F401

READ = {"contents": "read", "pull_requests": "read", "metadata": "read"}


def _mints(gh):  # noqa: F811
    return [r[3] for r in gh.requests if "access_tokens" in r[1]]


def _grants(ws):
    return [(g["kind"], g["value"]) for g in ws.grants]


def test_read_all_replaces_the_write_grant_and_reads_everything(gmgr, gh):  # noqa: F811
    gmgr.create("lab.iac")
    assert gmgr.token("lab.iac")["permissions"]["contents"] == "write"
    ws = gmgr.grant("lab.iac", "github", "read-all")
    assert _grants(ws) == [("github", "read-all")] and ws.repos() == []
    assert "token ghs_2_iac" in gh.revoked  # the write token is dead now, not in an hour
    tok = gmgr.token("lab.iac")
    assert _mints(gh)[-1] == {"permissions": READ}  # no repository list: all of them
    assert tok["repositories"] == ["spott/iac", "spott/mcps", "spott/orchard"]
    assert set(tok["permissions"].values()) == {"read"}
    n = gh.minted
    assert gmgr.token("lab.iac")["token"] == tok["token"] and gh.minted == n


def test_read_all_refuses_company_until_revoked(gmgr):  # noqa: F811
    gmgr.create("foo")
    gmgr.grant("foo", "github", "read-all")
    for perms in (None, {"contents": "read"}):
        with pytest.raises(OrchardError, match="cannot be combined"):
            gmgr.grant("foo", "github", "iac", permissions=perms)
    gmgr.grant("foo", "github", "read-all")  # again: no error, no duplicate
    assert _grants(gmgr.require("foo")) == [("github", "read-all")]
    gmgr.revoke("foo", "github", "read-all")
    assert _grants(gmgr.grant("foo", "github", "iac")) == [("github", "spott/iac")]


def test_read_all_takes_no_permissions(gmgr):  # noqa: F811
    gmgr.create("foo")
    with pytest.raises(OrchardError, match="always read-only"):
        gmgr.grant("foo", "github", "read-all", permissions={"contents": "write"})


def test_read_all_leaves_other_kinds_alone(gmgr, inc):  # noqa: F811
    gmgr.create("foo")
    other = {"kind": "ssh", "value": "ro", "permissions": None, "expires": None, "by": "t", "at": "x"}
    inc.inst["foo"]["config"][KEY + "grants"] = json.dumps([other])
    assert _grants(gmgr.grant("foo", "github", "read-all")) == [("ssh", "ro"), ("github", "read-all")]


def test_an_expired_read_all_gives_nothing_and_blocks_nothing(gmgr, inc):  # noqa: F811
    gmgr.create("foo")
    gmgr.grant("foo", "github", "read-all", expires=(FROZEN - timedelta(hours=1)).isoformat())
    with pytest.raises(OrchardError, match="no active github grants"):
        gmgr.token("foo")
    assert _grants(gmgr.grant("foo", "github", "iac")) == [("github", "spott/iac")]


def test_a_hand_written_mix_still_mints_read_only(gmgr, gh, inc):  # noqa: F811
    gmgr.create("lab.iac")
    raw = json.loads(inc.inst["lab--iac"]["config"][KEY + "grants"])
    raw.append({**raw[0], "value": "read-all"})
    inc.inst["lab--iac"]["config"][KEY + "grants"] = json.dumps(raw)
    gmgr.token("lab.iac")
    assert _mints(gh)[-1] == {"permissions": READ}


def test_readable_things_are_configurable_the_level_is_not(gmgr, gh):  # noqa: F811
    gmgr.cfg.github_read_all_permissions = ["contents", "metadata", "issues", "actions"]
    gmgr.create("foo")
    gmgr.grant("foo", "github", "read-all")
    gmgr.token("foo")
    assert _mints(gh)[-1] == {"permissions": dict.fromkeys(["contents", "metadata", "issues", "actions"], "read")}
    # Naming nothing must not turn into the App's full set.
    gmgr.cfg.github_read_all_permissions = []
    with pytest.raises(GitHubError, match="must name its permissions"):
        gmgr.token("foo")


def test_catalog_names_read_all(gmgr):  # noqa: F811
    assert "github:read-all" in grants_help(gmgr.cfg) and "github:read-all" in grants_help(None)
