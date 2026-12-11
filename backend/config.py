import hashlib
import json
import os
import secrets
import shutil
import socket
from pathlib import Path
from typing import Any, Dict, List

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
UPLOADS_DIR = DATA_DIR / "uploads"
PROMPTS_DIR = DATA_DIR / "prompts"
SKILLS_DIR = DATA_DIR / "skills"
WORKTREES_DIR = DATA_DIR / "worktrees"
DB_PATH = DATA_DIR / "portal.db"
CONFIG_PATH = DATA_DIR / "config.json"

for _d in (DATA_DIR, UPLOADS_DIR, PROMPTS_DIR, SKILLS_DIR, WORKTREES_DIR):
    _d.mkdir(parents=True, exist_ok=True)


def _hash_password(password: str, salt: str) -> str:
    return hashlib.sha256(f"{salt}:{password}".encode("utf-8")).hexdigest()


def _detect_agy_binary() -> str:
    found = shutil.which("agy")
    if found:
        return found
    candidate = Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe"
    if candidate.exists():
        return str(candidate)
    return "agy"


def _default_config() -> Dict[str, Any]:
    salt = secrets.token_hex(16)
    default_pw = os.environ.get("PORTAL_ADMIN_PASSWORD", "admin123")
    return {
        "port": int(os.environ.get("PORTAL_PORT", "8765")),
        "scan_roots": [str(BASE_DIR.parent)],
        "max_concurrent_plans": 2,
        "plan_timeout_seconds": 300,
        "default_plan_model": "",
        "default_exec_model": "pro",
        "model_preset_light": "gemini-4-hydrogen-medium",
        "model_preset_balanced": "gemini-4-carbon-medium",
        "model_preset_heavy": "gemini-4-neon-high",
        "auto_select_recommended_model": True,
        "agy_binary": _detect_agy_binary(),
        "admin_salt": salt,
        "admin_password_hash": _hash_password(default_pw, salt),
        "admin_default_password_unchanged": True,
        "session_secret": secrets.token_hex(32),
        # Stored fallback credentials; live environment variables always take precedence if present
        "ls_address": os.environ.get("ANTIGRAVITY_LS_ADDRESS", ""),
        "csrf_token": os.environ.get("ANTIGRAVITY_CSRF_TOKEN", ""),
        # Jira Server / Data Center integration
        "jira_base_url": os.environ.get("JIRA_BASE_URL", ""),
        "jira_auth_type": "basic",  # bearer | basic | cookie
        "jira_username": "",
        "jira_password": "",
        "jira_token": "",
        "jira_cookie": "",
        "jira_fetch_comments": True,
        "jira_fetch_attachments": True,
    }


