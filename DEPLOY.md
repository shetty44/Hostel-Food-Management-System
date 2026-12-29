# Deploying Hostel Mess

## 1. Pick where it runs

| Option | Good for | Notes |
|---|---|---|
| A PC or Raspberry Pi in the hostel office | Most hostels | Free. Works on hostel Wi-Fi. Data stays on campus. |
| A cloud host (Render, Railway, Fly.io, a small VPS) | Access from anywhere | Needs a **persistent disk/volume** for `DATA_DIR`, or the database is lost on redeploy. Check each provider's current free tier and storage rules. |

The app is a single process with a SQLite file. Run **one instance** only (the automatic backup thread lives in that process).

## 2. Start it

**Plain Python (Windows):** double-click `start.bat`. **Linux/Pi:** `./start.sh`.
**Keep it running on a Pi/Linux server:** edit paths and user in `hostel-mess.service`, then
`sudo cp hostel-mess.service /etc/systemd/system/ && sudo systemctl enable --now hostel-mess`.
**Docker:** `docker compose up -d --build` (data lives in the `mess-data` volume). Not tested in the environment this was built in, so run `docker compose logs` if it does not come up.
**Cloud with a Procfile (Render/Railway style):** start command `python app.py`, set the env vars below, mount a disk and point `DATA_DIR` at it.

## 3. Settings (`.env` or environment variables)
See `.env.example`. The important ones:
- `TZ` your timezone. Booking cut-off uses the server clock. (Windows ignores `TZ` and uses the system clock, so set the PC's clock correctly.)
- `SECRET_KEY` optional locally (auto-generated and saved). Set it explicitly on hosts that wipe the disk, otherwise everyone is logged out after each redeploy.
- `DATA_DIR` where `mess.db`, `backups/` and `logs/` live.
- `COOKIE_SECURE=1` and `BEHIND_PROXY=1` once you are behind HTTPS and a proxy.

## 4. HTTPS (needed for the phone camera scanner)
Browsers only allow camera access on `https://` pages (or `localhost`). Options:
- **Manager scans on the server PC itself** at `http://localhost:5000` with a webcam. No HTTPS needed.
- **Cloudflare Tunnel:** `cloudflared tunnel --url http://localhost:5000` gives a temporary https address with no account; a permanent address needs a Cloudflare account and a domain. Follow Cloudflare's current docs.
- **Caddy** on a server with a domain: a two-line `Caddyfile` (`mess.example.com { reverse_proxy localhost:5000 }`) gets and renews a certificate automatically.
- **Cloud hosts** (Render, Railway, Fly.io) give you HTTPS by default.

After HTTPS works, set `COOKIE_SECURE=1` and `BEHIND_PROXY=1` and restart.
If the camera still cannot be used, the manual "Student ID + meal" box on *Serve meals* always works.

## 5. Backups and recovery
- A backup is made every `BACKUP_HOURS` (default 24) and the newest `BACKUP_KEEP` (default 14) are kept in `backups/`.
- *System* tab: **Back up now**, and download any backup. Keep a copy **off** the machine (USB stick or cloud drive) now and then.
- **Restore:** stop the app, replace `mess.db` with a backup file (rename it to `mess.db`, delete `mess.db-wal` and `mess.db-shm` if present), start the app.

## 6. Before the first real day
1. Log in as `admin`, set your own password.
2. *Students* tab: import the hostel's list (CSV `id,name`), download the generated passwords file, hand them out. Each student must change theirs at first login.
3. *Edit menu*: set the week; use *Edit menu → Mess closed days* for holidays.
4. Disable or delete the demo students S101 to S105 (use Disable) if they are not real.
5. Check `http://<host>:5000/healthz` returns `{"status":"ok"}`. Point any uptime monitor at it.

## 7. Logs and troubleshooting
- `logs/app.log` has errors and failed logins. The *System* tab shows who did what.
- Forgot the admin password: stop the app and run
  `python -c "import sqlite3;from werkzeug.security import generate_password_hash as g;c=sqlite3.connect('mess.db');c.execute('UPDATE users SET password=?,must_change=1 WHERE id=\"admin\"',(g('TempPass123'),));c.commit()"`
  then log in with `TempPass123` and choose a new password.
- Students cannot reach it from their phones: use `HOST=0.0.0.0`, the PC's local IP, and allow port 5000 through the firewall.
