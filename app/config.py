import hashlib
import os
import secrets
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Config:
    api_id: int | None
    api_hash: str
    password: str
    data_dir: Path
    poll_seconds: int = 120
    secure_cookies: bool = False

    @classmethod
    def from_env(cls) -> "Config":
        password = os.environ.get("DASHBOARD_PASSWORD", "")
        if len(password) < 10:
            raise SystemExit("Set DASHBOARD_PASSWORD to at least 10 characters.")
        api_id = os.environ.get("TELEGRAM_API_ID", "").strip()
        if api_id and not api_id.isdigit():
            raise SystemExit("TELEGRAM_API_ID must be a number.")
        return cls(
            api_id=int(api_id) if api_id else None,
            api_hash=os.environ.get("TELEGRAM_API_HASH", "").strip(),
            password=password,
            data_dir=Path(os.environ.get("DATA_DIR", "data")),
            poll_seconds=max(60, int(os.environ.get("POLL_SECONDS") or 120)),
            secure_cookies=bool(os.environ.get("RAILWAY_ENVIRONMENT_ID")),
        )

    @property
    def telegram_ready(self) -> bool:
        return bool(self.api_id and self.api_hash)

    def cookie_secret(self) -> str:
        """Stable across restarts; changing the password signs everyone out."""
        path = self.data_dir / "cookie.key"
        if not path.exists():
            path.touch(mode=0o600)
            path.write_text(secrets.token_hex(32))
        return hashlib.sha256((path.read_text() + self.password).encode()).hexdigest()
