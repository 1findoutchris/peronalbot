# peronalbot

A private dashboard for the public Telegram channels you choose. It reads each
channel's web page (`t.me/s/name`), so it needs no Telegram account, login or keys.

It cannot read private channels, groups, or channels without a public web page.

## Copy to a group or channel

Under **Copy posts**, connect a bot made with BotFather, choose a group it is
in or a channel where it is an admin, and tick channels. New posts are sent there with links, email addresses and
@names removed. Text inside pictures cannot be changed. Polls are left out, and
channels whose owner has turned off copying are refused.

## Settings

| Variable | Needed | Meaning |
|---|---|---|
| `DASHBOARD_PASSWORD` | yes | At least 10 characters |
| `DASHBOARD_PASSWORD_TEMPORARY` | no | `1` makes the dashboard ask for a new password first |
| `DATA_DIR` | no | Where data is kept (`/data` in Docker) |
| `POLL_SECONDS` | no | Time between checks, 300 by default, at least 60 |

A password changed in the dashboard replaces `DASHBOARD_PASSWORD`. `DATA_DIR` also holds the bot token. If you forget
it, set `DASHBOARD_PASSWORD` to a new value and redeploy.

## Deploy on Railway

1. Create a service from this repository. It builds from the `Dockerfile`.
2. Attach a volume at `/data`. Without it, every deploy loses your posts.
3. Set `DASHBOARD_PASSWORD` and generate a domain.
4. Open the dashboard and add your channels.

Run only one copy of the service.

## Run locally

```bash
pip install -r requirements-dev.txt
cp .env.example .env   # fill it in
uvicorn app.main:create_app --factory --env-file .env
```

Tests: `python -m pytest`
