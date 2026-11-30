"""`caelum connect claude|codex|cursor`: register `caelum mcp` with an AI agent.

Your agent then runs Caelum's tools on your own Claude or ChatGPT subscription; no API key
is involved. Edits are idempotent and existing config files are backed up first.
"""

import json
import os
import shutil
import subprocess
import sys
import tomllib
from datetime import datetime
from pathlib import Path

AGENTS = ("claude", "codex", "cursor")


class ConnectError(RuntimeError):
    pass


def caelum_command() -> str:
    """Absolute path of the `caelum` executable, so GUI apps without ~/.local/bin on PATH can start it."""
    found = shutil.which("caelum")
    if found:
        return str(Path(found).resolve())
    exe = Path(sys.argv[0]).resolve() if sys.argv and sys.argv[0] else None
    return str(exe) if exe and exe.name == "caelum" and exe.exists() else "caelum"


def connect(agent: str, print_only: bool = False, home: Path | None = None) -> dict:
    agent = (agent or "").strip().lower()
    if agent not in AGENTS:
        raise ConnectError(f"unknown agent '{agent}' (use {', '.join(AGENTS)}; any other MCP agent can run `caelum mcp` over stdio)")
    cmd = caelum_command()
    result: dict = {"agent": agent, "printed_only": print_only}

    if agent == "claude":
        argv = ["claude", "mcp", "add", "--scope", "user", "caelum", "--", cmd, "mcp"]
        result["command"] = " ".join(argv)
        if print_only:
            return {**result, "action": "would_run"}
        if not shutil.which("claude"):
            raise ConnectError(f"the `claude` CLI is not on PATH; run this yourself: {result['command']}")
        proc = subprocess.run(argv, capture_output=True, text=True)
        said = (proc.stdout + proc.stderr).strip()
        if proc.returncode and "already exists" not in said:
            raise ConnectError(f"`{result['command']}` failed: {said or proc.returncode}")
        return {**result, "action": "unchanged" if proc.returncode else "added"}

    if agent == "codex":
        path = (home / ".codex" if home else Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")) / "config.toml"
        block = f'[mcp_servers.caelum]\ncommand = {json.dumps(cmd)}\nargs = ["mcp"]\nstartup_timeout_sec = 30\ntool_timeout_sec = 180\n'
        result.update(path=str(path), config=block)
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        try:
            existing = tomllib.loads(text).get("mcp_servers", {})
        except tomllib.TOMLDecodeError as error:
            raise ConnectError(f"{path} is not valid TOML ({error}); fix it, then re-run") from None
        if "caelum" in existing:
            return {**result, "action": "unchanged" if existing["caelum"].get("args") == ["mcp"] else "exists_custom"}
        new = text + ("\n" if text and not text.endswith("\n\n") else "") + block
        if tomllib.loads(new)["mcp_servers"]["caelum"]["args"] != ["mcp"]:
            raise ConnectError(f"can't add the caelum entry to {path} safely; add this by hand:\n{block}")
        if print_only:
            return {**result, "action": "would_add"}
        result["backup"] = _backup(path)
        _write(path, new)
        return {**result, "action": "added"}

    path = (home or Path.home()) / ".cursor" / "mcp.json"
    entry = {"command": cmd, "args": ["mcp"]}
    result.update(path=str(path), config=json.dumps({"mcpServers": {"caelum": entry}}, indent=2))
    try:
        raw = path.read_text(encoding="utf-8") if path.exists() else ""
        config = json.loads(raw) if raw.strip() else {}
        servers = config.get("mcpServers", {})
        if not isinstance(servers, dict):
            raise ValueError('expected an "mcpServers" object')
    except ValueError as error:
        raise ConnectError(f"{path} is not valid JSON for Cursor ({error}); fix or move it, then re-run") from None
    if servers.get("caelum") == entry:
        return {**result, "action": "unchanged"}
    if "caelum" in servers:
        return {**result, "action": "exists_custom"}
    if print_only:
        return {**result, "action": "would_add"}
    result["backup"] = _backup(path)
    config["mcpServers"] = {**servers, "caelum": entry}
    _write(path, json.dumps(config, indent=2) + "\n")
    return {**result, "action": "added"}


def _backup(path: Path) -> str | None:
    if not path.exists():
        return None
    dest = path.with_name(f"{path.name}.bak-{datetime.now().strftime('%Y%m%d%H%M%S')}")
    shutil.copy2(path, dest)
    return str(dest)


def _write(path: Path, text: str) -> None:
    """Atomic write that keeps the file's mode and follows a symlink to its target."""
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    if path.exists():
        shutil.copymode(path, tmp)
    tmp.replace(path)
