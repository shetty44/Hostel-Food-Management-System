# Hostel Mess Management

Students book meals and get a QR code; the manager scans it to serve, plans the kitchen and sees charts.

## Run it (any computer)
- **Windows:** double-click `start.bat` (first run creates the virtual environment and installs packages).
- **Mac / Linux / Raspberry Pi:** `./start.sh`
- **Docker:** `docker compose up -d --build`

Then open http://localhost:5000 (students) or http://localhost:5000/admin (manager).
Phones on the same Wi-Fi can use `http://<this-computer's-IP>:5000`.

Copy `.env.example` to `.env` to change settings (timezone, booking cut-off, backups, HTTPS flags).
See **DEPLOY.md** for putting it on a real server, HTTPS, and backups.

## First login
Demo accounts: students `S101` to `S105` / `1234`, manager `admin` / `admin123`.
Everyone on a demo or reset password is forced to choose a new one (6+ characters) at first login.
**Can't log in?** Run `python reset_password.py` (lists users) or `python reset_password.py admin` (resets admin to `admin123`). Use the *Admin login* tab for `admin`, the *Student login* tab for `S101`.
Already have a `mess.db`? Drop it in this folder. It is upgraded automatically on first start.

## What's inside
**Students:** weekly menu with average ratings, book / cancel, mark days away, QR code, rate meals, installable on the phone home screen, dark mode.
**Manager:**
- *Serve meals*: scan QR or enter manually.
- *Kitchen*: plates to cook per dish for any day (bookings + guest meals), students not yet booked, printable. Add guest meals here.
- *Edit menu*: set dishes; close the mess on holidays (cancels bookings, blocks new ones).
- *Reports*: charts, plus CSV downloads (dish report, monthly meals per student for billing).
- *Students*: add one, import a CSV, reset passwords, disable or enable accounts.
- *System*: backups (automatic + on demand + download) and an activity log.

## Security notes
Passwords are hashed; 5 wrong tries lock an ID for a minute; disabled accounts are logged out immediately;
login cookies are HTTP-only; the signing key is generated once and stored outside the code; security headers are set.

Third-party code: `static/html5-qrcode.min.js` (Apache-2.0, licence in `static/`).
