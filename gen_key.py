"""Print a new ENCRYPTION_KEY for the .env file."""
from cryptography.fernet import Fernet

print(Fernet.generate_key().decode())
