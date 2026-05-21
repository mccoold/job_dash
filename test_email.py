"""
test_email.py — Diagnose IMAP connection issues
"""
import imaplib
import os
from pathlib import Path

# Load .env if present
env_file = Path(__file__).parent / ".env"
if env_file.exists():
    with open(env_file) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                os.environ.setdefault(k.strip(), v.strip())

address  = os.environ.get("EMAIL_ADDRESS", "").strip()
password = os.environ.get("EMAIL_PASSWORD", "").strip()

# Show any hidden characters in the password bytes
raw_bytes = password.encode()
has_hidden = any(b < 32 or b > 126 for b in raw_bytes)

print(f"Address  : {address}")
print(f"Password : {'*' * len(password)} ({len(password)} chars)")
print(f"Has hidden/control chars: {has_hidden}")
if has_hidden:
    print(f"  Raw bytes: {raw_bytes}")
print()

servers = [
    ("imap-mail.outlook.com", 993),
    ("outlook.office365.com", 993),
]

for server, port in servers:
    print(f"Trying {server}:{port} ...")
    try:
        imap = imaplib.IMAP4_SSL(server, port)
        print(f"  Connected OK")
        try:
            imap.login(address, password)
            print(f"  Login OK!")
            imap.logout()
        except imaplib.IMAP4.error as e:
            print(f"  Login FAILED: {e}")
    except Exception as e:
        print(f"  Connection FAILED: {e}")
    print()
