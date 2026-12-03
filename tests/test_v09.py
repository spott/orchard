"""0.9: `secret:<bundle>` grants push a credential bundle into the workspace's
tmpfs while the grant is active, and take it away when the grant goes."""

import stat
from datetime import timedelta

import pytest

from orchard import OrchardError
from orchard.cli import grants_help
from orchard.workspace import KEY, Manager

from .conftest import FROZEN

DIR = "/run/user/1000/orchard/secret/ha"


@pytest.fixture
def sec_cfg(cfg, tmp_path):
    tok = tmp_path / "token"
    tok.write_text("TOKEN\n")
    op = tmp_path / "op"
    op.write_text(
        '#!/bin/sh\n'
        '[ "$OP_SERVICE_ACCOUNT_TOKEN" = TOKEN ] || { echo "wrong account" >&2; exit 1; }\n'
        'case "$*" in *ha-token*) printf tok-secret ;; *ha-key*) printf "PRIVATE KEY\\n" ;; *) echo "no such item" >&2; exit 1 ;; esac\n'
    )
    op.chmod(op.stat().st_mode | stat.S_IEXEC)
    cfg.op = str(op)
    cfg.secret_grants = {
        "ha": {
            "description": "Home Assistant",
            "env": {"HA_TOKEN": "op://homelab/ha-token/password", "HA_URL": "http://10.42.1.188:8123"},
            "files": {"ssh-key": "op://homelab/ha-key/private key"},
            "token_file": str(tok),
            "max_hours": 0,
        },
        "brief": {"env": {"X": "op://homelab/ha-token/password"}, "token_file": str(tok), "max_hours": 2},
    }
    return cfg


@pytest.fixture
def clock():
    return {"now": FROZEN}


@pytest.fixture
def smgr(sec_cfg, inc, logs, clock) -> Manager:
    return Manager(sec_cfg, inc, log=logs.append, probe=lambda ip, port: True, sleep=lambda s: None, now=lambda: clock["now"])


def _rm_calls(inc):
    return [c[2] for c in inc.calls if c[0] == "exec" and c[2][0] == "rm"]


def test_grant_pushes_the_bundle_and_revoke_removes_it(smgr, inc):
    smgr.create("iac")
    inc.calls.clear()
    ws = smgr.grant("iac", "secret", "ha")
    files = inc.files["iac"]
    assert "HA_TOKEN=tok-secret\n" in files[f"{DIR}/env"]
    assert "HA_URL=http://10.42.1.188:8123\n" in files[f"{DIR}/env"], "literal values pass through"
    assert files[f"{DIR}/ssh-key"] == "PRIVATE KEY\n"
    pushes = {c[2]: (c[3], c[4], c[5]) for c in inc.calls if c[0] == "file_push"}
    assert pushes[f"{DIR}/env"] == pushes[f"{DIR}/ssh-key"] == (1000, 100, "0600")
    assert "TOKEN" not in files[f"{DIR}/env"].replace("HA_TOKEN", ""), "the service account token never lands"
    assert ws.secret_grants == "ha"

    inc.calls.clear()
    ws = smgr.revoke("iac", "secret", "ha")
    assert ("rm", "-rf", DIR) in _rm_calls(inc)
    assert ws.secret_grants is None and ws.grants == []


def test_unknown_bundle_and_time_box(smgr):
    smgr.create("iac")
    with pytest.raises(OrchardError, match="no secret grant 'nope'"):
        smgr.grant("iac", "secret", "nope")
    with pytest.raises(OrchardError, match="needs --for"):
        smgr.grant("iac", "secret", "brief")
    with pytest.raises(OrchardError, match="at most 2h"):
        smgr.grant("iac", "secret", "brief", expires=(FROZEN + timedelta(hours=3)).isoformat())
    smgr.grant("iac", "secret", "brief", expires=(FROZEN + timedelta(hours=1)).isoformat())
    smgr.grant("iac", "secret", "ha")  # standing is fine for ha


def test_sweep_removes_an_expired_bundle_and_keeps_the_rest(smgr, inc, clock):
    smgr.create("iac")
    smgr.grant("iac", "secret", "ha")
    smgr.grant("iac", "secret", "brief", expires=(FROZEN + timedelta(hours=1)).isoformat())
    assert smgr.require("iac").secret_grants == "brief,ha"
    assert smgr.sweep() == []
    clock["now"] = FROZEN + timedelta(hours=1, minutes=1)
    inc.calls.clear()
    assert smgr.sweep() == ["iac"]
    assert ("rm", "-rf", "/run/user/1000/orchard/secret/brief") in _rm_calls(inc)
    assert ("rm", "-rf", DIR) not in _rm_calls(inc)
    assert smgr.require("iac").secret_grants == "ha"


def test_bundle_is_repushed_at_start(smgr, inc):
    smgr.create("iac")
    smgr.grant("iac", "secret", "ha")
    smgr.stop("iac")
    inc.files["iac"].clear()  # the tmpfs is gone with the stop
    smgr.start("iac")
    assert inc.files["iac"][f"{DIR}/ssh-key"] == "PRIVATE KEY\n"
    assert smgr.require("iac").secret_grants == "ha"


def test_unreadable_bundle_is_left_out_and_retried_by_sweep(smgr, sec_cfg, inc, logs):
    smgr.create("iac")
    sec_cfg.secret_grants["ha"]["files"] = {"ssh-key": "op://homelab/missing/field"}
    smgr.grant("iac", "secret", "ha")
    assert any("secret:ha not pushed into iac" in m for m in logs)
    assert f"{DIR}/env" not in inc.files.get("iac", {}), "nothing pushed when one reference fails"
    assert smgr.require("iac").secret_grants is None
    sec_cfg.secret_grants["ha"]["files"] = {"ssh-key": "op://homelab/ha-key/private key"}
    assert smgr.sweep() == ["iac"]
    assert smgr.require("iac").secret_grants == "ha"


def test_bad_file_name_is_refused(smgr, sec_cfg, logs):
    smgr.create("iac")
    sec_cfg.secret_grants["ha"]["files"] = {"env": "op://homelab/ha-key/private key"}
    smgr.grant("iac", "secret", "ha")
    assert any("file name 'env' is not allowed" in m for m in logs)


def test_a_bundle_dropped_from_the_catalog_is_removed(smgr, sec_cfg, inc):
    smgr.create("iac")
    smgr.grant("iac", "secret", "ha")
    del sec_cfg.secret_grants["ha"]
    inc.calls.clear()
    assert smgr.sweep() == ["iac"]
    assert ("rm", "-rf", DIR) in _rm_calls(inc)
    assert smgr.require("iac").secret_grants is None


def test_catalog_lists_bundles(sec_cfg):
    text = grants_help(sec_cfg, "iac")
    assert "secret:ha" in text and "HA_TOKEN, HA_URL, ssh-key" in text
    assert "secret:brief" in text and "needs --for, at most 2h" in text


def test_kind_prefix_parses(smgr):
    from orchard.cli import main  # noqa: F401  (import check only)
    from orchard.cli import _kind_value
    import argparse

    assert _kind_value(argparse.Namespace(kind="github", value="secret:ha")) == ("secret", "ha")


def test_no_catalog_changes_nothing(mgr, inc):
    mgr.create("iac")
    assert mgr.require("iac").secret_grants is None
    assert not any(KEY + "secret-grants" in (c[2] if c[0] == "config_set" else {}) for c in inc.calls)
