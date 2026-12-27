from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import typer

from ..deployspec import load_deployspec
from ..deploylog import read_log, append_log, make_entry
from ..remote import copy_file, RemoteError, ssh_run_interactive, read_remote_file, remote_file_exists, ssh_capture
from ..workspace import load_workspace, project_deploy_yml
from ._utils import _err
from .workspace._utils import _resolve_ws
from ..deploystate import read_state, write_state
from ..bundle import BundleFile, build_bundle, classify, sha256_text, CONFLICT, UNCHANGED, UPDATE
from ..revisions import RevisionError, get_revision, list_revisions, restore_revision, save_revision

deploy_app = typer.Typer(no_args_is_help=True, help="Deploy workspace projects.")


def _load_project(name: str, ws_path: Path):
    ws = load_workspace(ws_path)
    project = next((p for p in ws.projects if p.name == name), None)
    if not project:
        _err(f"Project '{name}' not found in workspace. Use 'dlane list' to see projects.")
    return project



def _resolve_target(name: str, target: Optional[str], ws_path: Path) -> str:
    """Return target: explicit value or default_target from deploy.yml."""
    if target:
        return target
    import yaml as _yaml
    project = _load_project(name, ws_path)
    deploy_yml = project_deploy_yml(project, ws_path.parent)
    if not deploy_yml.exists():
        _err(f"deploy.yml not found: {deploy_yml}\nRun: dlane scaffold {name}")
    try:
        raw = _yaml.safe_load(deploy_yml.read_text(encoding="utf-8")) or {}
    except Exception as e:
        _err(f"Invalid deploy.yml: {e}")
    resolved = str(raw.get("default_target") or "").strip()
    if not resolved:
        targets = list((raw.get("targets") or {}).keys())
        resolved = targets[0] if targets else ""
    if not resolved:
        _err(f"No default_target in deploy.yml. Use --target <target>.")
    return resolved



def _parse_env(path: Path) -> Dict[str, str]:
    """Parse KEY=VALUE env file into a dict, skipping comments and empty lines."""
    result: Dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            k, _, v = line.partition("=")
            result[k.strip()] = v
    return result


def _merged_env_file(base_env: Path, local_env: Path) -> Path:
    """Merge base + local env files, return path to a temp file with merged content."""
    merged = _parse_env(base_env)
    if local_env.exists():
        merged.update(_parse_env(local_env))
    fd, tmp_name = tempfile.mkstemp(suffix=".env")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(f"{k}={v}" for k, v in sorted(merged.items())) + "\n")
    except Exception:
        os.unlink(tmp_name)
        raise
    return Path(tmp_name)


def _fetch_remote_compose(dest: str, remote_dir: str, compose_file: str = "docker-compose.yml") -> Optional[str]:
    """Fetch remote compose file. Returns None if not present."""
    try:
        return read_remote_file(dest, f"{remote_dir}/{compose_file}")
    except RemoteError:
        return None


def _compose_diff(remote_content: str, local_content: str, compose_file: str = "docker-compose.yml") -> List[str]:
    import difflib
    return list(difflib.unified_diff(
        remote_content.splitlines(keepends=True),
        local_content.splitlines(keepends=True),
        fromfile=f"server:{compose_file}",
        tofile=f"local:{compose_file}",
    ))


def _print_diff(lines: List[str]) -> None:
    for line in lines:
        if line.startswith("+") and not line.startswith("+++"):
            typer.secho(line, fg=typer.colors.GREEN, nl=False)
        elif line.startswith("-") and not line.startswith("---"):
            typer.secho(line, fg=typer.colors.RED, nl=False)
        else:
            typer.echo(line, nl=False)


def _diff_project(ws_path: Path, name: str, target: str) -> bool:
    """Compare local deploy files with server state. Returns True if any differences found."""
    import difflib

    ws_dir = ws_path.parent
    ws = load_workspace(ws_path)
    project = next((p for p in ws.projects if p.name == name), None)
    if not project:
        _err(f"Project '{name}' not found in workspace.")

    deploy_yml = project_deploy_yml(project, ws_dir)
    if not deploy_yml.exists():
        _err(f"deploy.yml not found. Run: dlane scaffold {name}")

    try:
        spec = load_deployspec(deploy_yml)
    except Exception as e:
        _err(f"Invalid deploy.yml: {e}")

    if target not in spec.targets:
        _err(f"Unknown target '{target}'. Available: {', '.join(sorted(spec.targets.keys()))}")

    t = spec.targets[target]
    if not t.host:
        _err(f"deploy.yml target '{target}': 'host' is empty.")

    strategy = (getattr(t, "strategy", "plain") or "plain").strip()
    compose_file = t.compose_file
    deploy_script = t.deploy_script
    dest = f"{t.user}@{t.host}"
    remote_dir = t.deploy_dir
    base = ws_dir / project.path / ".deploylane"

    typer.secho(f"  {dest}:{remote_dir}", fg=typer.colors.CYAN)
    typer.echo("")

    any_diff = False

    # compose file
    compose_src = base / "compose" / f"{strategy}.yml"
    if not compose_src.exists():
        compose_src = base / "compose" / "plain.yml"

    if compose_src.exists():
        remote_compose = _fetch_remote_compose(dest, remote_dir, compose_file)
        if remote_compose is None:
            typer.secho(f"  {compose_file:<20}— not on server yet (will be created on push)", fg=typer.colors.YELLOW)
            any_diff = True
        else:
            local_compose = compose_src.read_text(encoding="utf-8")
            if remote_compose.strip() == local_compose.strip():
                typer.secho(f"  {compose_file:<20}✓ identical", fg=typer.colors.GREEN)
            else:
                typer.secho(f"  {compose_file:<20}✗ differs:", fg=typer.colors.RED)
                diff = list(difflib.unified_diff(
                    remote_compose.splitlines(keepends=True),
                    local_compose.splitlines(keepends=True),
                    fromfile=f"server:{compose_file}",
                    tofile=f"local:{compose_file}",
                ))
                _print_diff(diff)
                any_diff = True

    # deploy script
    script_src = base / "scripts" / "deploy.sh"
    if script_src.exists():
        try:
            remote_sh = read_remote_file(dest, f"{remote_dir}/{deploy_script}")
            local_sh = script_src.read_text(encoding="utf-8")
            if remote_sh.strip() == local_sh.strip():
                typer.secho(f"  {deploy_script:<20}✓ identical", fg=typer.colors.GREEN)
            else:
                typer.secho(f"  {deploy_script:<20}✗ differs:", fg=typer.colors.RED)
                diff = list(difflib.unified_diff(
                    remote_sh.splitlines(keepends=True),
                    local_sh.splitlines(keepends=True),
                    fromfile=f"server:{deploy_script}",
                    tofile=f"local:{deploy_script}",
                ))
                _print_diff(diff)
                any_diff = True
        except RemoteError:
            typer.secho(f"  {deploy_script:<20}— not on server yet (will be created on push)", fg=typer.colors.YELLOW)
            any_diff = True

    # .env
    if remote_file_exists(dest, f"{remote_dir}/.env"):
        typer.secho(f"  {'env':<20}✓ exists on server (never overwritten by push)", fg=typer.colors.GREEN)
    else:
        typer.secho(f"  {'env':<20}— not on server yet (will be created on first push)", fg=typer.colors.YELLOW)
        any_diff = True

    return any_diff


