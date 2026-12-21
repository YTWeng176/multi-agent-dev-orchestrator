"""本机配置与版本控制中的共享规则。"""

import json
import os
from pathlib import Path

SOURCE = Path(__file__).resolve().parent
HOME = Path.home()
CONFIG_DIR = Path(os.environ.get("DEV_AGENTS_CONFIG_DIR", HOME / ".local/share/dev-agents")).expanduser().resolve()
STATE_DIR = Path(os.environ.get("DEV_AGENTS_STATE_DIR", HOME / ".local/state/dev-agents")).expanduser().resolve()
DISPATCHER = HOME / ".local/bin/dev-agents"
SETTINGS_FILE = CONFIG_DIR / "settings.json"
SETTINGS = json.loads(SETTINGS_FILE.read_text(encoding="utf-8")) if SETTINGS_FILE.is_file() else {}
WORKSPACE = Path(SETTINGS.get("workspace", "~/Dev-Hub")).expanduser().resolve()
CONTROLLER_MODEL = SETTINGS.get("controller_model", "gemini-4-neon-medium")
ANALYSIS_MODEL = SETTINGS.get("analysis_model", "gemini-4-neon-high")
CLAUDE_CONTROLLER_MODEL = SETTINGS.get("claude_controller_model", "sonnet")
CLAUDE_CONTROLLER_EFFORT = SETTINGS.get("claude_controller_effort", "high")
CLAUDE_ANALYSIS_MODEL = SETTINGS.get("claude_analysis_model", "sonnet")
PARALLEL_JOBS = SETTINGS.get("parallel_jobs", 20)
CODEX_IMPLEMENTATION_SANDBOX = SETTINGS.get("codex_implementation_sandbox", "danger-full-access")
BRANCH_PREFIX = SETTINGS.get("branch_prefix", "dev-agents/")
CLAUDE_HOSTS = SETTINGS.get("claude_hosts", {})
LEGACY_CLAUDE_HOSTS = SETTINGS.get("legacy_claude_hosts", {})


def rule_path(name):
    local = CONFIG_DIR / name
    if local.is_file():
        return local
    return SOURCE / name


def rule_text(name):
    base = rule_path(name).read_text(encoding="utf-8").strip()
    extra = CONFIG_DIR / name.replace(".md", ".local.md")
    if extra.is_file():
        base += "\n\n" + extra.read_text(encoding="utf-8").strip()
    return base
