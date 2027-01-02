"""Cloud code reviewer for Local-Lead + Cloud-Verification workflows.

Supports:
  - Antigravity CLI (`agy`) using the host's signed-in Google AI Pro / Antigravity quota
  - Google AI Studio free-tier Gemini API (`GEMINI_API_KEY`)
  - Any OpenAI-compatible free-tier API (OpenRouter `:free`, Groq, GitHub Models, etc.)

Includes automatic primary -> backup fallback, daily review caps, compact diff
truncation, and graceful hard-cutoff when cloud quota is exhausted.
"""

from __future__ import annotations

import asyncio
import datetime
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any, Optional

import httpx

from .config import AppSettings, CloudReviewerConfig, get_active_profile, get_agent_role
from .workspace_fs import get_file_review_diff

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_THINK_TAG_RE = re.compile(r"<think>[\s\S]*?</think>\s*", re.IGNORECASE)
_QUOTA_PATTERNS = (
    "429",
    "quota",
    "rate limit",
    "rate_limit",
    "resource_exhausted",
    "too many requests",
    "insufficient_quota",
    "credit balance",
    "limit reached",
    "exceeded your current",
)

REVIEW_SYSTEM_PROMPT = (
    "You are a concise, high-signal senior code reviewer verifying edits made by a local LLM. "
    "You are given the repository file tree, project rules (`AGENTS.md` if present), the full "
    "contents of modified files, and the git diff.\n\n"
    "Audit SPECIFICALLY for:\n"
    "1. Cross-file mismatches (broken imports, wrong function signatures, mismatched types/dict keys across the repo).\n"
    "2. Real bugs, logic errors, regressions, missing edge cases, or security issues.\n"
    "3. Unauthorized edits to read-only contract/interface/schema files or deviations from `AGENTS.md`.\n"
    "Ignore minor style nitpicks.\n\n"
    "Respond in Markdown using this exact compact structure:\n"
    "**Verdict:** `LGTM` | `MINOR ISSUES` | `NEEDS FIXES`\n\n"
    "**Findings:**\n"
    "- Bullet list with exact file/symbol references (or `- No blocking issues found.` if LGTM)\n\n"
    "**Suggested Fixes for Local Agent:**\n"
    "- Short, concrete root-cause fixes the local model should apply (omit if LGTM)\n\n"
    "**Lesson Learned (for Local Agent Memory):**\n"
    "- 1 concise reusable rule so the local LLM avoids repeating this class of mistake (omit if LGTM)."
)

# Noisy/generated files excluded from automatic diff packets to conserve cloud tokens
_SKIP_REVIEW_PATHSPECS: tuple[str, ...] = (
    ":!package-lock.json",
    ":!yarn.lock",
    ":!pnpm-lock.yaml",
    ":!poetry.lock",
    ":!uv.lock",
    ":!Cargo.lock",
    ":!*.min.js",
    ":!*.min.css",
    ":!*.map",
)

_NOISY_TREE_PREFIXES: tuple[str, ...] = (
    "node_modules/",
    ".venv/",
    "venv/",
    "__pycache__/",
    ".git/",
    "dist/",
    "build/",
    ".next/",
    ".pytest_cache/",
)

_NOISY_FILE_SUFFIXES: tuple[str, ...] = (
    ".lock",
    ".min.js",
    ".min.css",
    ".map",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ico",
    ".pdf",
    ".zip",
    ".wasm",
    ".pyc",
)


class ReviewerError(RuntimeError):
    """Generic cloud reviewer failure."""


class QuotaExhaustedError(ReviewerError):
    """Raised when a cloud reviewer hits rate limits or runs out of free/plan quota."""


def _today_str() -> str:
    return datetime.date.today().isoformat()


def _looks_like_quota_error(text: str, status_code: int = 0) -> bool:
    if status_code in (402, 429):
        return True
    low = (text or "").lower()
    return any(pat in low for pat in _QUOTA_PATTERNS)


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text or "")


def _extract_verdict(markdown: str) -> str:
    head = (markdown or "")[:400].upper()
    if "NEEDS FIXES" in head or "NEEDS_FIXES" in head:
        return "NEEDS FIXES"
    if "MINOR ISSUES" in head or "MINOR_ISSUES" in head:
        return "MINOR ISSUES"
    if "LGTM" in head:
        return "LGTM"
    return "REVIEWED"