def _changes_key(bundle_file: BundleFile) -> str:
    """Stable key for the history log: 'compose' or 'deploy_sh'."""
    return "compose" if bundle_file.source.startswith("compose/") else "deploy_sh"


def _remote_hash(dest: str, remote_path: str) -> Tuple[Optional[str], Optional[str]]:
    """Return (content, sha256) of a remote file, or (None, None) if absent."""
    try:
        content = read_remote_file(dest, remote_path)
    except RemoteError:
        return None, None
    return content, sha256_text(content)


def _push_project(
    ws_path: Path,
    name: str,
    target: str,
    yes: bool,
    force: bool = False,
) -> Tuple[bool, str, Dict]:
    """Push .env + compose + deploy.sh to server. Returns (ok, error, changes).

    The push is planned completely before anything is written:

      1. Build the bundle (pure function of local files) → revision id.
      2. Classify every file three ways: local vs server vs last synced state.
      3. Any conflict aborts the push with nothing written.
      4. Write files; any failure is an error and leaves the state untouched.
      5. Record the revision and the new server state.
    """
    ws_dir = ws_path.parent
    changes: Dict[str, str] = {}

    try:
        ws = load_workspace(ws_path)
        project = next((p for p in ws.projects if p.name == name), None)
        if not project:
            return False, f"Project '{name}' not found in workspace.", changes

        deploy_yml = project_deploy_yml(project, ws_dir)
        if not deploy_yml.exists():
            return False, f"deploy.yml not found: {deploy_yml}\nRun: dlane sync {name}", changes

        try:
            spec = load_deployspec(deploy_yml)
        except Exception as e:
            return False, f"Invalid deploy.yml: {e}", changes

        if target not in spec.targets:
            return False, f"Unknown target '{target}'. Available: {', '.join(sorted(spec.targets.keys()))}", changes

        t = spec.targets[target]
        strategy = (t.strategy or "plain").strip() or "plain"
        dest = f"{t.user}@{t.host}"
        remote_dir = t.deploy_dir
        base = ws_dir / project.path / ".deploylane"

        typer.echo(f"  {'(dry run) ' if not yes else ''}{dest}:{remote_dir}")

        env_src = base / "env" / f"{target}.env"
        local_env = base / "env" / f"{target}.local.env"
        if not env_src.exists():
            return False, f".env template not found: {env_src}\nRun: dlane sync {name}", changes

        # ── 1. Bundle ─────────────────────────────────────────────────────────
        bundle = build_bundle(base, t)
        revision = bundle.revision
        changes["revision"] = revision[:12]
        typer.echo(f"  revision {revision[:12]}")

        # ── 2. Plan: three-way classification, nothing is written yet ─────────
        state = read_state(base, target) or {}
        base_hashes: Dict[str, str] = state.get("files") or {}
        plan: List[Tuple[BundleFile, str]] = []
        conflicts: List[BundleFile] = []

        for f in bundle.files:
            if force:
                plan.append((f, UPDATE))
                continue
            remote_content, remote_sha = _remote_hash(dest, f"{remote_dir}/{f.name}")
            action = classify(f.sha256, remote_sha, base_hashes.get(f.name))
            plan.append((f, action))
            if action == CONFLICT:
                conflicts.append(f)
                typer.secho(f"  ✗ {f.name}: server changed since the last sync", fg=typer.colors.RED)
                _print_diff(_compose_diff(remote_content or "", f.text, f.name))

        # ── 3. Conflicts abort before any write ───────────────────────────────
        if conflicts:
            names = ", ".join(f.name for f in conflicts)
            return False, (
                f"Server has changes that are not in your last sync: {names}\n"
                f"  → dlane deploy pull {name}   (take the server version)\n"
                f"  → dlane deploy push {name} --force   (overwrite the server)"
            ), changes

        # ── 4. Apply ──────────────────────────────────────────────────────────
        if remote_file_exists(dest, f"{remote_dir}/.env"):
            typer.secho("  .env already exists on server — skipped (pull to inspect)", fg=typer.colors.YELLOW)
            changes["env"] = "skipped"
        else:
            tmp_env = None
            try:
                if local_env.exists():
                    tmp_env = _merged_env_file(env_src, local_env)
                    push_src = tmp_env
                    typer.echo(f"  .deploylane/env/{target}.env + {target}.local.env → {remote_dir}/.env")
                else:
                    push_src = env_src
                    typer.echo(f"  .deploylane/env/{target}.env → {remote_dir}/.env")
                copy_file(push_src, dest, f"{remote_dir}/.env", dry_run=(not yes))
                changes["env"] = "pushed"
            except Exception as e:
                return False, f"Push .env failed: {e}", changes
            finally:
                if tmp_env and tmp_env.exists():
                    tmp_env.unlink()

        for f, action in plan:
            key = _changes_key(f)
            if action == UNCHANGED:
                typer.secho(f"  {f.name}: unchanged", fg=typer.colors.GREEN)
                changes[key] = "unchanged"
                continue
            try:
                copy_file(base / f.source, dest, f"{remote_dir}/{f.name}", dry_run=(not yes))
            except Exception as e:
                changes[key] = "failed"
                return False, f"Push {f.name} failed: {e}", changes
            typer.echo(f"  .deploylane/{f.source} → {remote_dir}/{f.name}  ({action})")
            changes[key] = "pushed"

    except Exception as e:
        return False, str(e), changes

    # ── 5. Record revision + server state (real pushes only) ──────────────────
    if yes:
        save_revision(base, bundle)
        write_state(
            base, target, t.host, bundle.hashes(),
            strategy=strategy,
            compose_file=t.compose_file,
            deploy_script=t.deploy_script,
            direction="push",
            revision=revision,
        )

    return True, "", changes


