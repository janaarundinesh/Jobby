"""Jobby — The AI behind the agents: Claude, through the Claude Code command line.

The agents never hold an API key. They ask the `claude` command that is already
installed and signed in on this computer, so the work counts against the Claude
plan that account has (Pro, Max, …) instead of a separate API bill. Each call is
one question and one answer: no tools, no files, no saved session, so a prompt
built from a job posting cannot make the command do anything but write text.
"""

import json
import os
import shutil
import subprocess
import tempfile


PROVIDERS = ["claude-cli", "off"]

MODELS = ["sonnet", "opus", "haiku"]

DEFAULT_ENGINE = {"provider": "claude-cli", "model": "sonnet", "daily_calls": 30, "auto_daily": True}

# Where installers put the command when it is not on the PATH a launcher sees
# (the macOS app and the Windows script start with a short PATH).
_CANDIDATES = [
    "~/.claude/local/claude",
    "~/.local/bin/claude",
    "~/.npm-global/bin/claude",
    "/opt/homebrew/bin/claude",
    "/usr/local/bin/claude",
    "~/AppData/Roaming/npm/claude.cmd",
]

CALL_TIMEOUT = 300


class LlmError(Exception):
    """The AI could not answer: not installed, signed out, over its limit, …"""


def find_claude():
    """The path of the `claude` command, or "" when this computer has none."""
    found = shutil.which("claude")
    if found:
        return found
    for candidate in _CANDIDATES:
        path = os.path.expanduser(candidate)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return ""


_versions: dict = {}


def claude_version(path):
    """The installed version, asked once per path (it takes a second to start)."""
    if path not in _versions:
        _versions[path] = _ask_version(path)
    return _versions[path]


def _ask_version(path):
    try:
        result = subprocess.run(
            [path, "--version"], capture_output=True, text=True, timeout=20
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return (result.stdout or "").strip().splitlines()[0] if result.returncode == 0 and result.stdout else ""


def engine_status(engine):
    """What the Agents tab shows about the AI: found, which version, which model."""
    provider = engine.get("provider", "claude-cli")
    if provider == "off":
        return {"provider": "off", "available": False, "path": "", "version": "",
                "message": "AI is switched off: agents only run their rule checks."}
    path = find_claude()
    if not path:
        return {
            "provider": provider,
            "available": False,
            "path": "",
            "version": "",
            "message": "Claude Code is not installed. Install it, run `claude` once "
            "and sign in with your Claude account, then check again.",
        }
    return {
        "provider": provider,
        "available": True,
        "path": path,
        "version": claude_version(path),
        "message": "Uses your Claude plan through Claude Code.",
    }


def ask(prompt, system="", model="sonnet", timeout=CALL_TIMEOUT, runner=subprocess.run):
    """One question to Claude, one answer back as text.

    The prompt goes in on stdin, so a long posting never meets the command-line
    length limit. The command runs in an empty folder with every tool turned
    off, so nothing it reads can make it touch this computer.
    """
    path = find_claude()
    if not path:
        raise LlmError("Claude Code is not installed on this computer")
    if model not in MODELS:
        model = DEFAULT_ENGINE["model"]
    command = [
        path, "-p",
        "--output-format", "json",
        "--model", model,
        "--tools", "",
        "--no-session-persistence",
    ]
    if system:
        command += ["--system-prompt", system]
    with tempfile.TemporaryDirectory(prefix="jobby-ai-") as workdir:
        try:
            result = runner(
                command,
                input=prompt,
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=workdir,
            )
        except subprocess.TimeoutExpired:
            raise LlmError("Claude took longer than %d seconds to answer" % timeout)
        except OSError as error:
            raise LlmError("Could not start Claude Code: %s" % error)
    output = (result.stdout or "").strip()
    try:
        payload = json.loads(output) if output else {}
    except ValueError:
        payload = {}
    if result.returncode != 0 or payload.get("is_error"):
        detail = payload.get("result") or (result.stderr or "").strip() or output
        raise LlmError("Claude could not answer: %s" % (detail[:300] or "unknown error"))
    text = payload.get("result")
    if not isinstance(text, str):
        raise LlmError("Claude's answer was not in the expected shape")
    return text


def ask_json(prompt, system="", model="sonnet", **kwargs):
    """Like ask(), for prompts that ask for a JSON object back."""
    text = ask(prompt, system=system, model=model, **kwargs).strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end < start:
        raise LlmError("Claude did not answer with JSON")
    try:
        return json.loads(text[start:end + 1])
    except ValueError:
        raise LlmError("Claude's JSON could not be read")
