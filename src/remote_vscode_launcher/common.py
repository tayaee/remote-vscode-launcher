"""Shared constants and helpers for rvl-server (listener) and rvl (trigger)."""

from __future__ import annotations

import os
import shlex
import shutil
import socket
import subprocess
import sys
from pathlib import Path

DEFAULT_PORT = 8259
DEFAULT_HOST = "0.0.0.0"
DEFAULT_TIMEOUT = 10

ENV_PORT = "RVL_PORT"
ENV_HOST = "RVL_HOST"  # client: Windows machine address; server: bind address override
ENV_TOKEN = "RVL_TOKEN"
ENV_SSH_HOST = "RVL_SSH_HOST"  # Remote-SSH Host alias as known on the Windows side
ENV_SSH_HOST_ALT = "VSL_SSH_HOST"  # legacy alias (kept for backward compat)
ENV_CODE_BIN = "RVL_BINARY"

# Legacy names from the vsl (VSL_*) and vscode-server (CODE_*) eras (still accepted as fallback).
LEGACY_ENV_PORT = "VSL_PORT"
LEGACY_ENV_HOST = "VSL_HOST"
LEGACY_ENV_TOKEN = "VSL_TOKEN"
LEGACY_ENV_SSH_HOST_ALT = "CODE_SSH_HOST"
LEGACY_ENV_CODE_BIN = "VSL_BINARY"

# Second-generation legacy names from the vscode-server era (still accepted as fallback).
LEGACY2_ENV_PORT = "CODE_SERVER_PORT"
LEGACY2_ENV_HOST = "CODE_SERVER_HOST"
LEGACY2_ENV_TOKEN = "CODE_SERVER_TOKEN"
LEGACY2_ENV_SSH_HOST_ALT = "CODE_SERVER_SSH_HOST"
LEGACY2_ENV_CODE_BIN = "CODE_SERVER_BINARY"

LAUNCH_PATHS = ("/launch", "/open", "/")

# Self-update (``rvl --update`` / ``rvl-server --update``): force-reinstall the
# package via uv, same command as install.sh / README.
UPDATE_REPO = "git+https://github.com/tayaee/remote-vscode-launcher.git"
UPDATE_PACKAGE = "remote-vscode-launcher"
UPDATE_COMMAND = ["uv", "tool", "install", "--from", UPDATE_REPO, "--force", UPDATE_PACKAGE]
# Fallback when plain ``uv`` is not on PATH (or fails): run it through mise,
# which also covers mise-activated projects (uses the surrounding mise.toml).
MISE_UPDATE_COMMAND = ["mise", "exec", "--", *UPDATE_COMMAND]


def _find_windows_bin_dirs() -> list[Path]:
    """Find directories where rvl / rvl-server executables might be installed."""
    dirs: list[Path] = []
    for name in ("rvl", "rvl-server"):
        w = shutil.which(name)
        if w:
            p = Path(w).resolve().parent
            if p not in dirs:
                dirs.append(p)
    local_bin = Path.home() / ".local" / "bin"
    if local_bin.is_dir() and local_bin not in dirs:
        dirs.append(local_bin)
    uv_bin = os.environ.get("UV_TOOL_BIN_DIR")
    if uv_bin:
        p = Path(uv_bin).resolve()
        if p.is_dir() and p not in dirs:
            dirs.append(p)
    py_dir = Path(sys.executable).resolve().parent
    if py_dir not in dirs:
        dirs.append(py_dir)
    return dirs


