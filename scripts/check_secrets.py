#!/usr/bin/env python3
"""Scan staged or tracked repository files for accidental sensitive information leaks."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Iterable, List, Tuple

ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_EXACT_NAMES = {".env", "portal.db", "config.json"}
FORBIDDEN_PREFIXES = ("data/", ".venv/", "venv/", "__pycache__/")
FORBIDDEN_SUFFIXES = (".db", ".sqlite", ".sqlite3", ".zip", ".log", ".pem", ".key", ".pyc", ".pyo")

SAFE_EXAMPLE_IPS = {
    "0.0.0.0",
    "127.0.0.1",
    "192.168.1.100",
    "192.168.1.1",
    "192.168.0.1",
    "10.0.0.1",
}

SECRET_PATTERNS: List[Tuple[str, re.Pattern[str]]] = [
    (
        "Private key block",
        re.compile(r"-----BEGIN (?:RSA |OPENSSH |EC |DSA |PGP )?PRIVATE KEY-----"),
    ),
    (
        "Cloud / VCS / AI API token prefix",
        re.compile(
            r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AIza[0-9A-Za-z_-]{20,}|AKIA[0-9A-Z]{16}|sk-[A-Za-z0-9]{20,})\b"
        ),
    ),
    (
        "Hardcoded Windows user profile path",
        re.compile(r"[A-Za-z]:\\Users\\(?!(?:<[^>]+>|username|user|example)\\)[A-Za-z0-9._-]+\\", re.IGNORECASE),
    ),
    (
        "Hardcoded non-empty secret assignment",
        re.compile(
            r"""["'](?:csrf_token|session_secret|jira_password|jira_token|jira_cookie|admin_password_hash)["']\s*:\s*["'][^"']{4,}["']""",
            re.IGNORECASE,
        ),
    ),
]

PRIVATE_IP_RE = re.compile(
    r"\b((?:10\.\d{1,3}\.\d{1,3}\.\d{1,3})|(?:172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})|(?:192\.168\.\d{1,3}\.\d{1,3}))\b"
)


def _configure_stdio() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _git_output(args: List[str]) -> List[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"git {' '.join(args)} failed")
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _read_staged_bytes(rel_path: str) -> bytes:
    proc = subprocess.run(
        ["git", "show", f":{rel_path}"],
        cwd=ROOT,
        capture_output=True,
        check=False,
    )
    return proc.stdout if proc.returncode == 0 else b""


def _load_custom_blocklist() -> List[re.Pattern[str]]:
    patterns: List[re.Pattern[str]] = []
    local_file = ROOT / ".secrets-patterns.local"
    if local_file.exists():
        for raw in local_file.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            patterns.append(re.compile(line, re.IGNORECASE))
    env_raw = os.environ.get("GIT_SECRET_BLOCKLIST", "").strip()
    if env_raw:
        for item in env_raw.split(","):
            term = item.strip()
            if term:
                patterns.append(re.compile(re.escape(term), re.IGNORECASE))
    return patterns


def _is_forbidden_path(rel_path: str) -> str | None:
    norm = rel_path.replace("\\", "/")
    name = Path(norm).name
    if norm == ".env.example":
        return None
    if name in FORBIDDEN_EXACT_NAMES or name.startswith(".env."):
        return f"Forbidden runtime/secret file: {norm}"
    if any(norm.startswith(p) for p in FORBIDDEN_PREFIXES):
        return f"Forbidden runtime/environment directory: {norm}"
    if any(name.lower().endswith(s) for s in FORBIDDEN_SUFFIXES):
        return f"Forbidden binary/artifact extension: {norm}"
    if name.startswith(("id_ed25519", "id_rsa")):
        return f"Forbidden SSH key file: {norm}"
    return None


def _scan_text(rel_path: str, text: str, custom_patterns: Iterable[re.Pattern[str]]) -> List[str]:
    findings: List[str] = []
    skip_ip_and_pattern_scan = rel_path.replace("\\", "/") == "scripts/check_secrets.py"
    if skip_ip_and_pattern_scan:
        return findings

    for lineno, line in enumerate(text.splitlines(), start=1):
        for label, pat in SECRET_PATTERNS:
            if pat.search(line):
                findings.append(f"{rel_path}:{lineno}: [{label}] {line.strip()[:120]}")

        for ip_match in PRIVATE_IP_RE.finditer(line):
            ip = ip_match.group(1)
            if ip not in SAFE_EXAMPLE_IPS:
                findings.append(f"{rel_path}:{lineno}: [Private IP address {ip}] {line.strip()[:120]}")

        for c_pat in custom_patterns:
            if c_pat.search(line):
                findings.append(f"{rel_path}:{lineno}: [Custom blocklist match] {line.strip()[:120]}")
    return findings


def main() -> int:
    _configure_stdio()
    parser = argparse.ArgumentParser(description="Check repository files for sensitive information.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--staged", action="store_true", help="Scan staged files (default).")
    mode.add_argument("--all", action="store_true", help="Scan all git-tracked files.")
    args = parser.parse_args()

    scan_all = bool(args.all)
    files = _git_output(["ls-files"] if scan_all else ["diff", "--cached", "--name-only", "--diff-filter=ACM"])

    if not files:
        print("check_secrets: no files to inspect.")
        return 0

    custom_patterns = _load_custom_blocklist()
    issues: List[str] = []

    for rel_path in files:
        path_err = _is_forbidden_path(rel_path)
        if path_err:
            issues.append(path_err)
            continue

        raw = (ROOT / rel_path).read_bytes() if scan_all else _read_staged_bytes(rel_path)
        if b"\x00" in raw[:4096]:
            continue
        text = raw.decode("utf-8", errors="replace")
        issues.extend(_scan_text(rel_path, text, custom_patterns))

    if issues:
        print("ERROR: Sensitive information or forbidden files detected:", file=sys.stderr)
        for item in issues:
            print(f"  - {item}", file=sys.stderr)
        print("\nPlease sanitize or unstage these items before committing.", file=sys.stderr)
        return 1

    scope = "all tracked" if scan_all else "staged"
    print(f"check_secrets: OK ({len(files)} {scope} files clean).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
