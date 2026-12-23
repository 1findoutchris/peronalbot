import hashlib
import hmac
import json
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

MIN_PASSWORD = 10


def hash_password(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1)
    return f"{salt}:{digest.hex()}"


def matches(password: str, hashed: str) -> bool:
    return hmac.compare_digest(hash_password(password, hashed.split(":")[0]), hashed)


@dataclass
class Config:
    """Settings from the environment, overridden by those saved on the dashboard."""

    api_id: int | None
    api_hash: str
    password: str
    data_dir: Path
    poll_seconds: int = 120
    secure_cookies: bool = False
    temporary_password: bool = False
    saved: dict = field(default_factory=dict)

    @classmethod
    def from_env(cls) -> "Config":
        password = os.environ.get("DASHBOARD_PASSWORD", "")
        if len(password) < MIN_PASSWORD:
            raise SystemExit(f"Set DASHBOARD_PASSWORD to at least {MIN_PASSWORD} characters.")
        api_id = os.environ.get("TELEGRAM_API_ID", "").strip()
        api_hash = os.environ.get("TELEGRAM_API_HASH", "").strip()
        return cls(
            api_id=int(api_id) if api_id.isascii() and api_id.isdigit() else None,
            api_hash="" if api_hash == "CHANGE_ME" else api_hash,
            password=password,
            data_dir=Path(os.environ.get("DATA_DIR", "data")),
            poll_seconds=max(60, int(os.environ.get("POLL_SECONDS") or 120)),
            secure_cookies=bool(os.environ.get("RAILWAY_ENVIRONMENT_ID")),
            temporary_password=os.environ.get("DASHBOARD_PASSWORD_TEMPORARY") == "1",
        )

    @property
    def _file(self) -> Path:
        return self.data_dir / "settings.json"

    def load(self):
        if self._file.exists():
            self.saved = json.loads(self._file.read_text())
        # A new DASHBOARD_PASSWORD beats the saved one: the way back in if it is forgotten.
        if "password" in self.saved and not matches(self.password, self.saved["replaces"]):
            del self.saved["password"], self.saved["replaces"]
        self.api_id = self.saved.get("api_id", self.api_id)
        self.api_hash = self.saved.get("api_hash", self.api_hash)

    def _save(self, **values):
        saved = {**self.saved, **values}
        temp = self._file.with_suffix(".tmp")
        temp.write_text(json.dumps(saved))
        temp.replace(self._file)
        self.saved = saved

    def save_keys(self, api_id: int, api_hash: str):
        self._save(api_id=api_id, api_hash=api_hash)
        self.api_id, self.api_hash = api_id, api_hash

    def save_password(self, password: str):
        self._save(password=hash_password(password), replaces=hash_password(self.password))

    def check_password(self, password: str) -> bool:
        if "password" in self.saved:
            return matches(password, self.saved["password"])
        return hmac.compare_digest(password.encode(), self.password.encode())

    @property
    def must_change_password(self) -> bool:
        return self.temporary_password and "password" not in self.saved

    @property
    def telegram_ready(self) -> bool:
        return bool(self.api_id and self.api_hash)

    def cookie_secret(self) -> str:
        path = self.data_dir / "cookie.key"
        if not path.exists():
            path.touch(mode=0o600)
            path.write_text(secrets.token_hex(32))
        return path.read_text()

    def session_tag(self) -> str:
        """Changes with the password, which signs every other browser out."""
        current = self.saved.get("password", self.password)
        return hmac.new(self.cookie_secret().encode(), current.encode(), "sha256").hexdigest()
