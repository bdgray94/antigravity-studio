"""Dedicated, workspace-scoped Git & GitHub Python tools for the Antigravity SDK."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Callable, Optional

MAX_OUTPUT_CHARS = 12000


def _run_subprocess(
    cmd: list[str], cwd: str, timeout: int = 30
) -> tuple[int, str]:
    """Run a non-interactive subprocess (never hangs waiting for terminal auth)."""
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GH_PROMPT_DISABLED"] = "1"
    env["PAGER"] = "cat"
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return 124, f"Command timed out after {timeout}s: {' '.join(cmd)}"
    except FileNotFoundError:
        return 127, f"Executable not found: {cmd[0]}"

    combined = (proc.stdout or "") + (
        ("\n" + proc.stderr) if proc.stderr else ""
    )
    combined = combined.strip()
    if len(combined) > MAX_OUTPUT_CHARS:
        combined = combined[:MAX_OUTPUT_CHARS] + "\n... [output truncated]"
    return proc.returncode, combined


def make_workspace_git_tools(workspace_path: str) -> list[Callable[..., str]]:
    """Build workspace-bound Git & GitHub tools for reliable local LLM tool calling."""
    root = str(Path(workspace_path).expanduser().resolve())

    def git_status() -> str:
        """Inspect the active project's Git branch, remotes, and working tree status."""
        rc_b, branch = _run_subprocess(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=root
        )
        if rc_b != 0:
            return f"Not a Git repository (or git error): {branch}"
        _, status = _run_subprocess(["git", "status", "--short", "--branch"], cwd=root)
        _, remotes = _run_subprocess(["git", "remote", "-v"], cwd=root)
        return (
            f"Branch: {branch}\n"
            f"Remotes:\n{remotes or '(none)'}\n\n"
            f"Status:\n{status or '(clean working tree)'}"
        )

    def git_diff(path: str = "", staged: bool = False) -> str:
        """Show Git diff for the workspace or a specific relative file path."""
        cmd = ["git", "diff"]
        if staged:
            cmd.append("--staged")
        if path.strip():
            cmd.extend(["--", path.strip()])
        rc, out = _run_subprocess(cmd, cwd=root)
        if rc != 0:
            return f"git diff failed: {out}"
        return out or "(no diff)"

    def git_commit(
        message: str,
        add_all: bool = True,
        files: Optional[list[str]] = None,
    ) -> str:
        """Stage files and create a Git commit in the active project workspace."""
        msg = message.strip()
        if not msg:
            return "Error: commit message cannot be empty."

        if files:
            rc_add, out_add = _run_subprocess(["git", "add", "--", *files], cwd=root)
        elif add_all:
            rc_add, out_add = _run_subprocess(["git", "add", "-A"], cwd=root)
        else:
            rc_add, out_add = 0, ""

        if rc_add != 0:
            return f"git add failed:\n{out_add}"

        rc_commit, out_commit = _run_subprocess(
            ["git", "commit", "-m", msg], cwd=root
        )
        if rc_commit != 0:
            return f"git commit failed:\n{out_commit}"
        return f"Committed successfully:\n{out_commit}"

    def git_push(
        remote: str = "origin",
        branch: str = "",
        set_upstream: bool = False,
    ) -> str:
        """Push committed changes to the configured Git remote (e.g. GitHub)."""
        target_branch = branch.strip()
        if not target_branch:
            rc_b, detected = _run_subprocess(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=root
            )
            if rc_b != 0:
                return f"Could not determine current branch: {detected}"
            target_branch = detected.strip()

        cmd = ["git", "push"]
        if set_upstream:
            cmd.append("-u")
        cmd.extend([remote.strip() or "origin", target_branch])

        rc, out = _run_subprocess(cmd, cwd=root, timeout=60)
        if rc != 0:
            return (
                f"git push failed (exit {rc}):\n{out}\n\n"
                "Tip: Ensure GitHub credentials are cached on this machine "
                "(e.g. `gh auth login && gh auth setup-git` or SSH keys)."
            )
        return f"Pushed {target_branch} to {remote}:\n{out or 'OK'}"

    def gh_create_pr(
        title: str,
        body: str = "",
        base: str = "",
        draft: bool = False,
    ) -> str:
        """Create a GitHub Pull Request for the current branch using the `gh` CLI."""
        if not shutil.which("gh"):
            return "GitHub CLI (`gh`) is not installed on this machine."
        if not title.strip():
            return "Error: PR title cannot be empty."

        cmd = ["gh", "pr", "create", "--title", title.strip(), "--body", body or ""]
        if base.strip():
            cmd.extend(["--base", base.strip()])
        if draft:
            cmd.append("--draft")

        rc, out = _run_subprocess(cmd, cwd=root, timeout=45)
        if rc != 0:
            return f"gh pr create failed (exit {rc}):\n{out}"
        return f"Pull request created:\n{out}"

    return [git_status, git_diff, git_commit, git_push, gh_create_pr]


# Names of mutating Git/GitHub tools that should prompt for approval when auto-approve is off
GIT_APPROVAL_TOOLS = ("git_commit", "git_push", "gh_create_pr")
