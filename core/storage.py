import json
import sqlite3
from datetime import datetime, timezone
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

        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS web_audits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                audit_id TEXT NOT NULL UNIQUE,
                url TEXT NOT NULL,
                final_url TEXT,
                http_status INTEGER DEFAULT 0,
                load_time_ms INTEGER DEFAULT 0,
                health_score INTEGER DEFAULT 0,
                critical_count INTEGER DEFAULT 0,
                warning_count INTEGER DEFAULT 0,
                passed_count INTEGER DEFAULT 0,
                mobile_overflow INTEGER DEFAULT 0,
                screenshot_url TEXT,
                desktop_screenshot_path TEXT DEFAULT '',
                report_json TEXT,
                visual_review_json TEXT DEFAULT '',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        audit_cols = {
            row[1] for row in self.conn.execute("PRAGMA table_info(web_audits)")
        }
        if "desktop_screenshot_path" not in audit_cols:
            self.conn.execute(
                "ALTER TABLE web_audits ADD COLUMN desktop_screenshot_path TEXT DEFAULT ''"
            )
        if "visual_review_json" not in audit_cols:
            self.conn.execute(
                "ALTER TABLE web_audits ADD COLUMN visual_review_json TEXT DEFAULT ''"
            )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS document_extractions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT NOT NULL,
                file_type TEXT NOT NULL,
                doc_mode TEXT NOT NULL,
                doc_status TEXT DEFAULT 'Hợp lệ',
                batch_id TEXT DEFAULT '',
                batch_name TEXT DEFAULT '',
                title TEXT,
                summary TEXT,
                fields_json TEXT,
                items_json TEXT,
                model_used TEXT,
                warnings_json TEXT DEFAULT '[]',
                needs_review INTEGER DEFAULT 0,
                invoice_key TEXT DEFAULT '',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        doc_cols = {
            row[1]
            for row in self.conn.execute("PRAGMA table_info(document_extractions)")
        }
        if "doc_status" not in doc_cols:
            self.conn.execute(
                "ALTER TABLE document_extractions ADD COLUMN doc_status TEXT DEFAULT 'Hợp lệ'"
            )
        if "batch_id" not in doc_cols:
            self.conn.execute(
                "ALTER TABLE document_extractions ADD COLUMN batch_id TEXT DEFAULT ''"
            )
        if "batch_name" not in doc_cols:
            self.conn.execute(
                "ALTER TABLE document_extractions ADD COLUMN batch_name TEXT DEFAULT ''"
            )
        if "warnings_json" not in doc_cols:
            try:
                self.conn.execute(
                    "ALTER TABLE document_extractions ADD COLUMN warnings_json TEXT DEFAULT '[]'"
                )
            except sqlite3.OperationalError:
                pass
        if "needs_review" not in doc_cols:
            try:
                self.conn.execute(
                    "ALTER TABLE document_extractions ADD COLUMN needs_review INTEGER DEFAULT 0"
                )
            except sqlite3.OperationalError:
                pass
        if "invoice_key" not in doc_cols:
            try:
                self.conn.execute(
                    "ALTER TABLE document_extractions ADD COLUMN invoice_key TEXT DEFAULT ''"
                )
            except sqlite3.OperationalError:
                pass
        try:
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_documents_invoice_key ON document_extractions(invoice_key)"
            )
        except sqlite3.OperationalError:
            pass
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tiktok_videos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                video_id TEXT NOT NULL UNIQUE,
                author TEXT,
                description TEXT,
                video_url TEXT,
                likes INTEGER DEFAULT 0,
                comments_count INTEGER DEFAULT 0,
                views_text TEXT,
                is_viral INTEGER DEFAULT 0,
                is_pain_point INTEGER DEFAULT 0,
                sent_to_telegram INTEGER DEFAULT 0,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS generated_videos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT NOT NULL UNIQUE,
                title TEXT,
                voice TEXT,
                model_used TEXT,
                voice_script TEXT,
                slides_json TEXT,
                duration_sec REAL DEFAULT 0,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        # Migration an toàn cho DB cũ: thêm cột storyboard_json nếu chưa có.
        cols = {row[1] for row in self.conn.execute("PRAGMA table_info(generated_videos)").fetchall()}
        if "storyboard_json" not in cols:
            self.conn.execute("ALTER TABLE generated_videos ADD COLUMN storyboard_json TEXT")
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ceo_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                attachments_json TEXT DEFAULT '[]',
                steps_json TEXT DEFAULT '[]',
                artifacts_json TEXT DEFAULT '[]',
                model_used TEXT DEFAULT '',
                created_at TEXT NOT NULL
            )
            """
        )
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

    # ---- Web Audits (QA Web Auditor) ----
    def save_audit(self, result: dict[str, Any]) -> int:
        summary = result.get("summary") or {}
        cur = self.conn.execute(
            """
            INSERT INTO web_audits (
                audit_id, url, final_url, http_status, load_time_ms,
                health_score, critical_count, warning_count, passed_count,
                mobile_overflow, screenshot_url, desktop_screenshot_path, report_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                result["audit_id"],
                result["url"],
                result.get("final_url", result["url"]),
                int(result.get("http_status", 0)),
                int(result.get("load_time_ms", 0)),
                int(result.get("health_score", 0)),
                int(summary.get("critical_count", len(result.get("critical") or []))),
                int(summary.get("warning_count", len(result.get("warning") or []))),
                int(summary.get("passed_count", len(result.get("passed") or []))),
                1 if result.get("mobile_overflow") else 0,
                result.get("screenshot_url", ""),
                result.get("desktop_screenshot_url", ""),
                json.dumps(result, ensure_ascii=False),
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def get_audit_by_audit_id(self, audit_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM web_audits WHERE audit_id = ?", (audit_id,)
        ).fetchone()
        return dict(row) if row else None

    def save_visual_review(self, row_id: int, review: dict[str, Any]) -> None:
        self.conn.execute(
            "UPDATE web_audits SET visual_review_json = ? WHERE id = ?",
            (json.dumps(review, ensure_ascii=False), row_id),
        )
        self.conn.commit()

    def list_audits(self, limit: int = 50) -> list[dict[str, Any]]:
        cur = self.conn.execute(
            "SELECT * FROM web_audits ORDER BY id DESC LIMIT ?",
            (limit,),
        )
        return [dict(r) for r in cur.fetchall()]

    def get_audit(self, row_id: int) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM web_audits WHERE id = ?", (row_id,)
        ).fetchone()
        return dict(row) if row else None

    def delete_audit(self, row_id: int) -> dict[str, Any] | None:
        row = self.get_audit(row_id)
        if not row:
            return None
        self.conn.execute("DELETE FROM web_audits WHERE id = ?", (row_id,))
        self.conn.commit()
        return row

    def clear_audits(self) -> list[dict[str, Any]]:
        rows = [
            dict(r)
            for r in self.conn.execute(
                "SELECT audit_id, screenshot_url, desktop_screenshot_path FROM web_audits"
            ).fetchall()
        ]
        self.conn.execute("DELETE FROM web_audits")
        self.conn.commit()
        return rows

    def audit_stats(self) -> dict[str, int]:
        row = self.conn.execute(
            """
            SELECT COUNT(*) AS total,
                   COALESCE(ROUND(AVG(health_score)), 0) AS avg_score,
                   COALESCE(SUM(critical_count), 0) AS critical,
                   COALESCE(SUM(warning_count), 0) AS warning
            FROM web_audits
            """
        ).fetchone()
        return {k: int(row[k]) for k in row.keys()}

    # ---- Document AI (document_extractions) ----
    def find_duplicate_invoice(self, invoice_key: str) -> dict[str, Any] | None:
        key = str(invoice_key or "").strip()
        if not key:
            return None
        row = self.conn.execute(
            "SELECT * FROM document_extractions WHERE invoice_key = ? ORDER BY id DESC LIMIT 1",
            (key,),
        ).fetchone()
        return dict(row) if row else None

    def save_document(self, doc: dict[str, Any]) -> int:
        invoice_key = str(doc.get("invoice_key") or "").strip()
        if not invoice_key and doc.get("doc_mode") == "invoice":
            from platforms.document_ai import build_invoice_key

            invoice_key = build_invoice_key(doc.get("fields") or {})
        cur = self.conn.execute(
            """
            INSERT INTO document_extractions (
                filename, file_type, doc_mode, doc_status, batch_id, batch_name,
                title, summary, fields_json, items_json, model_used, warnings_json, needs_review, invoice_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                doc["filename"],
                doc["file_type"],
                doc["doc_mode"],
                doc.get("doc_status", "Hợp lệ"),
                doc.get("batch_id", ""),
                doc.get("batch_name", ""),
                doc.get("title", ""),
                doc.get("summary", ""),
                json.dumps(doc.get("fields") or {}, ensure_ascii=False),
                json.dumps(doc.get("items") or [], ensure_ascii=False),
                doc.get("model_used", ""),
                json.dumps(doc.get("warnings") or [], ensure_ascii=False),
                1 if doc.get("needs_review") else 0,
                invoice_key,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def delete_batch_documents(self, batch_id: str) -> int:
        cur = self.conn.execute(
            "DELETE FROM document_extractions WHERE batch_id = ?", (batch_id,)
        )
        self.conn.commit()
        return cur.rowcount

    def get_documents_by_ids(self, doc_ids: list[int]) -> list[dict[str, Any]]:
        if not doc_ids:
            return []
        placeholders = ",".join("?" for _ in doc_ids)
        cur = self.conn.execute(
            f"SELECT * FROM document_extractions WHERE id IN ({placeholders}) ORDER BY id ASC",
            doc_ids,
        )
        return [dict(r) for r in cur.fetchall()]

    def list_documents(self, limit: int = 50) -> list[dict[str, Any]]:
        cur = self.conn.execute(
            "SELECT * FROM document_extractions ORDER BY id DESC LIMIT ?",
            (limit,),
        )
        return [dict(r) for r in cur.fetchall()]

    def get_document(self, row_id: int) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM document_extractions WHERE id = ?", (row_id,)
        ).fetchone()
        return dict(row) if row else None

    def delete_document(self, row_id: int) -> bool:
        cur = self.conn.execute(
            "DELETE FROM document_extractions WHERE id = ?", (row_id,)
        )
        self.conn.commit()
        return cur.rowcount > 0

    def clear_documents(self) -> int:
        cur = self.conn.execute("DELETE FROM document_extractions")
        self.conn.commit()
        return cur.rowcount

    def document_stats(self) -> dict[str, int]:
        row = self.conn.execute(
            """
            SELECT COUNT(*) AS total,
                   COALESCE(SUM(doc_mode = 'invoice'), 0) AS invoice,
                   COALESCE(SUM(doc_mode = 'cv'), 0) AS cv,
                   COALESCE(SUM(doc_mode = 'general'), 0) AS general
            FROM document_extractions
            """
        ).fetchone()
        return {k: int(row[k]) for k in row.keys()}

    # ---- TikTok (tiktok_videos) ----
    def save_tiktok_video(self, v: dict[str, Any]) -> bool:
        """Insert a video; returns True if new, False if already stored."""
        cur = self.conn.execute(
            """
            INSERT OR IGNORE INTO tiktok_videos (
                video_id, author, description, video_url, likes, comments_count,
                views_text, is_viral, is_pain_point
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                v["video_id"],
                v.get("author", ""),
                v.get("description", ""),
                v.get("video_url", ""),
                int(v.get("likes", 0)),
                int(v.get("comments_count", 0)),
                v.get("views_text", ""),
                1 if v.get("is_viral") else 0,
                1 if v.get("is_pain_point") else 0,
            ),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def query_tiktok_videos(
        self, kind: str = "all", search: str = "", sort: str = "newest", limit: int = 500
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM tiktok_videos WHERE 1=1"
        params: list[Any] = []
        if kind == "viral":
            sql += " AND is_viral = 1"
        elif kind == "pain":
            sql += " AND is_pain_point = 1"
        text = search.strip()
        if text.startswith("@"):
            sql += " AND author LIKE ?"
            params.append(f"%{text.lstrip('@')}%")
        elif text:
            like = f"%{text}%"
            sql += " AND (description LIKE ? OR author LIKE ?)"
            params += [like, like]
        order = "likes DESC, id DESC" if sort == "likes" else "id DESC"
        sql += f" ORDER BY {order} LIMIT ?"
        params.append(limit)
        return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def tiktok_stats(self) -> dict[str, int]:
        row = self.conn.execute(
            """
            SELECT COUNT(*) AS total,
                   COALESCE(SUM(is_viral = 1), 0) AS viral,
                   COALESCE(SUM(is_pain_point = 1), 0) AS pain,
                   COALESCE(SUM(sent_to_telegram = 1), 0) AS sent
            FROM tiktok_videos
            """
        ).fetchone()
        return {k: int(row[k]) for k in row.keys()}

    def get_tiktok_video(self, row_id: int) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM tiktok_videos WHERE id = ?", (row_id,)).fetchone()
        return dict(row) if row else None

    def mark_tiktok_sent(self, row_id: int) -> None:
        self.conn.execute("UPDATE tiktok_videos SET sent_to_telegram = 1 WHERE id = ?", (row_id,))
        self.conn.commit()

    def mark_tiktok_sent_by_video_id(self, video_id: str) -> None:
        self.conn.execute(
            "UPDATE tiktok_videos SET sent_to_telegram = 1 WHERE video_id = ?", (video_id,)
        )
        self.conn.commit()

    def delete_tiktok_video(self, row_id: int) -> bool:
        cur = self.conn.execute("DELETE FROM tiktok_videos WHERE id = ?", (row_id,))
        self.conn.commit()
        return cur.rowcount > 0

    def clear_tiktok_videos(self) -> int:
        cur = self.conn.execute("DELETE FROM tiktok_videos")
        self.conn.commit()
        return cur.rowcount

    # ---- Video Studio (generated_videos) ----
    def save_video(self, v: dict[str, Any]) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO generated_videos (
                filename, title, voice, model_used, voice_script, slides_json, duration_sec, storyboard_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                v["filename"],
                v.get("title", ""),
                v.get("voice", ""),
                v.get("model_used", ""),
                v.get("voice_script", ""),
                json.dumps(v.get("slides") or [], ensure_ascii=False),
                float(v.get("duration", 0)),
                json.dumps(v.get("storyboard"), ensure_ascii=False) if v.get("storyboard") else None,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def list_videos(self, limit: int = 50) -> list[dict[str, Any]]:
        cur = self.conn.execute("SELECT * FROM generated_videos ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in cur.fetchall()]

    def get_video(self, row_id: int) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM generated_videos WHERE id = ?", (row_id,)).fetchone()
        return dict(row) if row else None

    def delete_video(self, row_id: int) -> dict[str, Any] | None:
        row = self.get_video(row_id)
        if not row:
            return None
        self.conn.execute("DELETE FROM generated_videos WHERE id = ?", (row_id,))
        self.conn.commit()
        return row

    def clear_videos(self) -> int:
        cur = self.conn.execute("DELETE FROM generated_videos")
        self.conn.commit()
        return cur.rowcount

    # ---- CEO AI Chat History (ceo_messages) ----
    def add_ceo_message(
        self,
        role: str,
        content: str,
        attachments: list[dict[str, Any]] | None = None,
        steps: list[dict[str, Any]] | None = None,
        artifacts: list[dict[str, Any]] | None = None,
        model_used: str = "",
        created_at: str | None = None,
    ) -> int:
        """Store a CEO AI chat message; attachments strictly retain name and size metadata only."""
        safe_role = "assistant" if role == "assistant" else "user"
        safe_attachments: list[dict[str, Any]] = []
        for att in attachments or []:
            if not isinstance(att, dict):
                continue
            name = str(att.get("name") or "").strip()[:255]
            if not name:
                continue
            try:
                size_val = max(0, int(att.get("size") or 0))
            except (TypeError, ValueError):
                size_val = 0
            safe_attachments.append({"name": name, "size": size_val})

        ts = created_at or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        cur = self.conn.execute(
            """
            INSERT INTO ceo_messages (
                role, content, attachments_json, steps_json, artifacts_json, model_used, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                safe_role,
                str(content or ""),
                json.dumps(safe_attachments, ensure_ascii=False),
                json.dumps(list(steps or []), ensure_ascii=False),
                json.dumps(list(artifacts or []), ensure_ascii=False),
                str(model_used or "")[:120],
                ts,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def list_ceo_messages(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return latest CEO AI chat messages ordered chronologically (oldest -> newest)."""
        try:
            safe_limit = max(1, min(int(limit or 50), 200))
        except (TypeError, ValueError):
            safe_limit = 50
        cur = self.conn.execute(
            """
            SELECT * FROM (
                SELECT * FROM ceo_messages ORDER BY id DESC LIMIT ?
            ) ORDER BY id ASC
            """,
            (safe_limit,),
        )
        return [dict(r) for r in cur.fetchall()]

    def clear_ceo_messages(self) -> int:
        """Delete only CEO AI chat messages, leaving all other tables untouched."""
        cur = self.conn.execute("DELETE FROM ceo_messages")
        self.conn.commit()
        return cur.rowcount

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Storage":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