# ─── Commands ─────────────────────────────────────────────────────────────────



def _pull_file(dest: str, remote_path: str, local_path: Path, label: str, yes: bool = False) -> bool:
    """Pull a single file from server. Shows diff and asks confirmation if different.

    Returns True if the file was written (created or updated), False otherwise.
    """
    import difflib
    try:
        remote_content = read_remote_file(dest, remote_path)
    except RemoteError:
        typer.secho(f"    {label}: not found on server — skipped", fg=typer.colors.YELLOW)
        return False

    if not local_path.exists():
        local_path.parent.mkdir(parents=True, exist_ok=True)
        local_path.write_text(remote_content, encoding="utf-8")
        typer.secho(f"    {label}: created", fg=typer.colors.GREEN)
        return True

    local_content = local_path.read_text(encoding="utf-8")
    if remote_content.strip() == local_content.strip():
        typer.secho(f"    {label}: up to date", fg=typer.colors.GREEN)
        return False

    # unified_diff(local, remote): - = removed from local, + = added to local
    diff = list(difflib.unified_diff(
        local_content.splitlines(keepends=True),
        remote_content.splitlines(keepends=True),
        fromfile=f"local:{label}",
        tofile=f"server:{label}",
    ))
    typer.secho(f"    {label}: changes that would be applied to local:", fg=typer.colors.YELLOW)
    for line in diff:
        if line.startswith("+"):
            typer.secho(line, fg=typer.colors.GREEN, nl=False)
        elif line.startswith("-"):
            typer.secho(line, fg=typer.colors.RED, nl=False)
        else:
            typer.echo(line, nl=False)
    typer.echo("")

    if not yes and not typer.confirm(f"    Overwrite local {label} with server version?", default=True):
        typer.secho(f"    {label}: skipped", fg=typer.colors.YELLOW)
        return False

    local_path.write_text(remote_content, encoding="utf-8")
    typer.secho(f"    {label}: updated", fg=typer.colors.GREEN)
    return True


_COMPOSE_PULL_CANDIDATES = [
    "docker-compose.bluegreen.yml",
    "docker-compose.bluegreen.yaml",
    "docker-compose.yml",
    "docker-compose.yaml",
    "docker-compose.prod.yml",
    "compose.yml",
    "compose.yaml",
    "docker-compose.plain.yml",
    "docker-compose.plain.yaml",
]


def _ssh_run_capture(dest: str, cmd: str, timeout: int = 10) -> str:
    """Run SSH command, return stdout. Returns empty string on any error."""
    import subprocess as _sp
    r = _sp.run(
        ["ssh", "-o", "ConnectTimeout=5", "-o", "BatchMode=yes", dest, cmd],
        capture_output=True, text=True, timeout=timeout,
    )
    return r.stdout.strip() if r.returncode == 0 else ""


def _discover_remote_compose(
    dest: str,
    remote_dir: str,
    configured: str,
    server_strategy: str = "",
) -> Optional[str]:
    """Return the compose filename that is actually in use on the server.

    Discovery order:
    1. docker compose ls — finds the live compose config file for the project
    2. File existence probing — bluegreen-specific names first when strategy=bluegreen
       and the configured name looks like a plain file (has 'plain' in its name)
    """
    import subprocess as _sp
    import json as _json
    import os as _os

    project_name = remote_dir.rstrip("/").rsplit("/", 1)[-1]
    ls_out = _ssh_run_capture(dest, "docker compose ls --format json 2>/dev/null || true", timeout=15)
    if ls_out:
        try:
            for proj in _json.loads(ls_out):
                if proj.get("Name") == project_name:
                    for cf in str(proj.get("ConfigFiles") or "").split(","):
                        cf = cf.strip()
                        if cf.startswith(remote_dir):
                            return _os.path.basename(cf)
        except Exception:
            pass

    skip_configured = server_strategy == "bluegreen" and "plain" in configured.lower()
    if skip_configured:
        candidates = [c for c in _COMPOSE_PULL_CANDIDATES if c != configured] + [configured]
    else:
        candidates = [configured] + [c for c in _COMPOSE_PULL_CANDIDATES if c != configured]

    for candidate in candidates:
        r = _sp.run(
            ["ssh", "-o", "ConnectTimeout=5", "-o", "BatchMode=yes",
             dest, f"test -f '{remote_dir}/{candidate}' && echo yes || echo no"],
            capture_output=True, text=True, timeout=10,
        )
        if r.returncode == 0 and r.stdout.strip() == "yes":
            return candidate
    return None


