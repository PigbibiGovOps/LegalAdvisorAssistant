"""Discover the optional local MCP installation and build its offline configuration."""
import json
import os
import shutil
from pathlib import Path


def node_binary():
    override = os.getenv("ADVISOR_NODE_BIN", "")
    node = shutil.which(os.path.expanduser(override)) if override else None
    node = node or shutil.which("node")
    return Path(node).resolve() if node else None


def installation():
    package = Path.home() / ".local/lib/legal-advisor-mcp/node_modules/@playwright/mcp"
    node, cli = node_binary(), package / "cli.js"
    if node and cli.is_file():
        try:
            if json.loads((package / "package.json").read_text()).get("version") == "0.0.68":
                return node, cli
        except (FileNotFoundError, ValueError, AttributeError):
            pass
    return None


def servers(workspace):
    installed = installation()
    if not installed:
        return {}
    node, cli = installed
    chrome = str(Path.home() / ".local/bin/chromium")
    args = [str(cli), "--headless", "--no-sandbox", "--browser", "chromium",
            "--executable-path", chrome, "--user-data-dir", "/tmp/mcp-browser",
            "--output-dir", str(workspace / "outbound/mcp-browser"), "--caps", "vision,pdf",
            "--init-script", str(workspace / "scripts/browser_submit_guard.js")]
    return {"playwright": {"command": str(node), "args": args}}


def host_configured():
    root = Path.home() / ".gemini"
    for rel in ("config/mcp_config.json", "antigravity-cli/settings.json"):
        try:
            registry = json.loads((root / rel).read_text()).get("mcpServers", {})
        except FileNotFoundError:
            continue
        for name, server in registry.items():
            if name.casefold() == "playwright" or "@playwright/mcp" in str(server):
                return True
    return False