def _extract_lessons(markdown: str) -> str:
    """Extract the 'Lesson Learned' section bullets from a review markdown response."""
    if not markdown:
        return ""
    m = re.search(
        r"\*\*Lesson Learned[^\n]*\*\*:?\s*\n([\s\S]+?)(?:\n\*\*|\Z)",
        markdown,
        re.IGNORECASE,
    )
    if not m:
        return ""
    return m.group(1).strip()[:600]


def _run_git_capture(workspace_path: str, args: list[str], timeout: int = 10) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=workspace_path,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, (proc.stdout or "")
    except Exception:
        return 1, ""


def _is_noisy_relpath(rel: str) -> bool:
    norm = rel.replace("\\", "/").lstrip("./")
    low = norm.lower()
    if low == "package-lock.json" or low.endswith("/package-lock.json"):
        return True
    if any(low.startswith(pref) or f"/{pref}" in low for pref in _NOISY_TREE_PREFIXES):
        return True
    return low.endswith(_NOISY_FILE_SUFFIXES)


def _collect_repo_tree(root: Path, max_files: int = 140) -> str:
    rc, tracked = _run_git_capture(str(root), ["ls-files"])
    _, untracked = _run_git_capture(str(root), ["ls-files", "--others", "--exclude-standard"])
    paths: list[str] = []
    seen: set[str] = set()
    if rc == 0:
        for raw_out in (tracked, untracked):
            for ln in raw_out.splitlines():
                rel = ln.strip()
                if not rel or rel in seen or _is_noisy_relpath(rel):
                    continue
                seen.add(rel)
                paths.append(rel)
    if not paths:
        # Fallback for non-git folders
        try:
            for p in sorted(root.rglob("*")):
                if not p.is_file():
                    continue
                rel = p.relative_to(root).as_posix()
                if _is_noisy_relpath(rel):
                    continue
                paths.append(rel)
                if len(paths) >= max_files:
                    break
        except Exception:
            pass
    if not paths:
        return ""
    if len(paths) > max_files:
        return "\n".join(paths[:max_files]) + f"\n... (+{len(paths) - max_files} more files)"
    return "\n".join(paths)


def _collect_modified_paths(root: Path, file_path: str = "") -> list[str]:
    if file_path.strip():
        return [file_path.strip().replace("\\", "/")]
    rc_head, _ = _run_git_capture(str(root), ["rev-parse", "--verify", "HEAD"])
    names: list[str] = []
    seen: set[str] = set()
    if rc_head == 0:
        _, out = _run_git_capture(str(root), ["diff", "HEAD", "--name-only"])
        for ln in out.splitlines():
            rel = ln.strip()
            if rel and rel not in seen and not _is_noisy_relpath(rel):
                seen.add(rel)
                names.append(rel)
    else:
        for args in (["diff", "--cached", "--name-only"], ["diff", "--name-only"]):
            _, out = _run_git_capture(str(root), args)
            for ln in out.splitlines():
                rel = ln.strip()
                if rel and rel not in seen and not _is_noisy_relpath(rel):
                    seen.add(rel)
                    names.append(rel)
    _, untracked = _run_git_capture(str(root), ["ls-files", "--others", "--exclude-standard"])
    for ln in untracked.splitlines():
        rel = ln.strip()
        if rel and rel not in seen and not _is_noisy_relpath(rel):
            seen.add(rel)
            names.append(rel)
    return names