def _pull_target(
    name: str,
    t_name: str,
    t_raw: dict,
    strategy_top: str,
    base: Path,
    app_name: str,
    yes: bool = False,
) -> Optional[Tuple[str, str]]:
    """Pull compose and .env from a single target's server.

    Returns (actual_strategy, actual_compose_file) so callers can reconcile
    deploy.yml when the server state differs from local config.

    deploy.sh is intentionally NOT pulled — it is managed by 'dlane sync'.
    """
    host = str(t_raw.get("host") or "").strip()
    user = str(t_raw.get("user") or "deploy").strip()
    remote_dir = str(t_raw.get("deploy_dir") or "").strip()
    strategy = str(t_raw.get("strategy") or strategy_top).strip()
    compose_file = str(t_raw.get("compose_file") or "docker-compose.yml").strip() or "docker-compose.yml"
    deploy_script = str(t_raw.get("deploy_script") or "deploy.sh").strip() or "deploy.sh"

    if not host or not remote_dir:
        typer.secho(f"  [{t_name}] Skipped — missing host or deploy_dir", fg=typer.colors.YELLOW)
        return None

    dest = f"{user}@{host}"
    typer.secho(f"  [{t_name}] Pulling from {dest}:{remote_dir}", fg=typer.colors.CYAN)

    # Pull .env first so we can read DEPLOY_STRATEGY before pulling compose
    env_local = base / "env" / f"{t_name}.env"
    _pull_file(dest, f"{remote_dir}/.env", env_local, f"{t_name}.env", yes=yes)

    # Read DEPLOY_STRATEGY from pulled .env
    server_strategy = strategy
    if env_local.exists():
        for line in env_local.read_text(encoding="utf-8").splitlines():
            if line.startswith("DEPLOY_STRATEGY="):
                val = line.partition("=")[2].strip()
                if val:
                    server_strategy = val
                break

    if server_strategy != strategy:
        typer.secho(
            f"  [{t_name}] ⚠  server DEPLOY_STRATEGY={server_strategy} "
            f"(deploy.yml says {strategy}) — using server value",
            fg=typer.colors.YELLOW,
        )
        strategy = server_strategy

    # Discover actual compose file on server using server strategy for smart ordering
    actual_compose = _discover_remote_compose(dest, remote_dir, compose_file, server_strategy=strategy)
    if actual_compose is None:
        typer.secho(f"  [{t_name}] ⚠  compose file not found on server — skipping", fg=typer.colors.YELLOW)
        actual_compose = compose_file
    elif actual_compose != compose_file:
        typer.secho(f"  [{t_name}] ⚠  found '{actual_compose}' on server (deploy.yml says '{compose_file}')", fg=typer.colors.YELLOW)

    compose_local = base / "compose" / f"{strategy}.yml"
    _pull_file(dest, f"{remote_dir}/{actual_compose}", compose_local, actual_compose, yes=yes)

    # nginx + sudoers (bluegreen only) — files live in system dirs after install
    if strategy == "bluegreen":
        nginx_pulls = [
            (f"{app_name}-upstream-blue.conf",  "/etc/nginx/snippets"),
            (f"{app_name}-upstream-green.conf", "/etc/nginx/snippets"),
            (f"00-{app_name}-upstream.conf",    "/etc/nginx/sites-available"),
        ]
        for fname, nginx_dir in nginx_pulls:
            _pull_file(dest, f"{nginx_dir}/{fname}", base / "nginx" / fname, f"nginx/{fname}", yes=yes)

        # sudoers requires root to read — cannot pull via SSH as deploy user

    # Capture relevant server env keys (no secrets — DB creds excluded)
    _ENV_STATE_KEYS = {"DEPLOY_STRATEGY", "ACTIVE_COLOR", "APP_NAME", "PLAIN_PORT", "APP_PORT_BLUE", "APP_PORT_GREEN"}
    server_env: Dict[str, str] = {}
    tag_prefix = app_name.upper().replace("-", "_") + "_TAG"
    if env_local.exists():
        for line in env_local.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.startswith("#"):
                k, _, v = line.partition("=")
                k = k.strip()
                if k in _ENV_STATE_KEYS or k.startswith(tag_prefix):
                    server_env[k] = v.strip()

    # Record what is on the server right now (not the local files): this is the
    # base that the next push compares the server against.
    hashes: Dict[str, Optional[str]] = {
        fname: _remote_hash(dest, f"{remote_dir}/{fname}")[1]
        for fname in (actual_compose, deploy_script)
    }
    write_state(
        base, t_name, host, hashes,
        strategy=strategy,
        compose_file=actual_compose,
        deploy_script=deploy_script,
        server_env=server_env or None,
        direction="pull",
    )
    typer.secho(f"  [{t_name}] ✓  State saved", fg=typer.colors.CYAN)

    return strategy, actual_compose


