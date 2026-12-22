"""Create the first Telegram session string (for SESSION_STRING in .env).

Run once:  python gen_session.py
Use a dedicated Telegram account, not your personal one. Keep the output secret.
"""
from pyrogram import Client

api_id = int(input("API_ID: ").strip())
api_hash = input("API_HASH: ").strip()

with Client("gen_session", api_id=api_id, api_hash=api_hash, in_memory=True) as app:
    print("\nSESSION_STRING=" + app.export_session_string())