def _prepare_windows_self_update() -> list[tuple[Path, Path]]:
    """On Windows, move existing entrypoint executables aside so uv can replace them.

    Windows locks running executables against overwrite/delete (os error 32 / 5),
    but NTFS allows renaming them while open. Moving them to temporary names
    vacates the target filenames so ``uv tool install`` can write new binaries.
    Returns a list of (target_path, backup_path) tuples.
    """
    if os.name != "nt":
        return []

    dirs = _find_windows_bin_dirs()

    # 1. Clean up any leftover .old files from past runs whose processes have terminated
    for d in dirs:
        try:
            for old in d.glob("rvl*.old*"):
                try:
                    old.unlink()
                except OSError:
                    pass
        except OSError:
            pass

    # 2. Rename existing rvl.exe and rvl-server.exe
    moved: list[tuple[Path, Path]] = []
    for d in dirs:
        for exe_name in ("rvl.exe", "rvl-server.exe"):
            target = d / exe_name
            if not target.is_file():
                continue
            # Avoid duplicate handling if multiple dirs resolved to the same file
            try:
                target_res = target.resolve()
            except OSError:
                target_res = target
            if any(target_res == t.resolve() for t, _ in moved):
                continue

            backup = d / f"{exe_name}.old"
            if backup.exists():
                try:
                    backup.unlink()
                except OSError:
                    import time
                    backup = d / f"{exe_name}.old.{os.getpid()}.{time.time_ns()}"

            try:
                target.rename(backup)
                moved.append((target, backup))
            except OSError:
                pass

    return moved