@deploy_app.command("diff")
def deploy_diff(
    ctx: typer.Context,
    name: Optional[str] = typer.Argument(None, help="Project alias"),
    target: Optional[str] = typer.Option(None, "--target", help="Deploy target name"),
    file: Optional[Path] = typer.Option(None, "--file", help="workspace.yml path"),
) -> None:
    """Show what would change on the server without pushing anything."""
    if not name:
        typer.echo(ctx.get_help())
        raise typer.Exit(0)

    ws_path = _resolve_ws(file)
    resolved_target = _resolve_target(name, target, ws_path)

    typer.secho(f"▶ DEPLOY DIFF [{name}]  target={resolved_target}", fg=typer.colors.CYAN, bold=True)
    typer.echo("")

    any_diff = _diff_project(ws_path, name, resolved_target)

    typer.echo("")
    if any_diff:
        typer.secho("  → Run 'dlane deploy push' to apply changes.", fg=typer.colors.YELLOW)
        raise typer.Exit(code=1)
    else:
        typer.secho("  Server is up to date.", fg=typer.colors.GREEN)


@deploy_app.command("pull")
def deploy_pull(
    ctx: typer.Context,
    name: Optional[str] = typer.Argument(None, help="Project alias"),
    target: Optional[str] = typer.Option(None, "--target", help="Pull specific target only"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Overwrite changed files without prompting"),
    file: Optional[Path] = typer.Option(None, "--file", help="workspace.yml path"),
) -> None:
    """Fetch compose + .env from target servers and update local copies.

    deploy.sh is not pulled — it is always managed by 'dlane sync'.
    """
    if not name:
        typer.echo(ctx.get_help())
        raise typer.Exit(0)

    ws_path = _resolve_ws(file)
    project = _load_project(name, ws_path)
    ws_dir = ws_path.parent

    deploy_yml = project_deploy_yml(project, ws_dir)
    if not deploy_yml.exists():
        _err(f"deploy.yml not found. Run: dlane sync {name}")

    import yaml as _yaml
    raw = _yaml.safe_load(deploy_yml.read_text(encoding="utf-8")) or {}
    targets_raw = raw.get("targets") or {}
    strategy_top = str(raw.get("strategy") or "plain").strip()
    app_name = name.replace("-", "_")
    base = ws_dir / project.path / ".deploylane"

    typer.secho(f"[{name}] Pull", fg=typer.colors.CYAN, bold=True)

    if target:
        t_raw = targets_raw.get(target)
        if not t_raw:
            _err(f"Target '{target}' not found in deploy.yml.")
        _pull_target(name, target, t_raw, strategy_top, base, app_name, yes=yes)
    else:
        for t_name, t_raw in targets_raw.items():
            if isinstance(t_raw, dict):
                _pull_target(name, t_name, t_raw, strategy_top, base, app_name, yes=yes)

    typer.secho(f"[{name}] Pull done.", fg=typer.colors.GREEN)


def _push_confirm(project_name: str, resolved_target: str, ws_path: Path, ci: bool) -> bool:
    """Show push summary and ask for confirmation. Returns True if confirmed."""
    import yaml as _yaml
    from ..workspace import load_workspace as _lws, project_deploy_yml as _pdyl

    ws = _lws(ws_path)
    proj = next((p for p in ws.projects if p.name == project_name), None)
    host = "unknown"
    if proj:
        deploy_yml = _pdyl(proj, ws_path.parent)
        if deploy_yml.exists():
            raw = _yaml.safe_load(deploy_yml.read_text(encoding="utf-8")) or {}
            t_data = (raw.get("targets") or {}).get(resolved_target) or {}
            host = str(t_data.get("host") or "unknown")

    is_prod = resolved_target in ("prod", "production")

    typer.echo("")
    typer.secho("  ┌─ PUSH CONFIRMATION " + "─" * 35, fg=typer.colors.YELLOW, bold=True)
    typer.secho(f"  │  project : {project_name}", fg=typer.colors.YELLOW)
    typer.secho(f"  │  target  : {resolved_target}", fg=typer.colors.YELLOW)
    typer.secho(f"  │  host    : {host}", fg=typer.colors.YELLOW)
    if is_prod:
        typer.secho("  │", fg=typer.colors.RED)
        typer.secho("  │  ⚠  PRODUCTION TARGET — files will be overwritten on server", fg=typer.colors.RED, bold=True)
    typer.secho("  └" + "─" * 55, fg=typer.colors.YELLOW, bold=True)
    typer.echo("")

    if ci:
        typer.secho("  --ci flag set, skipping confirmation", fg=typer.colors.BRIGHT_BLACK)
        return True

    return typer.confirm("  Proceed with push?", default=False)


@deploy_app.command("push")
def deploy_push(
    ctx: typer.Context,
    name: Optional[str] = typer.Argument(None, help="Project alias (omit with --all or --tag)"),
    target: Optional[str] = typer.Option(None, "--target", help="Deploy target name"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Actually push (default: dry run)"),
    force: bool = typer.Option(False, "--force", help="Skip server compose check and push anyway"),
    ci: bool = typer.Option(False, "--ci", help="Non-interactive mode: skip confirmation prompt (for pipelines)"),
    all_projects: bool = typer.Option(False, "--all", help="Push all projects in workspace"),
    tag: Optional[str] = typer.Option(None, "--tag", help="Push all projects with this workspace tag"),
    file: Optional[Path] = typer.Option(None, "--file", help="workspace.yml path"),
):
    """Push .env + docker-compose.yml + deploy.sh to the target server."""
    ws_path = _resolve_ws(file)

    if all_projects or tag:
        ws = load_workspace(ws_path)
        projects: List = ws.projects
        if tag:
            projects = [p for p in projects if tag in (p.tags or [])]
        if not projects:
            label = f"tag={tag}" if tag else "workspace"
            _err(f"No projects found for {label}.")
        names = [p.name for p in sorted(projects, key=lambda p: p.name)]
    elif name:
        names = [name]
    else:
        typer.echo(ctx.get_help())
        raise typer.Exit(0)

    def _log_push(project_name: str, resolved_target: str, ok: bool, err: str, changes: Dict) -> None:
        if yes:  # only log actual pushes, not dry-runs
            ws = load_workspace(ws_path)
            proj = next((p for p in ws.projects if p.name == project_name), None)
            t = None
            if proj:
                try:
                    t = load_deployspec(project_deploy_yml(proj, ws_path.parent)).targets.get(resolved_target)
                except Exception:
                    t = None
            entry = make_entry(
                project=project_name,
                gitlab_project=proj.gitlab_project if proj else "",
                target=resolved_target,
                image_tag="",
                strategy=t.strategy if t else "",
                host=t.host if t else "",
                deploy_dir=t.deploy_dir if t else "",
                status="ok" if ok else "failed",
                error=err,
            )
            entry["changes"] = changes
            append_log(ws_path, entry)

    if len(names) == 1:
        resolved_target = _resolve_target(names[0], target, ws_path)
        typer.secho(f"[{names[0]}] Push {'(dry run)' if not yes else ''} → target={resolved_target}", fg=typer.colors.CYAN)
        if yes and not _push_confirm(names[0], resolved_target, ws_path, ci=ci):
            typer.secho("  Aborted.", fg=typer.colors.YELLOW)
            raise typer.Exit(0)
        ok, err, changes = _push_project(ws_path, names[0], resolved_target, yes, force=force)
        _log_push(names[0], resolved_target, ok, err, changes)
        if ok:
            typer.secho(f"[{names[0]}] Push OK", fg=typer.colors.GREEN)
        else:
            _err(err)
        return

    label = f"--tag {tag}" if tag else "--all"
    typer.secho(f"▶ Push {len(names)} projects ({label})  {'DRY-RUN' if not yes else 'LIVE'}", fg=typer.colors.CYAN, bold=True)
    typer.echo("")

    results: List[Tuple[str, bool, str]] = []
    for project_name in names:
        resolved_target = _resolve_target(project_name, target, ws_path)
        typer.secho(f"── {project_name}  target={resolved_target} ──────────────────────────", bold=True)
        if yes and not _push_confirm(project_name, resolved_target, ws_path, ci=ci):
            typer.secho(f"  [{project_name}] Skipped.", fg=typer.colors.YELLOW)
            results.append((project_name, True, ""))
            typer.echo("")
            continue
        ok, err, changes = _push_project(ws_path, project_name, resolved_target, yes, force=force)
        _log_push(project_name, resolved_target, ok, err, changes)
        results.append((project_name, ok, err))
        typer.secho(f"  {'✓ OK' if ok else f'✗ {err}'}", fg=typer.colors.GREEN if ok else typer.colors.RED)
        typer.echo("")

    succeeded = [r for r in results if r[1]]
    failed    = [r for r in results if not r[1]]
    typer.secho("── Summary ──────────────────────────────────", bold=True)
    typer.secho(f"  OK     : {len(succeeded)}/{len(results)}", fg=typer.colors.GREEN if not failed else typer.colors.YELLOW)
    if failed:
        typer.secho(f"  Failed : {len(failed)}", fg=typer.colors.RED)
        for name_, _, err in failed:
            typer.echo(f"    - {name_}: {err}")
        raise typer.Exit(code=1)


@deploy_app.command("install")
def deploy_install(
    ctx: typer.Context,
    name: Optional[str] = typer.Argument(None, help="Project alias"),
    target: Optional[str] = typer.Option(None, "--target", help="Deploy target name"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Actually push + run install.sh (default: dry run)"),
    file: Optional[Path] = typer.Option(None, "--file", help="workspace.yml path"),
):
    """Push nginx/sudoers/install.sh to server and run install.sh (sudo password prompt shown)."""
    if not name:
        typer.echo(ctx.get_help())
        raise typer.Exit(0)

    ws_path = _resolve_ws(file)
    target = _resolve_target(name, target, ws_path)
    project = _load_project(name, ws_path)
    ws_dir = ws_path.parent

    deploy_yml = project_deploy_yml(project, ws_dir)
    if not deploy_yml.exists():
        _err(f"deploy.yml not found. Run: dlane scaffold {name}")

    import yaml as _yaml
    try:
        raw = _yaml.safe_load(deploy_yml.read_text(encoding="utf-8")) or {}
    except Exception as e:
        _err(f"Invalid deploy.yml: {e}")

    targets_raw = raw.get("targets") or {}
    t_raw = targets_raw.get(target) or {}
    if not t_raw:
        _err(f"Target '{target}' not found in deploy.yml.")

    host = str(t_raw.get("host") or "").strip()
    user = str(t_raw.get("user") or "deploy").strip()
    remote_dir = str(t_raw.get("deploy_dir") or "").strip()

    if not host or not remote_dir:
        _err(f"deploy.yml target '{target}' is missing host or deploy_dir.\n  Edit: {deploy_yml}")

    dest = f"{user}@{host}"
    base = ws_dir / project.path / ".deploylane"

    typer.secho(f"[{name}] Install push {'(dry run)' if not yes else ''} → {dest}:{remote_dir}", fg=typer.colors.CYAN)

    # install.sh
    install_src = base / "install.sh"
    if not install_src.exists():
        _err(f"install.sh not found. Run: dlane scaffold {name}")

    try:
        copy_file(install_src, dest, f"{remote_dir}/.deploylane/install.sh", dry_run=(not yes))
        typer.echo(f"  install.sh → {remote_dir}/.deploylane/install.sh")
    except (RemoteError, Exception) as e:
        _err(f"Could not push install.sh: {e}")

    # nginx snippets (bluegreen only)
    nginx_dir = base / "nginx"
    if nginx_dir.exists():
        for f_ in nginx_dir.iterdir():
            if f_.is_file():
                try:
                    copy_file(f_, dest, f"{remote_dir}/.deploylane/nginx/{f_.name}", dry_run=(not yes))
                    typer.echo(f"  {f_.name} → {remote_dir}/.deploylane/nginx/{f_.name}")
                except Exception:
                    typer.secho(f"  Warning: could not push {f_.name}", fg=typer.colors.YELLOW)

    # sudoers
    sudoers_src = base / "sudoers" / "nginx-bg-switch"
    if sudoers_src.exists():
        try:
            copy_file(sudoers_src, dest, f"{remote_dir}/.deploylane/sudoers/nginx-bg-switch", dry_run=(not yes))
            typer.echo(f"  nginx-bg-switch → {remote_dir}/.deploylane/sudoers/nginx-bg-switch")
        except Exception:
            typer.secho("  Warning: could not push sudoers file.", fg=typer.colors.YELLOW)

    typer.echo("")
    install_cmd = f"sudo bash {remote_dir}/.deploylane/install.sh"
    typer.secho(f"[{name}] Running: {install_cmd}", fg=typer.colors.CYAN)
    try:
        ssh_run_interactive(dest, install_cmd, dry_run=(not yes))
    except (RemoteError, Exception) as e:
        _err(f"install.sh failed: {e}")

    typer.secho(f"[{name}] Install OK", fg=typer.colors.GREEN)


def _parse_remote_env(dest: str, remote_dir: str) -> Dict[str, str]:
    """Read and parse .env from server into a dict."""
    try:
        content = read_remote_file(dest, f"{remote_dir}/.env")
    except RemoteError:
        return {}
    result: Dict[str, str] = {}
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        result[k.strip()] = v.strip()
    return result


def _compose_service_running(dest: str, remote_dir: str, service_name: str) -> bool:
    """Check if a docker compose service is running.

    Uses the same -p / --project-directory flags as deploy.sh so Docker Compose
    resolves the correct project regardless of working directory.
    """
    try:
        project = remote_dir.rstrip("/").rsplit("/", 1)[-1]
        out = ssh_capture(
            dest,
            f"docker compose --project-directory {remote_dir} -p {project} ps {service_name} 2>/dev/null",
        )
        lower = out.lower()
        return "up" in lower or "running" in lower
    except RemoteError:
        return False


@deploy_app.command("status")
def deploy_status(
    ctx: typer.Context,
    name: Optional[str] = typer.Argument(None, help="Project alias"),
    file: Optional[Path] = typer.Option(None, "--file", help="workspace.yml path"),
) -> None:
    """Show running container status for all targets of a project."""
    if not name:
        typer.echo(ctx.get_help())
        raise typer.Exit(0)

    ws_path = _resolve_ws(file)
    project = _load_project(name, ws_path)
    ws_dir = ws_path.parent

    deploy_yml = project_deploy_yml(project, ws_dir)
    if not deploy_yml.exists():
        _err(f"deploy.yml not found. Run: dlane scaffold {name}")

    import yaml as _yaml
    raw = _yaml.safe_load(deploy_yml.read_text(encoding="utf-8")) or {}
    targets_raw = raw.get("targets") or {}
    strategy_top = str(raw.get("strategy") or "plain").strip()
    app_name = name.replace("-", "_")
    tag_key = app_name.upper() + "_TAG"

    typer.secho(f"[{name}] Status", fg=typer.colors.CYAN, bold=True)
    typer.echo("")

    for t_name, t_raw in targets_raw.items():
        if not isinstance(t_raw, dict):
            continue

        host = str(t_raw.get("host") or "").strip()
        user = str(t_raw.get("user") or "deploy").strip()
        remote_dir = str(t_raw.get("deploy_dir") or "").strip()
        strategy = str(t_raw.get("strategy") or strategy_top).strip()

        if not host or not remote_dir:
            typer.secho(f"  [{t_name}] Skipped — missing host or deploy_dir", fg=typer.colors.YELLOW)
            continue

        dest = f"{user}@{host}"
        typer.secho(f"  [{t_name}] {host}", bold=True)

        env = _parse_remote_env(dest, remote_dir)

        if strategy == "bluegreen":
            active_color = env.get("ACTIVE_COLOR", "?")
            tag_blue  = env.get(f"{tag_key}_BLUE", "—")
            tag_green = env.get(f"{tag_key}_GREEN", "—")

            for color, tag in [("blue", tag_blue), ("green", tag_green)]:
                service = f"{app_name}_{color}"
                running = _compose_service_running(dest, remote_dir, service)
                is_active = color == active_color
                status_icon = typer.style("✓ running", fg=typer.colors.GREEN) if running else typer.style("✗ stopped", fg=typer.colors.RED)
                active_label = typer.style(" ← active", fg=typer.colors.CYAN) if is_active else ""
                typer.echo(f"    {color:<6} {status_icon}  {tag}{active_label}")
        else:
            tag = env.get(tag_key, "—")
            running = _compose_service_running(dest, remote_dir, app_name)
            status_icon = typer.style("✓ running", fg=typer.colors.GREEN) if running else typer.style("✗ stopped", fg=typer.colors.RED)
            typer.echo(f"    {status_icon}  {tag}")

        typer.echo("")


def _project_base(name: str, ws_path: Path) -> Path:
    project = _load_project(name, ws_path)
    return ws_path.parent / project.path / ".deploylane"


@deploy_app.command("revisions")
def deploy_revisions(
    ctx: typer.Context,
    name: Optional[str] = typer.Argument(None, help="Project alias"),
    limit: int = typer.Option(20, "--limit", help="Number of revisions to show"),
    file: Optional[Path] = typer.Option(None, "--file", help="workspace.yml path"),
) -> None:
    """List pushed revisions (content-addressed) and where each one is live."""
    if not name:
        typer.echo(ctx.get_help())
        raise typer.Exit(0)

    ws_path = _resolve_ws(file)
    base = _project_base(name, ws_path)
    revisions = list_revisions(base)
    if not revisions:
        typer.echo("No revisions yet. A revision is recorded on every 'dlane deploy push --yes'.")
        return

    # Which targets currently run which revision, according to the last push
    live: Dict[str, List[str]] = {}
    state_dir = base / ".state"
    if state_dir.exists():
        for sf in sorted(state_dir.glob("*.json")):
            st = read_state(base, sf.stem) or {}
            if st.get("revision"):
                live.setdefault(str(st["revision"]), []).append(sf.stem)

    typer.echo("")
    typer.secho(f"  {'REVISION':<12}  {'CREATED':<20}  {'LIVE ON':<16}  FILES", bold=True)
    for r in reversed(revisions[-limit:]):
        targets = ", ".join(live.get(r.id, [])) or "—"
        files = ", ".join(f"{f.name}@{f.sha256[:8]}" for f in r.bundle.files)
        typer.echo(f"  {r.id[:12]:<12}  {r.created_at:<20}  {targets:<16}  {files}")
    typer.echo("")


@deploy_app.command("checkout")
def deploy_checkout(
    ctx: typer.Context,
    name: Optional[str] = typer.Argument(None, help="Project alias"),
    revision: Optional[str] = typer.Argument(None, help="Revision id or unique prefix"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Overwrite local files without prompting"),
    file: Optional[Path] = typer.Option(None, "--file", help="workspace.yml path"),
) -> None:
    """Restore local compose + deploy.sh from a revision. Push afterwards to roll back a server."""
    if not name or not revision:
        typer.echo(ctx.get_help())
        raise typer.Exit(0)

    ws_path = _resolve_ws(file)
    base = _project_base(name, ws_path)
    try:
        rev = get_revision(base, revision)
    except RevisionError as e:
        _err(str(e))

    differing = [
        f for f in rev.bundle.files
        if not (base / f.source).exists() or (base / f.source).read_bytes() != f.content
    ]
    if not differing:
        typer.secho(f"[{name}] Local files already match revision {rev.id[:12]}.", fg=typer.colors.GREEN)
        return

    typer.secho(f"[{name}] Checkout revision {rev.id[:12]}  ({rev.created_at})", fg=typer.colors.CYAN, bold=True)
    for f in differing:
        local_path = base / f.source
        local_text = local_path.read_text(encoding="utf-8") if local_path.exists() else ""
        _print_diff(_compose_diff(local_text, f.text, f.source))
    typer.echo("")

    if not yes and not typer.confirm(f"  Overwrite {len(differing)} local file(s)?", default=False):
        typer.secho("  Aborted.", fg=typer.colors.YELLOW)
        raise typer.Exit(0)

    try:
        written = restore_revision(base, rev)
    except RevisionError as e:
        _err(str(e))
    for path in written:
        typer.secho(f"  ✓  .deploylane/{path}", fg=typer.colors.GREEN)
    typer.echo(f"  Next: dlane deploy push {name} --yes")


@deploy_app.command("history")
def deploy_history(
    ctx: typer.Context,
    name: Optional[str] = typer.Argument(None, help="Project alias (omit for all projects)"),
    limit: int = typer.Option(20, "--limit", help="Number of entries to show"),
    file: Optional[Path] = typer.Option(None, "--file", help="workspace.yml path"),
):
    """Show recent deployment history from the workspace log."""
    ws_path = _resolve_ws(file)
    entries = read_log(ws_path, project=name, limit=limit)

    if not entries:
        typer.echo("No deployment history found.")
        return

    SEP = "  "
    w_proj   = max(max(len(e.get("project", "")) for e in entries), 7)
    w_target = max(max(len(e.get("target", ""))  for e in entries), 6)
    w_image  = max(max(len(e.get("image_tag", "")) for e in entries), 8)
    w_strat  = max(max(len(e.get("strategy", "")) for e in entries), 5)

    typer.echo("")
    typer.secho(
        SEP + f"{'TIMESTAMP':<19}" + SEP
        + f"{'PROJECT':<{w_proj}}" + SEP
        + f"{'TARGET':<{w_target}}" + SEP
        + f"{'IMAGE TAG':<{w_image}}" + SEP
        + f"{'STRATEGY':<{w_strat}}" + SEP
        + "STATUS",
        bold=True,
    )
    typer.echo(
        SEP + "─" * 19 + SEP
        + "─" * w_proj + SEP
        + "─" * w_target + SEP
        + "─" * w_image + SEP
        + "─" * w_strat + SEP
        + "─" * 7
    )

    for e in entries:
        status = e.get("status", "?")
        if status == "ok":
            status_styled = typer.style("ok     ", fg=typer.colors.GREEN)
        elif status == "dry-run":
            status_styled = typer.style("dry-run", fg=typer.colors.CYAN)
        else:
            status_styled = typer.style("failed ", fg=typer.colors.RED)

        typer.echo(
            SEP + f"{e.get('timestamp','')[:19]:<19}" + SEP
            + f"{e.get('project',''):<{w_proj}}" + SEP
            + f"{e.get('target',''):<{w_target}}" + SEP
            + f"{e.get('image_tag',''):<{w_image}}" + SEP
            + f"{e.get('strategy',''):<{w_strat}}" + SEP
            + status_styled
        )
        changes = e.get("changes") or {}
        if changes:
            parts = [f"{k}:{v}" for k, v in changes.items()]
            typer.secho(f"    └ {', '.join(parts)}", fg=typer.colors.BRIGHT_BLACK)

    typer.echo("")