def build_review_packet(
    workspace_path: str,
    max_diff_chars: int = 12000,
    file_path: str = "",
    user_prompt: str = "",
    assistant_summary: str = "",
    include_surroundings: bool = True,
    max_context_chars: int = 24000,
) -> dict[str, Any]:
    """Build a context-aware review packet (repo tree + AGENTS.md + full modified files + git diff)."""
    root = Path(workspace_path).expanduser().resolve()
    cap = max(2000, min(int(max_diff_chars or 12000), 60000))
    diff_parts: list[str] = []

    if file_path.strip():
        info = get_file_review_diff(str(root), file_path.strip())
        diff_text = (info.get("diff") or "").strip()
        if diff_text:
            diff_parts.append(diff_text)
    else:
        rc_head, _ = _run_git_capture(str(root), ["rev-parse", "--verify", "HEAD"])
        pathspecs = ["--", ".", *_SKIP_REVIEW_PATHSPECS]
        if rc_head == 0:
            _, combined = _run_git_capture(
                str(root), ["diff", "HEAD", "--no-color", "-w", "-U3", *pathspecs]
            )
            if combined.strip():
                diff_parts.append(combined.strip())
        else:
            _, unstaged = _run_git_capture(
                str(root), ["diff", "--no-color", "-w", "-U3", *pathspecs]
            )
            _, staged = _run_git_capture(
                str(root), ["diff", "--cached", "--no-color", "-w", "-U3", *pathspecs]
            )
            if staged.strip():
                diff_parts.append(staged.strip())
            if unstaged.strip():
                diff_parts.append(unstaged.strip())

        # Include small untracked files (up to 4 files) so newly created code is also reviewed
        _, untracked_out = _run_git_capture(
            str(root), ["ls-files", "--others", "--exclude-standard"]
        )
        untracked_files = [ln.strip() for ln in untracked_out.splitlines() if ln.strip()]
        for rel in untracked_files[:4]:
            if _is_noisy_relpath(rel):
                continue
            try:
                p = root / rel
                if not p.is_file() or p.stat().st_size > 24000:
                    continue
                raw = p.read_bytes()[:4000]
                if b"\x00" in raw:
                    continue
                snippet = raw.decode("utf-8", errors="replace")
                diff_parts.append(f"--- /dev/null\n+++ b/{rel}\n{snippet}")
            except Exception:
                continue

    full_diff = "\n\n".join(diff_parts).strip()
    truncated = False
    if len(full_diff) > cap:
        full_diff = full_diff[:cap] + f"\n\n... [diff truncated at {cap:,} chars to save tokens]"
        truncated = True

    sections: list[str] = []
    if user_prompt.strip():
        sections.append(f"### User's Task\n{user_prompt.strip()[:1200]}")
    if assistant_summary.strip():
        sections.append(f"### Local LLM Summary\n{assistant_summary.strip()[:1400]}")

    modified_paths = _collect_modified_paths(root, file_path=file_path)
    if include_surroundings:
        repo_tree = _collect_repo_tree(root)
        if repo_tree:
            sections.append(f"### Repository Tree\n```\n{repo_tree[:3500]}\n```")

        agents_md = root / "AGENTS.md"
        if agents_md.is_file():
            try:
                rules_txt = agents_md.read_text(encoding="utf-8", errors="replace").strip()
                if rules_txt:
                    sections.append(f"### Project Rules (`AGENTS.md`)\n{rules_txt[:3000]}")
            except Exception:
                pass

        # Include full contents of modified files so reviewer catches cross-file/signature drift
        ctx_budget = max(2000, int(max_context_chars or 24000))
        used_ctx = 0
        file_blocks: list[str] = []
        for rel in modified_paths[:8]:
            if used_ctx >= ctx_budget:
                break
            p = root / rel
            if not p.is_file():
                continue
            try:
                if p.stat().st_size > 80000:
                    continue
                raw = p.read_bytes()
                if b"\x00" in raw:
                    continue
                txt = raw.decode("utf-8", errors="replace")
                remaining = ctx_budget - used_ctx
                if len(txt) > remaining:
                    txt = txt[:remaining] + "\n... [file truncated to fit review budget]"
                file_blocks.append(f"#### `{rel}`\n```\n{txt}\n```")
                used_ctx += len(txt)
            except Exception:
                continue
        if file_blocks:
            sections.append("### Full Modified File Contents\n" + "\n\n".join(file_blocks))

    if full_diff:
        label = f"Diff for `{file_path.strip()}`" if file_path.strip() else "Workspace Git Diff"
        sections.append(f"### {label}\n```diff\n{full_diff}\n```")

    packet_text = "\n\n".join(sections).strip()
    return {
        "has_diff": bool(full_diff),
        "has_content": bool(packet_text),
        "diff_chars": len(full_diff),
        "modified_files": modified_paths,
        "truncated": truncated,
        "est_input_tokens": max(1, (len(REVIEW_SYSTEM_PROMPT) + len(packet_text)) // 4),
        "packet_text": packet_text,
    }


def _effective_daily_count(cfg: CloudReviewerConfig) -> int:
    if cfg.daily_review_date != _today_str():
        return 0
    return max(0, int(cfg.daily_review_count or 0))


def get_cloud_reviewer_status(cfg: CloudReviewerConfig) -> dict[str, Any]:
    """Return host availability and daily usage metadata for the Cloud Reviewer UI."""
    cli_cmd = (cfg.agy_cli_path or "agy").strip() or "agy"
    cli_resolved = shutil.which(cli_cmd) or (cli_cmd if Path(cli_cmd).is_file() else "")
    gemini_key_present = bool((cfg.gemini_api_key or "").strip() or os.environ.get("GEMINI_API_KEY", "").strip())
    openai_key_present = bool((cfg.openai_api_key or "").strip())
    return {
        "primary_backend": cfg.primary_backend,
        "backup_backend": cfg.backup_backend,
        "agy_cli_found": bool(cli_resolved),
        "agy_cli_resolved": cli_resolved,
        "gemini_key_present": gemini_key_present,
        "openai_key_present": openai_key_present,
        "daily_review_count": _effective_daily_count(cfg),
        "daily_review_limit": max(0, int(cfg.daily_review_limit or 0)),
        "daily_review_date": _today_str(),
    }


async def _run_agy_cli_review(
    cfg: CloudReviewerConfig,
    workspace_path: str,
    packet_text: str,
) -> tuple[str, str]:
    """Run a single read-only headless review via the host's signed-in Antigravity CLI (`agy`)."""
    cli_cmd = (cfg.agy_cli_path or "agy").strip() or "agy"
    resolved = shutil.which(cli_cmd) or (cli_cmd if Path(cli_cmd).is_file() else "")
    if not resolved:
        raise ReviewerError(
            f"Antigravity CLI (`{cli_cmd}`) was not found on PATH. Install `agy` or set its path in Settings."
        )

    full_prompt = (
        f"{REVIEW_SYSTEM_PROMPT}\n\n"
        "IMPORTANT: Do NOT edit files or run shell commands. Only review the diff/context provided below.\n\n"
        f"{packet_text}\n"
    )

    is_batch_shim = resolved.lower().endswith((".cmd", ".bat"))
    brief_path: Optional[Path] = None
    if is_batch_shim or len(full_prompt) > 16000:
        import uuid

        brief_name = f".antigravity-studio-brief-{uuid.uuid4().hex[:8]}.md"
        brief_path = Path(workspace_path).expanduser().resolve() / brief_name
        brief_path.write_text(full_prompt, encoding="utf-8")
        cli_prompt = (
            f"Read {brief_name} in the workspace root and follow its read-only code review instructions exactly. "
            "Do NOT edit any files or run shell commands."
        )
    else:
        cli_prompt = full_prompt

    cmd = [resolved, "-p", cli_prompt]
    if (cfg.agy_cli_model or "").strip():
        cmd.extend(["--model", cfg.agy_cli_model.strip()])
    if (cfg.agy_cli_extra_args or "").strip():
        try:
            cmd.extend(shlex.split(cfg.agy_cli_extra_args.strip()))
        except ValueError:
            pass

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=workspace_path,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(),
                timeout=120.0,
            )
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
            raise ReviewerError("Antigravity CLI review timed out after 120s.")
    finally:
        if brief_path is not None:
            try:
                brief_path.unlink(missing_ok=True)
            except Exception:
                pass

    stdout_txt = _strip_ansi(stdout_b.decode("utf-8", errors="replace")).strip()
    stderr_txt = _strip_ansi(stderr_b.decode("utf-8", errors="replace")).strip()
    combined_err = f"{stderr_txt}\n{stdout_txt}".strip()

    if proc.returncode != 0:
        if _looks_like_quota_error(combined_err):
            raise QuotaExhaustedError(
                f"Antigravity CLI quota/rate limit reached: {stderr_txt[:240] or stdout_txt[:240]}"
            )
        raise ReviewerError(
            f"Antigravity CLI exited with code {proc.returncode}: {stderr_txt[:300] or stdout_txt[:300]}"
        )

    if not stdout_txt:
        if _looks_like_quota_error(stderr_txt):
            raise QuotaExhaustedError(f"Antigravity CLI quota reached: {stderr_txt[:240]}")
        raise ReviewerError("Antigravity CLI returned an empty review response.")

    model_label = cfg.agy_cli_model.strip() or "Google AI Pro (default)"
    return stdout_txt, model_label


