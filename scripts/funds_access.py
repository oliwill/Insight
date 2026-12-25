"""在 Web 服务宿主机签发或撤销某用户的只读凭据。"""
import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import os
from pathlib import Path
import secrets
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from web import db


def issue(user_id, path=None, days=30):
    if not 1 <= days <= 365:
        raise ValueError("有效期应为 1 至 365 天")
    with closing(db.get_conn()) as conn, conn:
        if path is None:
            conn.execute("DELETE FROM fund_read_tokens WHERE user_id=?", (user_id,))
            return
        path = Path(path).expanduser().resolve()
        if path.is_relative_to(ROOT):
            raise ValueError("请使用仓库外的私人目录")
        secret = secrets.token_urlsafe(40)
        expires = datetime.now(timezone.utc) + timedelta(days=days)
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as f:
            f.write(secret)
        conn.execute("INSERT OR REPLACE INTO fund_read_tokens(user_id,digest,expires_at) VALUES(?,?,?)",
                     (user_id, sha256(secret.encode()).hexdigest(), expires.isoformat()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user-email", required=True)
    parser.add_argument("--days", default=30, type=int)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--token-file")
    mode.add_argument("--revoke", action="store_true")
    args = parser.parse_args()
    db.init_db()
    user = db.get_user_by_email(args.user_email)
    if user is None:
        parser.error("未找到该用户")
    issue(user["id"], args.token_file, args.days)
    print("只读授权已撤销" if args.revoke else "只读授权已写入文件，旧授权已失效")


if __name__ == "__main__":
    main()