class ConfigManager:
    def __init__(self) -> None:
        self._data: Dict[str, Any] = {}
        self.reload()

    def reload(self) -> None:
        if CONFIG_PATH.exists():
            try:
                loaded = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                defaults = _default_config()
                defaults.update(loaded)
                self._data = defaults
            except Exception:
                self._data = _default_config()
        else:
            self._data = _default_config()

        # Refresh live Antigravity env vars whenever launched inside Antigravity
        env_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
        env_token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
        if env_addr and env_token:
            self._data["ls_address"] = env_addr
            self._data["csrf_token"] = env_token

        if not self._data.get("agy_binary") or not Path(self._data["agy_binary"]).exists():
            self._data["agy_binary"] = _detect_agy_binary()

        self.save()

    def save(self) -> None:
        CONFIG_PATH.write_text(
            json.dumps(self._data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def update(self, patch: Dict[str, Any]) -> None:
        for k, v in patch.items():
            if k in ("admin_password_hash", "admin_salt", "session_secret"):
                continue
            self._data[k] = v
        self.save()

    def verify_admin_password(self, password: str) -> bool:
        salt = self._data.get("admin_salt", "")
        expected = self._data.get("admin_password_hash", "")
        return secrets.compare_digest(_hash_password(password, salt), expected)

    def set_admin_password(self, new_password: str) -> None:
        salt = secrets.token_hex(16)
        self._data["admin_salt"] = salt
        self._data["admin_password_hash"] = _hash_password(new_password, salt)
        self._data["admin_default_password_unchanged"] = False
        self.save()

    def get_ls_credentials(self) -> tuple[str, str]:
        return (
            (self._data.get("ls_address") or "").strip(),
            (self._data.get("csrf_token") or "").strip(),
        )

    def set_ls_credentials(self, ls_address: str, csrf_token: str) -> None:
        self._data["ls_address"] = ls_address.strip().replace("http://", "").replace("https://", "").rstrip("/")
        self._data["csrf_token"] = csrf_token.strip()
        self.save()

    def get_jira_config(self) -> Dict[str, Any]:
        return {
            "base_url": (self._data.get("jira_base_url") or "").strip().rstrip("/"),
            "auth_type": (self._data.get("jira_auth_type") or "basic").strip().lower(),
            "username": (self._data.get("jira_username") or "").strip(),
            "password": self._data.get("jira_password") or "",
            "token": (self._data.get("jira_token") or "").strip(),
            "cookie": (self._data.get("jira_cookie") or "").strip(),
            "fetch_comments": bool(self._data.get("jira_fetch_comments", True)),
            "fetch_attachments": bool(self._data.get("jira_fetch_attachments", True)),
        }

    def update_jira_config(self, patch: Dict[str, Any]) -> None:
        if "jira_base_url" in patch and patch["jira_base_url"] is not None:
            self._data["jira_base_url"] = str(patch["jira_base_url"]).strip().rstrip("/")
        if "jira_auth_type" in patch and patch["jira_auth_type"] is not None:
            self._data["jira_auth_type"] = str(patch["jira_auth_type"]).strip().lower()
        if "jira_username" in patch and patch["jira_username"] is not None:
            self._data["jira_username"] = str(patch["jira_username"]).strip()
        # Only overwrite secrets when caller provides non-empty value
        for secret_key in ("jira_password", "jira_token", "jira_cookie"):
            if secret_key in patch and patch[secret_key]:
                self._data[secret_key] = str(patch[secret_key]).strip()
        if "jira_fetch_comments" in patch and patch["jira_fetch_comments"] is not None:
            self._data["jira_fetch_comments"] = bool(patch["jira_fetch_comments"])
        if "jira_fetch_attachments" in patch and patch["jira_fetch_attachments"] is not None:
            self._data["jira_fetch_attachments"] = bool(patch["jira_fetch_attachments"])
        self.save()

    def public_settings(self) -> Dict[str, Any]:
        ls_addr, csrf = self.get_ls_credentials()
        jc = self.get_jira_config()
        jira_secret_ok = (
            (jc["auth_type"] == "bearer" and bool(jc["token"]))
            or (jc["auth_type"] == "basic" and bool(jc["username"]) and bool(jc["password"]))
            or (jc["auth_type"] == "cookie" and bool(jc["cookie"]))
        )
        return {
            "port": self._data.get("port", 8765),
            "scan_roots": self._data.get("scan_roots", []),
            "max_concurrent_plans": self._data.get("max_concurrent_plans", 2),
            "plan_timeout_seconds": self._data.get("plan_timeout_seconds", 300),
            "default_plan_model": self._data.get("default_plan_model", ""),
            "default_exec_model": self._data.get("default_exec_model", "pro"),
            "model_preset_light": self._data.get("model_preset_light", "gemini-4-hydrogen-medium"),
            "model_preset_balanced": self._data.get("model_preset_balanced", "gemini-4-carbon-medium"),
            "model_preset_heavy": self._data.get("model_preset_heavy", "gemini-4-neon-high"),
            "auto_select_recommended_model": bool(self._data.get("auto_select_recommended_model", True)),
            "agy_binary": self._data.get("agy_binary", "agy"),
            "admin_default_password_unchanged": self._data.get("admin_default_password_unchanged", False),
            "ls_address": ls_addr,
            "csrf_configured": bool(csrf),
            "jira_base_url": jc["base_url"],
            "jira_auth_type": jc["auth_type"],
            "jira_username": jc["username"],
            "jira_secret_configured": jira_secret_ok,
            "jira_fetch_comments": jc["fetch_comments"],
            "jira_fetch_attachments": jc["fetch_attachments"],
        }


def get_lan_ips() -> List[str]:
    ips: List[str] = []
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and not ip.startswith("169.254.") and ip not in ips:
                ips.append(ip)
    except Exception:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            primary = s.getsockname()[0]
            if primary and primary not in ips:
                ips.insert(0, primary)
            elif primary in ips:
                ips.remove(primary)
                ips.insert(0, primary)
    except Exception:
        pass
    return ips


config = ConfigManager()