async def _run_gemini_api_review(
    cfg: CloudReviewerConfig,
    packet_text: str,
) -> tuple[str, str]:
    """Run a review via Google AI Studio Gemini REST API (hard-stops on 429 on free tier)."""
    api_key = (cfg.gemini_api_key or "").strip() or os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise ReviewerError(
            "Gemini API key is not configured (set it in Settings → Cloud Reviewer or via GEMINI_API_KEY)."
        )

    model = (cfg.gemini_model or "gemini-2.5-flash").strip()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    payload = {
        "systemInstruction": {"parts": [{"text": REVIEW_SYSTEM_PROMPT}]},
        "contents": [{"role": "user", "parts": [{"text": packet_text}]}],
        "generationConfig": {
            "temperature": 0.2,
            "maxOutputTokens": max(256, min(int(cfg.max_output_tokens or 1024), 4096)),
        },
    }

    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.post(url, params={"key": api_key}, json=payload)

    if resp.status_code != 200:
        err_body = resp.text[:350]
        if _looks_like_quota_error(err_body, resp.status_code):
            raise QuotaExhaustedError(f"Gemini free-tier quota reached (HTTP {resp.status_code}).")
        raise ReviewerError(f"Gemini API error (HTTP {resp.status_code}): {err_body}")

    data = resp.json()
    candidates = data.get("candidates") or []
    parts = (candidates[0].get("content", {}).get("parts") or []) if candidates else []
    text = "".join(str(p.get("text") or "") for p in parts).strip()
    if not text:
        raise ReviewerError("Gemini API returned an empty review.")
    return text, model


