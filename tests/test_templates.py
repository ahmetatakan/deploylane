"""Generated CI / sudoers templates and deploy.sh behave as intended."""
from __future__ import annotations

import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import yaml

from deploylane.templates import render_gitlab_ci, render_sudoers

TARGETS = {"prod": {"strategy": "bluegreen"}, "staging": {"strategy": "plain"}}
DEPLOY_SH = Path(__file__).parent.parent / "deploylane" / "scripts" / "deploy.sh"


# ─── .gitlab-ci.yml ───────────────────────────────────────────────────────────

def _ci() -> dict:
    return yaml.safe_load(render_gitlab_ci({"app_name": "gw"}, TARGETS, "plain"))


def test_ci_render_is_deterministic():
    a = render_gitlab_ci({"app_name": "gw"}, TARGETS, "plain")
    assert a == render_gitlab_ci({"app_name": "gw"}, dict(TARGETS), "plain")


def test_ci_each_target_uses_its_own_variables():
    staging = "\n".join(_ci()["deploy_staging"]["before_script"] + _ci()["deploy_staging"]["script"])
    assert "$STAGING_HOST" in staging and "$STAGING_SSH_KEY" in staging and "$STAGING_USER" in staging
    assert "PROD_" not in staging


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs sh")
def test_ci_deploy_script_runs_under_set_u_and_targets_right_host(tmp_path):
    """The ssh line must expand on the runner without unbound variables, and
    leave $DEPLOY_DIR for the server to expand."""
    ssh_line = _ci()["deploy_staging"]["script"][-1]
    script = tmp_path / "run.sh"
    script.write_text(
        "set -eu\n"
        'ssh() { for a in "$@"; do printf "%s\\n" "$a"; done; }\n'
        "STAGING_USER=deploy STAGING_HOST=stg.example STAGING_DEPLOY_DIR=/srv/stg\n"
        "TAG=sha-x REGISTRY_USER=u REGISTRY_PASS=p\n" + ssh_line
    )
    r = subprocess.run(["sh", str(script)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "deploy@stg.example" in r.stdout
    assert "DEPLOY_DIR='/srv/stg'" in r.stdout
    assert 'cd "$DEPLOY_DIR"' in r.stdout


# ─── sudoers ──────────────────────────────────────────────────────────────────

def _sudoers(app: str) -> str:
    return render_sudoers({"deploy_user": "deploy", "app_name": app, "app_alias": app.upper()})


def test_sudoers_aliases_are_unique_per_app():
    assert "NGINX_TEST_GW " in _sudoers("gw")
    assert "{{" not in _sudoers("gw")


def test_sudoers_uses_only_portable_syntax():
    # `Defaults ... !requiretty` is rejected as an unknown setting by newer
    # visudo implementations, and it is already the default everywhere else.
    assert "Defaults" not in _sudoers("gw")


@pytest.mark.skipif(shutil.which("visudo") is None, reason="needs visudo")
def test_two_apps_on_one_server_parse_together(tmp_path):
    f = tmp_path / "sudoers"
    f.write_text(_sudoers("gw") + "\n" + _sudoers("api"))
    r = subprocess.run(["visudo", "-cf", str(f)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


# ─── deploy.sh auto-switch ────────────────────────────────────────────────────

class _OK(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.end_headers()

    def log_message(self, *a):
        pass


def _stub_bin(tmp_path: Path) -> Path:
    """sudo and sleep become no-ops; on macOS make `sed -i` behave like GNU sed."""
    b = tmp_path / "bin"
    b.mkdir()
    stubs = {"sudo": "#!/bin/sh\nexit 0\n", "sleep": "#!/bin/sh\nexit 0\n"}
    if sys.platform == "darwin":
        stubs["sed"] = '#!/bin/sh\nif [ "$1" = "-i" ]; then shift; exec /usr/bin/sed -i \'\' "$@"; fi\nexec /usr/bin/sed "$@"\n'
    for name, body in stubs.items():
        (b / name).write_text(body)
        (b / name).chmod(0o755)
    return b


def _auto_switch(tmp_path: Path, port: int) -> subprocess.CompletedProcess:
    deploy_dir = tmp_path / "app"
    deploy_dir.mkdir()
    (deploy_dir / ".env").write_text(
        f"APP_NAME=gw\nDEPLOY_STRATEGY=bluegreen\nACTIVE_COLOR=blue\nAPP_PORT_BLUE=1\nAPP_PORT_GREEN={port}\n"
    )
    import os
    env = dict(os.environ, PATH=f"{_stub_bin(tmp_path)}:{os.environ['PATH']}")
    return subprocess.run(
        ["bash", str(DEPLOY_SH), "auto-switch", str(deploy_dir)],
        capture_output=True, text=True, env=env, timeout=120,
    )


needs_shell_tools = pytest.mark.skipif(
    shutil.which("bash") is None or not Path("/usr/bin/curl").exists(),
    reason="needs bash and /usr/bin/curl",
)


@needs_shell_tools
def test_auto_switch_keeps_new_color_when_healthy(tmp_path):
    server = HTTPServer(("127.0.0.1", 0), _OK)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        r = _auto_switch(tmp_path, server.server_address[1])
    finally:
        server.shutdown()
    assert r.returncode == 0, r.stdout + r.stderr
    assert "AUTO-SWITCH OK" in r.stdout
    assert "ACTIVE_COLOR=green" in (tmp_path / "app" / ".env").read_text()


@needs_shell_tools
def test_auto_switch_rolls_back_when_unhealthy(tmp_path):
    server = HTTPServer(("127.0.0.1", 0), _OK)   # reserve a port, then close it
    port = server.server_address[1]
    server.server_close()
    r = _auto_switch(tmp_path, port)
    assert r.returncode != 0
    assert "ROLLBACK to blue" in r.stdout
    assert "ACTIVE_COLOR=blue" in (tmp_path / "app" / ".env").read_text()
