# peronalbot

A private dashboard for the Telegram channels you choose. It reads them through
your own Telegram account and never sends messages.

## Settings

| Variable | Needed | Meaning |
|---|---|---|
| `TELEGRAM_API_ID`, `TELEGRAM_API_HASH` | no | From https://my.telegram.org → API development tools. Can be entered in the dashboard under Settings instead |
| `DASHBOARD_PASSWORD` | yes | At least 10 characters |
| `DASHBOARD_PASSWORD_TEMPORARY` | no | `1` makes the dashboard ask for a new password first |
| `DATA_DIR` | no | Where data is kept (`/data` in Docker) |
| `POLL_SECONDS` | no | Time between checks, 120 by default, at least 60 |

A password changed in the dashboard replaces `DASHBOARD_PASSWORD`. If you forget
it, set `DASHBOARD_PASSWORD` to a new value and redeploy.

Keep these out of Git. `DATA_DIR` also holds keys entered in the dashboard and
your Telegram login (`telegram.session`): anyone who has that file can use your account.

## Deploy on Railway

1. Create a service from this repository. It builds from the `Dockerfile`.
2. Attach a volume at `/data`. Without it, every deploy loses your login and posts.
3. Set the variables above and generate a domain.
4. Open the dashboard, connect Telegram, and choose your channels.

Run only one copy of the service.

## Run locally

```bash
pip install -r requirements-dev.txt
cp .env.example .env   # fill it in
uvicorn app.main:create_app --factory --env-file .env
```

Tests: `python -m pytest`