async def _run_openai_api_review(
    cfg: CloudReviewerConfig,
    packet_text: str,
) -> tuple[str, str]:
    """Run a review via any OpenAI-compatible free-tier endpoint (OpenRouter :free, Groq, GitHub Models)."""
    base_url = (cfg.openai_base_url or "").strip().rstrip("/")
    api_key = (cfg.openai_api_key or "").strip()
    model = (cfg.openai_model or "").strip()
    if not base_url:
        raise ReviewerError("OpenAI-compatible base URL is not configured.")
    if not api_key:
        raise ReviewerError("OpenAI-compatible API key is not configured.")
    if not model:
        raise ReviewerError("OpenAI-compatible model name is not configured.")

    url = f"{base_url}/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if "openrouter.ai" in base_url.lower():
        headers["HTTP-Referer"] = "https://github.com/bdgray94/antigravity-studio"
        headers["X-Title"] = "Antigravity Studio"

    payload = {
        "model": model,
        "temperature": 0.2,
        "max_tokens": max(256, min(int(cfg.max_output_tokens or 1024), 4096)),
        "messages": [
            {"role": "system", "content": REVIEW_SYSTEM_PROMPT},
            {"role": "user", "content": packet_text},
        ],
    }

    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.post(url, headers=headers, json=payload)

    if resp.status_code != 200:
        err_body = resp.text[:350]
        if _looks_like_quota_error(err_body, resp.status_code):
            raise QuotaExhaustedError(f"Cloud API free quota/rate limit reached (HTTP {resp.status_code}).")
        raise ReviewerError(f"Cloud API error (HTTP {resp.status_code}): {err_body}")

    data = resp.json()
    choices = data.get("choices") or []
    msg = (choices[0].get("message") or {}) if choices else {}
    text = str(msg.get("content") or "").strip()
    if not text:
        raise ReviewerError("Cloud API returned an empty review.")
    return text, model


BACKEND_LABELS = {
    "agy_cli": "Antigravity CLI (Google AI Pro)",
    "gemini_api": "Gemini API (Free Tier)",
    "openai_api": "OpenAI-Compatible Cloud API",
}