def _finish_windows_self_update(moved: list[tuple[Path, Path]], success: bool) -> None:
    """Handle cleanup or rollback of moved executables on Windows."""
    if os.name != "nt" or not moved:
        return

    if not success:
        # Rollback: restore backup if target wasn't created
        for target, backup in moved:
            if not target.exists() and backup.exists():
                try:
                    backup.rename(target)
                except OSError:
                    pass
        return

    # Success: best-effort immediate unlink, then schedule delayed deletion
    # via a detached background cmd (once the current process exits).
    remaining: list[Path] = []
    for _, backup in moved:
        if backup.exists():
            try:
                backup.unlink()
            except OSError:
                remaining.append(backup)

    if remaining:
        # Windows cmd.exe 'del' requires backslashes in paths; pass command
        # as a single string so cmd.exe handles inner quotes correctly.
        del_cmds = " & ".join(f'del /f /q "{str(b.resolve()).replace("/", "\\")}"' for b in remaining)
        full_cmd = f'cmd.exe /c "ping 127.0.0.1 -n 2 >nul & {del_cmds}"'
        flags = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
        try:
            subprocess.Popen(
                full_cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
        except OSError:
            pass


def run_self_update() -> int:
    """Print and run the ``uv tool install --force`` self-update command.

    Displayed/logged (and suggested on failure) command is always the plain
    ``+ uv ...`` form so callers can see and copy-paste it. Internally, when
    the plain ``uv`` run is unavailable or fails, ``mise exec -- uv ...``
    is attempted as a fallback.
    Returns the process exit code (1 when both attempts fail).
    """
    moved = _prepare_windows_self_update()
    success = False
    try:
        print(f"+ {shlex.join(UPDATE_COMMAND)}", flush=True)
        try:
            completed = subprocess.run(UPDATE_COMMAND)  # noqa: S603
        except FileNotFoundError:
            print("[self-update] 'uv' not found on PATH; trying mise fallback...", file=sys.stderr)
            completed = None
        except OSError as e:
            print(f"[self-update] uv run failed ({e}); trying mise fallback...", file=sys.stderr)
            completed = None
        else:
            if completed.returncode == 0:
                success = True
                return 0
            print(f"[self-update] uv exited with {completed.returncode}; "
                  "trying mise fallback...", file=sys.stderr)

        print(f"+ {shlex.join(MISE_UPDATE_COMMAND)}", flush=True)
        try:
            mise_completed = subprocess.run(MISE_UPDATE_COMMAND)  # noqa: S603
        except FileNotFoundError:
            print("error: 'uv' not found on PATH and 'mise' fallback unavailable; "
                  "install uv first (https://docs.astral.sh/uv/).", file=sys.stderr)
            print(f"manual update: {shlex.join(UPDATE_COMMAND)}", file=sys.stderr)
            return 1
        except OSError as e:
            print(f"error: failed to run self-update: {e}", file=sys.stderr)
            print(f"manual update: {shlex.join(UPDATE_COMMAND)}", file=sys.stderr)
            return 1
        if mise_completed.returncode != 0:
            print(f"error: self-update failed (exit {mise_completed.returncode}).", file=sys.stderr)
            print(f"manual update: {shlex.join(UPDATE_COMMAND)}", file=sys.stderr)
        else:
            success = True
        return mise_completed.returncode
    finally:
        _finish_windows_self_update(moved, success)


def _env_first(*names: str) -> str:
    """Return the first non-empty env value among *names*, else ""."""
    for name in names:
        v = os.environ.get(name, "").strip()
        if v:
            return v
    return ""


def normalize_token(value: str | None) -> str | None:
    """Normalize an auth token: empty/whitespace-only means 'no token'.

    Returns the stripped token, or None when auth is disabled (accept-all).
    Token auth is purely optional: if the server has no token it accepts
    every request; if it has one the client must present it.
    """
    if value is None:
        return None
    value = value.strip()
    return value or None


def _resolve_user_host(ssh_host: str, user: str | None = None) -> tuple[str, str]:
    """Split *ssh_host* (which may already be ``user@host``) and *user*.

    Explicit *user* wins over any ``user@`` prefix already in *ssh_host*.
    Returns (final_user, final_host) with both stripped; final_user may be "".
    """
    host = (ssh_host or "").strip()
    existing_user = ""
    if "@" in host:
        existing_user, _, host = host.rpartition("@")
        existing_user = existing_user.strip()
        host = host.strip()
    u = (user or "").strip()
    if "@" in u:
        # Plain login ids never contain '@'; tolerate `user@host` input.
        u = u.rpartition("@")[0].strip()
    return (u or existing_user), host


REMOTE_FLAG = "--remote"


def build_remote_authority(ssh_host: str, user: str | None = None) -> str:
    """Build a ``ssh-remote+[user@]host`` authority for ``code --remote``.

    Example:
        >>> build_remote_authority("spark2.local", user="user2")
        'ssh-remote+user2@spark2.local'
        >>> build_remote_authority("myserver")
        'ssh-remote+myserver'
    """
    final_user, final_host = _resolve_user_host(ssh_host, user)
    if not final_host:
        raise ValueError("ssh_host must not be empty")
    prefix = f"{final_user}@" if final_user else ""
    return f"ssh-remote+{prefix}{final_host}"


def build_remote_command(code_bin: str | None, ssh_host: str, remote_path: str,
                         user: str | None = None) -> list[str]:
    """Build the VS Code CLI command that overrides the login id.

    Example:
        >>> build_remote_command("code", "spark2.local", "/home/user2/src", user="user2")
        ['code', '--remote', 'ssh-remote+user2@spark2.local', '/home/user2/src']
    """
    authority = build_remote_authority(ssh_host, user)
    p = (remote_path or "").strip().replace("\\", "/")
    if not p.startswith("/"):
        p = "/" + p
    while "//" in p:
        p = p.replace("//", "/")
    return [code_bin or "code", REMOTE_FLAG, authority, p]


def format_command(cmd: list[str]) -> str:
    """Render *cmd* as a single, copy-pasteable command line.

    Windows-style arguments (drive letter or backslashes) get double quotes so
    the line pastes into ``cmd.exe``; everything else uses POSIX quoting.
    """
    parts: list[str] = []
    for arg in cmd:
        if not arg:
            parts.append('""')
        elif _looks_like_windows_path(arg):
            parts.append(f'"{arg}"' if " " in arg else arg)
        else:
            parts.append(shlex.quote(arg))
    return " ".join(parts)


def _looks_like_windows_path(arg: str) -> bool:
    """True for drive-letter (``C:\\x``) or backslash-containing arguments."""
    return "\\" in arg or (len(arg) >= 2 and arg[0].isalpha() and arg[1] == ":")


# Editor executables we can shorten to a bare command name when printed.
_SHORTENABLE_EXES = {"code", "code-insiders", "codium"}


def friendly_command(cmd: list[str]) -> list[str]:
    """Shorten a known VS Code executable path to its bare command name.

    ``C:\\Program Files\\...\\code.CMD`` (or ``/usr/bin/code``) becomes ``code``
    so the printed command line stays short and copy-pasteable; unknown
    executables are left untouched.
    """
    if not cmd:
        return list(cmd)
    exe = str(cmd[0])
    base = os.path.basename(exe.replace("\\", "/")).lower()
    stem = base.rsplit(".", 1)[0] if "." in base else base
    if stem in _SHORTENABLE_EXES:
        return [stem, *[str(a) for a in cmd[1:]]]
    return [str(a) for a in cmd]


def resolve_ssh_host(explicit: str | None, fallback_hostname: str | None = None) -> str | None:
    """Resolve which SSH host alias to use, or None if unknown."""
    if explicit and explicit.strip():
        return explicit.strip()
    for env in (ENV_SSH_HOST, ENV_SSH_HOST_ALT, LEGACY_ENV_SSH_HOST_ALT, LEGACY2_ENV_SSH_HOST_ALT):
        v = os.environ.get(env, "").strip()
        if v:
            return v
    if fallback_hostname and fallback_hostname.strip():
        return fallback_hostname.strip()
    return None


def detect_client_ip() -> str | None:
    """Best-effort detection of the Windows/SSH-client IP from SSH env vars.

    Returns the IP of the machine you SSH'd *from* (i.e. your Windows box),
    or None when not in an SSH session.

    ``SSH_CONNECTION`` (``client_ip client_port server_ip server_port``) is
    preferred: it is the current OpenSSH standard variable. ``SSH_CLIENT``
    (``client_ip client_port server_port``) is its legacy predecessor and is
    only used as a fallback.
    """
    # SSH_CONNECTION="client_ip client_port server_ip server_port" (preferred)
    ssh_conn = os.environ.get("SSH_CONNECTION", "").strip()
    if ssh_conn:
        parts = ssh_conn.split()
        if parts and _looks_like_ip(parts[0]):
            return parts[0]
    # SSH_CLIENT="client_ip client_port server_port" (legacy fallback)
    ssh_client = os.environ.get("SSH_CLIENT", "").strip()
    if ssh_client:
        parts = ssh_client.split()
        if parts and _looks_like_ip(parts[0]):
            return parts[0]
    return None


def _looks_like_ip(s: str) -> bool:
    import ipaddress

    try:
        ipaddress.ip_address(s)
        return True
    except ValueError:
        return False


def find_code_binary(explicit: str | None = None) -> str:
    """Locate the VS Code CLI (``code``). Raises FileNotFoundError if missing."""
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit)
    env_bin = _env_first(ENV_CODE_BIN, LEGACY_ENV_CODE_BIN, LEGACY2_ENV_CODE_BIN)
    if env_bin:
        candidates.append(env_bin)
    candidates += ["code", "code.cmd", "code.exe"]

    for c in candidates:
        found = shutil.which(c)
        if found:
            return found
        if Path(c).exists():
            return c

    # Well-known Windows install locations.
    if os.name == "nt":
        extra = [
            Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
            / "Microsoft VS Code" / "bin" / "code.cmd",
            Path(os.environ.get("LocalAppData", "")) / "Programs" / "Microsoft VS Code" / "bin" / "code.cmd",
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
            / "Microsoft VS Code" / "bin" / "code.cmd",
        ]
        for p in extra:
            try:
                if p.exists():
                    return str(p)
            except OSError:
                continue

    raise FileNotFoundError(
        "VS Code CLI ('code') not found. Install VS Code and tick "
        f"'Add to PATH', or pass --code-binary / set {ENV_CODE_BIN}."
    )


def local_hostname() -> str:
    try:
        return socket.gethostname()
    except OSError:
        return "unknown"
