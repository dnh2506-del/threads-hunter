import sqlite3
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BASE_DIR / "hunter.db"


class Storage:
    """SQLite storage for deduplicating scanned posts across platforms."""

    def __init__(self, db_path: Path | str = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self._init_db()

    def _init_db(self) -> None:
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                platform TEXT NOT NULL,
                post_id TEXT NOT NULL,
                author TEXT,
                content TEXT,
                url TEXT,
                likes INTEGER DEFAULT 0,
                category TEXT,
                matched_keywords TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                sent INTEGER DEFAULT 0,
                UNIQUE(platform, post_id)
            )
            """
        )
        cols = {row[1] for row in self.conn.execute("PRAGMA table_info(posts)")}
        if "sent" not in cols:
            self.conn.execute("ALTER TABLE posts ADD COLUMN sent INTEGER DEFAULT 0")
        self.conn.commit()

    def is_seen(self, platform: str, post_id: str) -> bool:
        cur = self.conn.execute(
            "SELECT 1 FROM posts WHERE platform = ? AND post_id = ? LIMIT 1",
            (platform, post_id),
        )
        return cur.fetchone() is not None

    def save_post(self, post: dict[str, Any]) -> bool:
        """Insert a post; returns True if new, False if already stored."""
        keywords = post.get("matched_keywords") or []
        keywords_str = ", ".join(keywords) if isinstance(keywords, list) else str(keywords)

        cur = self.conn.execute(
            """
            INSERT OR IGNORE INTO posts (
                platform, post_id, author, content, url, likes, category, matched_keywords
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                post.get("platform", "threads"),
                post["post_id"],
                post.get("author", ""),
                post.get("content", ""),
                post.get("url", ""),
                int(post.get("likes", 0)),
                post.get("category", ""),
                keywords_str,
            ),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def get_recent_posts(
        self, limit: int = 20, platform: str | None = None
    ) -> list[dict[str, Any]]:
        if platform:
            cur = self.conn.execute(
                "SELECT * FROM posts WHERE platform = ? ORDER BY id DESC LIMIT ?",
                (platform, limit),
            )
        else:
            cur = self.conn.execute(
                "SELECT * FROM posts ORDER BY id DESC LIMIT ?",
                (limit,),
            )
        return [dict(row) for row in cur.fetchall()]

    def query_posts(
        self,
        kind: str = "all",
        search: str = "",
        platform: str = "threads",
        limit: int = 500,
        sort: str = "latest",
    ) -> list[dict[str, Any]]:
        """kind: all | viral | pain. Search matches content, author, keywords."""
        sql = "SELECT * FROM posts WHERE platform = ?"
        params: list[Any] = [platform]
        if kind == "viral":
            sql += " AND category LIKE '%VIRAL%'"
        elif kind == "pain":
            sql += " AND category LIKE '%ĐAU%'"
        cleaned_search = search.strip().lstrip("@")
        if cleaned_search:
            like = f"%{cleaned_search}%"
            sql += " AND (content LIKE ? OR author LIKE ? OR matched_keywords LIKE ?)"
            params += [like, like, like]
        order = "likes DESC, id DESC" if sort == "likes" else "id DESC"
        sql += f" ORDER BY {order} LIMIT ?"
        params.append(limit)
        return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def stats(self, platform: str = "threads") -> dict[str, int]:
        row = self.conn.execute(
            """
            SELECT COUNT(*) AS total,
                   COALESCE(SUM(category LIKE '%VIRAL%'), 0) AS viral,
                   COALESCE(SUM(category LIKE '%ĐAU%'), 0) AS pain,
                   COALESCE(SUM(sent = 1), 0) AS sent
            FROM posts WHERE platform = ?
            """,
            (platform,),
        ).fetchone()
        return {k: int(row[k]) for k in row.keys()}

    def get_post(self, row_id: int) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM posts WHERE id = ?", (row_id,)).fetchone()
        return dict(row) if row else None

    def mark_sent_by_post_id(self, platform: str, post_id: str) -> None:
        self.conn.execute(
            "UPDATE posts SET sent = 1 WHERE platform = ? AND post_id = ?",
            (platform, post_id),
        )
        self.conn.commit()

    def mark_sent(self, row_id: int) -> None:
        self.conn.execute("UPDATE posts SET sent = 1 WHERE id = ?", (row_id,))
        self.conn.commit()

    def delete_post(self, row_id: int) -> bool:
        cur = self.conn.execute("DELETE FROM posts WHERE id = ?", (row_id,))
        self.conn.commit()
        return cur.rowcount > 0

    def delete_all(self, platform: str = "threads") -> int:
        cur = self.conn.execute("DELETE FROM posts WHERE platform = ?", (platform,))
        self.conn.commit()
        return cur.rowcount

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Storage":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
