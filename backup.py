"""Manual MongoDB backup: python3 backup.py (also runs daily 03:00 inside the bot)."""
import os
os.environ.setdefault('BOT_TOKEN', 'backup-only')
os.environ.setdefault('ADMIN_PASSWORD', 'backup-only')
import features
if __name__ == '__main__':
    print(features.backup_mongo())