async def _invoke_backend(
    backend: str,
    cfg: CloudReviewerConfig,
    workspace_path: str,
    packet_text: str,
) -> tuple[str, str]:
    if backend == "agy_cli":
        return await _run_agy_cli_review(cfg, workspace_path, packet_text)
    if backend == "gemini_api":
        return await _run_gemini_api_review(cfg, packet_text)
    if backend == "openai_api":
        return await _run_openai_api_review(cfg, packet_text)
    raise ReviewerError(f"Unsupported cloud reviewer backend: {backend}")


async def run_cloud_review(
    cfg: CloudReviewerConfig,
    workspace_path: str,
    file_path: str = "",
    user_prompt: str = "",
    assistant_summary: str = "",
) -> dict[str, Any]:
    """Run a compact cloud review with automatic primary -> backup fallback and quota cutoff."""
    if cfg.primary_backend == "off":
        return {
            "ok": False,
            "quota_exhausted": False,
            "verdict": "DISABLED",
            "message": "Cloud Reviewer is turned off. Enable it in Settings → Cloud Reviewer.",
        }

    daily_count = _effective_daily_count(cfg)
    daily_limit = max(0, int(cfg.daily_review_limit or 0))
    if daily_limit > 0 and daily_count >= daily_limit:
        return {
            "ok": False,
            "quota_exhausted": True,
            "verdict": "QUOTA CUTOFF",
            "daily_count": daily_count,
            "daily_limit": daily_limit,
            "message": (
                f"Daily Cloud Review cap reached ({daily_count}/{daily_limit} today) — "
                "stopped automatically so your local agent stays uninterrupted."
            ),
        }

    packet = await asyncio.to_thread(
        build_review_packet,
        workspace_path,
        cfg.max_diff_chars,
        file_path,
        user_prompt,
        assistant_summary,
    )
    if not packet["has_content"]:
        return {
            "ok": False,
            "quota_exhausted": False,
            "verdict": "NO CHANGES",
            "message": "No workspace diff or recent local output found to review.",
        }

    backends_to_try: list[str] = [cfg.primary_backend]
    if cfg.backup_backend not in ("none", cfg.primary_backend):
        backends_to_try.append(cfg.backup_backend)

    primary_error = ""
    any_quota_error = False

    for idx, backend in enumerate(backends_to_try):
        try:
            review_md, model_used = await _invoke_backend(
                backend=backend,
                cfg=cfg,
                workspace_path=workspace_path,
                packet_text=packet["packet_text"],
            )
            return {
                "ok": True,
                "quota_exhausted": False,
                "backend_used": backend,
                "backend_label": BACKEND_LABELS.get(backend, backend),
                "model_used": model_used,
                "fallback_used": idx > 0,
                "primary_error": primary_error if idx > 0 else "",
                "verdict": _extract_verdict(review_md),
                "lessons": _extract_lessons(review_md),
                "review_markdown": review_md,
                "diff_chars": packet["diff_chars"],
                "truncated": packet["truncated"],
                "est_input_tokens": packet["est_input_tokens"],
                "file_path": file_path.strip(),
            }
        except QuotaExhaustedError as exc:
            any_quota_error = True
            if idx == 0:
                primary_error = str(exc)
            else:
                return {
                    "ok": False,
                    "quota_exhausted": True,
                    "verdict": "QUOTA CUTOFF",
                    "primary_error": primary_error,
                    "message": (
                        "Cloud reviewer quota exhausted on both primary and backup — "
                        "stopped cleanly; your local agent is unaffected."
                    ),
                }
        except Exception as exc:
            if idx == 0:
                primary_error = str(exc)
            else:
                return {
                    "ok": False,
                    "quota_exhausted": any_quota_error,
                    "verdict": "QUOTA CUTOFF" if any_quota_error else "ERROR",
                    "primary_error": primary_error,
                    "message": (
                        f"Primary ({BACKEND_LABELS.get(backends_to_try[0], backends_to_try[0])}) failed: "
                        f"{primary_error} | Backup ({BACKEND_LABELS.get(backend, backend)}) failed: {exc}"
                    ),
                }

    return {
        "ok": False,
        "quota_exhausted": any_quota_error,
        "verdict": "QUOTA CUTOFF" if any_quota_error else "ERROR",
        "primary_error": primary_error,
        "message": (
            f"{primary_error} (Cloud reviewer stopped cleanly — local agent unaffected.)"
            if any_quota_error
            else (primary_error or "Cloud review failed.")
        ),
    }


