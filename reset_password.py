"""Reset a login password from the command line (works even if you are locked out).

Usage:
  python reset_password.py                 -> list all accounts
  python reset_password.py admin           -> set admin back to  admin123
  python reset_password.py S101            -> set S101 back to   1234
  python reset_password.py admin MyNewPass -> set a password of your choice
The user must choose a new password at next login. Stop nothing: the app can keep running.
"""
import os, sys, sqlite3
os.environ.setdefault("PYTHONIOENCODING", "utf-8")
import app as m  # reuses .env / DATA_DIR so it finds the same mess.db
from werkzeug.security import generate_password_hash

con = sqlite3.connect(m.DB)
if len(sys.argv) < 2:
    print("Database:", m.DB)
    for uid, name, role, active in con.execute("SELECT id,name,role,active FROM users ORDER BY role DESC,id"):
        print(f"  {uid:12} {name:25} {role:8} {'active' if active else 'DISABLED'}")
    sys.exit(0)
uid = sys.argv[1]
row = con.execute("SELECT id,role FROM users WHERE UPPER(id)=UPPER(?)", (uid,)).fetchone()
if not row: sys.exit(f"No user '{uid}' in {m.DB}. Run without arguments to list users.")
pw = sys.argv[2] if len(sys.argv) > 2 else ("admin123" if row[1] == "manager" else "1234")
con.execute("UPDATE users SET password=?, must_change=1, active=1 WHERE id=?", (generate_password_hash(pw), row[0]))
con.commit()
m.FAILS.clear()
print(f"OK: '{row[0]}' password is now '{pw}' (account enabled; must change it at next login).")
print("If the app shows 'Too many wrong attempts', wait 60 seconds or restart it.")