async def run_local_review(
    settings: AppSettings,
    workspace_path: str,
    file_path: str = "",
    user_prompt: str = "",
    assistant_summary: str = "",
) -> dict[str, Any]:
    """Run an on-demand diff review using the configured Local Reviewer role's model (0 cloud tokens)."""
    reviewer_role = get_agent_role(settings, "reviewer")
    profile = None
    if reviewer_role and (reviewer_role.model_profile_id or "").strip():
        target_pid = reviewer_role.model_profile_id.strip()
        profile = next((p for p in settings.profiles if p.id == target_pid), None)
    if profile is None:
        profile = get_active_profile(settings)

    if profile is None or profile.provider != "openai":
        return {
            "ok": False,
            "quota_exhausted": False,
            "verdict": "ERROR",
            "message": (
                "Local Reviewer requires an OpenAI-compatible local profile (Ollama / LM Studio / MLX). "
                "Assign one to the Reviewer role in Settings → Multi-Agent Specialist Roster."
            ),
        }

    base_url = (profile.base_url or "").strip().rstrip("/")
    model = (profile.model or "").strip()
    if not base_url or not model:
        return {
            "ok": False,
            "quota_exhausted": False,
            "verdict": "ERROR",
            "message": "The Local Reviewer's model profile is missing a Base URL or Model name.",
        }

    max_diff_chars = max(4000, int(settings.cloud_reviewer.max_diff_chars or 14000))
    packet = await asyncio.to_thread(
        build_review_packet,
        workspace_path,
        max_diff_chars,
        file_path,
        user_prompt,
        assistant_summary,
        True,
        8000,
    )
    if not packet["has_content"]:
        return {
            "ok": False,
            "quota_exhausted": False,
            "verdict": "NO CHANGES",
            "message": "No workspace diff or recent local output found to review.",
        }

    temp = (
        float(reviewer_role.temperature)
        if (reviewer_role is not None and reviewer_role.temperature is not None)
        else 0.15
    )
    url = f"{base_url}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if (profile.api_key or "").strip():
        headers["Authorization"] = f"Bearer {profile.api_key.strip()}"

    payload = {
        "model": model,
        "temperature": max(0.0, min(temp, 1.0)),
        "max_tokens": 1536,
        "messages": [
            {"role": "system", "content": REVIEW_SYSTEM_PROMPT},
            {"role": "user", "content": packet["packet_text"]},
        ],
    }

    try:
        async with httpx.AsyncClient(timeout=180.0) as client:
            resp = await client.post(url, headers=headers, json=payload)
    except Exception as exc:
        return {
            "ok": False,
            "quota_exhausted": False,
            "verdict": "ERROR",
            "message": f"Could not reach Local Reviewer at {base_url} ({exc}). Is Ollama running?",
        }

    if resp.status_code != 200:
        return {
            "ok": False,
            "quota_exhausted": False,
            "verdict": "ERROR",
            "message": f"Local Reviewer HTTP {resp.status_code}: {resp.text[:320]}",
        }

    try:
        data = resp.json()
        choices = data.get("choices") or []
        msg = (choices[0].get("message") or {}) if choices else {}
        raw_text = str(msg.get("content") or "").strip()
    except Exception as exc:
        return {
            "ok": False,
            "quota_exhausted": False,
            "verdict": "ERROR",
            "message": f"Invalid response from Local Reviewer: {exc}",
        }

    review_md = _THINK_TAG_RE.sub("", raw_text).strip()
    if not review_md:
        return {
            "ok": False,
            "quota_exhausted": False,
            "verdict": "ERROR",
            "message": "Local Reviewer returned an empty review.",
        }

    return {
        "ok": True,
        "quota_exhausted": False,
        "backend_used": "local_reviewer",
        "backend_label": f"Local Reviewer ({profile.name})",
        "model_used": model,
        "fallback_used": False,
        "primary_error": "",
        "verdict": _extract_verdict(review_md),
        "lessons": _extract_lessons(review_md),
        "review_markdown": review_md,
        "diff_chars": packet["diff_chars"],
        "truncated": packet["truncated"],
        "est_input_tokens": packet["est_input_tokens"],
        "file_path": file_path.strip(),
    }

