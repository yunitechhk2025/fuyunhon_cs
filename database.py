import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional

import bcrypt

from batch_rules import batch_query, exact_code, factory_reply, faq_blocked

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("DB_DIR", str(BASE_DIR / "data")))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "qa.db"


@contextmanager
def get_conn():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _add_column_if_missing(conn: sqlite3.Connection, table: str, column: str, coltype: str) -> None:
    existing = [row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {coltype}")


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS agents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                display_name TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'agent',
                created_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS conversations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                question TEXT NOT NULL,
                mode_used TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                ai_suggested_answer TEXT,
                match_score REAL,
                final_answer TEXT,
                claimed_by INTEGER,
                claimed_by_name TEXT,
                answered_by INTEGER,
                answered_by_name TEXT,
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            -- 客户端聊天记录明细：客户端每显示一条消息气泡就落库一行，刷新页面时按原样
            -- 逐条重放。conversations 表每条对话只存一行"最终状态"（最终的问题、最终留的
            -- 邮箱等），刷新恢复时如果只靠它"推演"聊天记录，转人工这类多步流程的过程性
            -- 消息（"好的，请您简单描述…"、"人工客服正忙，留下你的邮箱…"等）就会丢失或者
            -- 措辞对不上，看起来像换了一个界面。sort_key 是排序键（不用自增 id 排序，因为
            -- "人工客服正忙"这类提示是延迟插在自己所属提问后面的，落库时间晚于排在它后面
            -- 的消息）；kind 标记气泡类型，刷新重放时据此决定渲染成静态文字还是重新挂上
            -- 可交互的表单/轮询（见 static/index.html 的 restoreHistory）。
            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                conversation_id INTEGER,
                role TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'text',
                content TEXT NOT NULL DEFAULT '',
                sort_key REAL NOT NULL,
                created_at TEXT DEFAULT (datetime('now'))
            );

            CREATE INDEX IF NOT EXISTS idx_conversations_status ON conversations(status);
            CREATE INDEX IF NOT EXISTS idx_conversations_session ON conversations(session_id);
            CREATE INDEX IF NOT EXISTS idx_chat_messages_session ON chat_messages(session_id, sort_key);

            CREATE TABLE IF NOT EXISTS product_batches (
                product_id TEXT NOT NULL,
                code TEXT NOT NULL,
                made_on TEXT NOT NULL,
                expires_on TEXT NOT NULL CHECK (expires_on > made_on),
                verified_by INTEGER REFERENCES agents(id),
                verified_at TEXT NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (product_id, code)
            );

            -- 题库问答：管理员可在工作台增删改查；启动时若某产品还没有记录，会从 Excel 种子导入。
            CREATE TABLE IF NOT EXISTS faq_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id TEXT NOT NULL,
                serial TEXT NOT NULL DEFAULT '',
                question TEXT NOT NULL,
                answer TEXT NOT NULL,
                shared INTEGER NOT NULL DEFAULT 0,
                sort_order INTEGER NOT NULL DEFAULT 0,
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            );

            CREATE INDEX IF NOT EXISTS idx_faq_items_product ON faq_items(product_id, sort_order, id);
            """
        )

        _add_column_if_missing(conn, "conversations", "batch_lookup", "INTEGER DEFAULT 0")
        # 兼容已部署的旧数据库：补充检索标注字段（是否命中/命中的题库问题与答案）
        _add_column_if_missing(conn, "conversations", "matched", "INTEGER")
        _add_column_if_missing(conn, "conversations", "matched_question", "TEXT")
        _add_column_if_missing(conn, "conversations", "matched_answer", "TEXT")
        # 记录客户端 IP，便于客服工作台展示（分组仍以 session_id 为准，IP 仅作参考）
        _add_column_if_missing(conn, "conversations", "client_ip", "TEXT")
        _add_column_if_missing(conn, "conversations", "auto_send_at", "TEXT")
        # 记录本次提问针对的产品（不同产品各自有独立题库），便于客服区分处理
        _add_column_if_missing(conn, "conversations", "product", "TEXT")
        # 未命中转人工等待超过 10 秒后，客户可主动留下邮箱；客服据此通过邮件回复。
        # 客户没有留邮箱则此字段始终为空，不会触发任何邮件。
        _add_column_if_missing(conn, "conversations", "customer_email", "TEXT")
        # 客户明确说"转人工"之后，还没来得及补充说明具体想咨询的问题（question 字段此时
        # 还是"转人工"这句占位文本）：这个标记为 1；客户提交真正问题后（set_question 里会
        # 自动清零）变成 0。用于客户端刷新页面恢复历史记录时，判断这条对话是应该继续显示
        # "请描述您的问题"这个输入框，还是显示"已收到您的问题…"这类等待提示——否则刷新后
        # 客户会永久失去补充问题的入口，只能看到一句不会再变化的等待语。
        _add_column_if_missing(conn, "conversations", "awaiting_transfer_details", "INTEGER DEFAULT 0")
        # 跟 awaiting_transfer_details 不同：这个标记客户提交完问题后不会被清零，会一直保留，
        # 用来记住"这条对话最初是客户主动说'转人工'触发的"，而不是题库未命中被动转过来的。
        # 客户端刷新页面恢复历史记录时要据此选择正确的确认话术（"已将您的问题…更新给人工
        # 客服"而不是"已收到您的问题，正在为您转接人工客服"），否则刷新后会显示成一句跟当时
        # 实际发生的事情不符的话，看起来像是"变成另一个界面"。
        _add_column_if_missing(conn, "conversations", "is_explicit_transfer", "INTEGER DEFAULT 0")
        # 客服在工作台底部回复栏里、没有待回复问题时主动发给客户的消息（kind='agent_push'），
        # 记下是哪位客服发的，工作台里展示用。
        _add_column_if_missing(conn, "chat_messages", "sender_name", "TEXT")
        # 客户发来的图片文件名（保存在 data/uploads/ 下）；有图时一律转人工，工作台据此展示原图。
        _add_column_if_missing(conn, "conversations", "customer_image", "TEXT")
        _add_column_if_missing(conn, "conversations", "answer_image", "TEXT")
        _add_column_if_missing(conn, "chat_messages", "agent_image", "TEXT")

        row = conn.execute("SELECT value FROM settings WHERE key = 'global_mode'").fetchone()
        if row is None:
            default_mode = os.getenv("DEFAULT_MODE", "auto")
            conn.execute(
                "INSERT INTO settings (key, value) VALUES ('global_mode', ?)", (default_mode,)
            )

        admin_username = os.getenv("ADMIN_USERNAME", "admin")
        exists = conn.execute(
            "SELECT id FROM agents WHERE username = ?", (admin_username,)
        ).fetchone()
        if exists is None:
            admin_password = os.getenv("ADMIN_PASSWORD", "admin123")
            password_hash = bcrypt.hashpw(admin_password.encode("utf-8"), bcrypt.gensalt()).decode(
                "utf-8"
            )
            conn.execute(
                "INSERT INTO agents (username, password_hash, display_name, role) VALUES (?, ?, ?, 'admin')",
                (admin_username, password_hash, "管理员"),
            )
            print(
                f"[init] 已创建默认管理员账号: {admin_username} / {admin_password}（请登录后尽快修改密码）"
            )


# ---------- settings ----------

def get_setting(key: str, default: Optional[str] = None) -> Optional[str]:
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO settings (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )


# ---------- agents ----------

def create_agent(username: str, password: str, display_name: str, role: str = "agent") -> int:
    password_hash = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO agents (username, password_hash, display_name, role) VALUES (?, ?, ?, ?)",
            (username, password_hash, display_name, role),
        )
        return cur.lastrowid


def get_agent_by_username(username: str) -> Optional[sqlite3.Row]:
    with get_conn() as conn:
        return conn.execute("SELECT * FROM agents WHERE username = ?", (username,)).fetchone()


def get_agent_by_id(agent_id: int) -> Optional[sqlite3.Row]:
    with get_conn() as conn:
        return conn.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone()


def list_agents() -> list:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, username, display_name, role, created_at FROM agents ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]


def verify_password(password: str, password_hash: str) -> bool:
    return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))


def update_agent_password(agent_id: int, new_password: str) -> None:
    password_hash = bcrypt.hashpw(new_password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
    with get_conn() as conn:
        conn.execute("UPDATE agents SET password_hash = ? WHERE id = ?", (password_hash, agent_id))


# ---------- conversations ----------

def create_conversation(
    session_id: str,
    question: str,
    mode_used: str,
    client_ip: Optional[str] = None,
    product: Optional[str] = None,
    customer_image: Optional[str] = None,
) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO conversations (session_id, question, mode_used, client_ip, product, customer_image)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (session_id, question, mode_used, client_ip, product, customer_image),
        )
        return cur.lastrowid


def set_retrieval_info(
    conversation_id: int,
    matched: bool,
    matched_question: Optional[str],
    matched_answer: Optional[str],
    score: float,
    batch_lookup: bool = False,
) -> None:
    """记录本次提问在题库中的检索结果：命中的问题/答案，或未命中。"""
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE conversations
            SET matched = ?, matched_question = ?, matched_answer = ?, match_score = ?, batch_lookup = ?,
                updated_at = datetime('now')
            WHERE id = ?
            """,
            (1 if matched else 0, matched_question, matched_answer, score, int(batch_lookup), conversation_id),
        )


def set_ai_suggestion(conversation_id: int, suggestion: str, score: float) -> None:
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE conversations
            SET ai_suggested_answer = ?, match_score = ?, updated_at = datetime('now')
            WHERE id = ?
            """,
            (suggestion, score, conversation_id),
        )


def set_question(conversation_id: int, session_id: str, question: str) -> bool:
    """仅允许所属会话为未结束的人工请求补充问题。"""
    with get_conn() as conn:
        cursor = conn.execute(
            """
            UPDATE conversations
            SET question = ?, awaiting_transfer_details = 0, updated_at = datetime('now')
            WHERE id = ? AND session_id = ? AND status IN ('pending', 'claimed')
              AND is_explicit_transfer = 1
            """,
            (question, conversation_id, session_id),
        )
        return cursor.rowcount == 1


def set_awaiting_transfer_details(conversation_id: int, awaiting: bool) -> None:
    """客户明确说"转人工"（question 字段还是占位文本）时标记为等待补充问题状态；
    详见 init_db 里 awaiting_transfer_details 列的说明。"""
    with get_conn() as conn:
        conn.execute(
            "UPDATE conversations SET awaiting_transfer_details = ? WHERE id = ?",
            (1 if awaiting else 0, conversation_id),
        )


def set_is_explicit_transfer(conversation_id: int, value: bool) -> None:
    """标记这条对话最初是客户主动说"转人工"触发的，且这个标记不会随着补充问题而清零；
    详见 init_db 里 is_explicit_transfer 列的说明。"""
    with get_conn() as conn:
        conn.execute(
            "UPDATE conversations SET is_explicit_transfer = ? WHERE id = ?",
            (1 if value else 0, conversation_id),
        )


def set_customer_email(conversation_id: int, session_id: str, email: str) -> bool:
    """记录所属会话的客户留下的邮箱。"""
    with get_conn() as conn:
        cursor = conn.execute(
            "UPDATE conversations SET customer_email = ?, updated_at = datetime('now') "
            "WHERE id = ? AND session_id = ?",
            (email, conversation_id, session_id),
        )
        return cursor.rowcount == 1


def set_auto_send_at(conversation_id: int, auto_send_at: Optional[str]) -> None:
    """记录人机协同模式下 AI 建议自动发送的截止时间（UTC，ISO 格式），供前端倒计时展示。"""
    with get_conn() as conn:
        conn.execute(
            "UPDATE conversations SET auto_send_at = ? WHERE id = ?",
            (auto_send_at, conversation_id),
        )


def seed_batches_once(product: str, records: list) -> None:
    with get_conn() as conn:
        cursor = conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, 'done')",
                              (f"batch_seed_v1:{product}",))
        if cursor.rowcount:
            conn.executemany("""
                INSERT OR IGNORE INTO product_batches (product_id, code, made_on, expires_on)
                VALUES (?, ?, ?, ?)
            """, [(product, *record) for record in records])


def list_batches(product: str) -> list:
    with get_conn() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT * FROM product_batches WHERE product_id = ? ORDER BY code", (product,)
        )]


def save_batch(product: str, code: str, made: str, expires: str, agent_id: int) -> None:
    with get_conn() as conn:
        conn.execute("""
            INSERT INTO product_batches (product_id, code, made_on, expires_on, verified_by)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(product_id, code) DO UPDATE SET made_on = excluded.made_on,
                expires_on = excluded.expires_on, verified_by = excluded.verified_by,
                verified_at = datetime('now')
        """, (product, code, made, expires, agent_id))


def delete_batch(product: str, code: str) -> bool:
    with get_conn() as conn:
        return conn.execute("DELETE FROM product_batches WHERE product_id = ? AND code = ?",
                            (product, code)).rowcount == 1


def _batch_reply(conn, product: str, question: str) -> Optional[str]:
    code = exact_code(product, question)
    if not code:
        return None
    row = conn.execute("SELECT * FROM product_batches WHERE product_id = ? AND code = ?",
                       (product, code)).fetchone()
    if row:
        try:
            return factory_reply(row)
        except ValueError:
            return None
    return None


def batch_reply(product: str, question: str) -> Optional[str]:
    with get_conn() as conn:
        return _batch_reply(conn, product, question)


def finish_automatic_reply(conversation_id: int, answer: str, sender: Optional[str] = None) -> bool:
    """Recheck the current question and approved record in the same transaction as delivery."""
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM conversations WHERE id = ?", (conversation_id,)).fetchone()
        if not row or row["status"] != "pending":
            return False
        if batch_query(row["question"]):
            safe = row["batch_lookup"] and answer == _batch_reply(conn, row["product"], row["question"])
        else:
            safe = not faq_blocked(row["question"], answer)
        if not safe:
            conn.execute("""
                UPDATE conversations SET matched = 0, match_score = 0, matched_question = NULL,
                    matched_answer = NULL, ai_suggested_answer = NULL, auto_send_at = NULL,
                    updated_at = datetime('now') WHERE id = ?
            """, (conversation_id,))
            return False
        conn.execute("""
            UPDATE conversations SET final_answer = ?, status = 'answered', answered_by_name = ?,
                auto_send_at = NULL, updated_at = datetime('now') WHERE id = ?
        """, (answer, sender, conversation_id))
        return True


def mark_answered(
    conversation_id: int,
    final_answer: str,
    answered_by: Optional[int] = None,
    answered_by_name: Optional[str] = None,
    *,
    answer_image: Optional[str] = None,
    expected_status: Optional[str] = None,
) -> bool:
    with get_conn() as conn:
        cursor = conn.execute(
            """
            UPDATE conversations
            SET final_answer = ?, status = 'answered', answered_by = ?, answered_by_name = ?,
                answer_image = ?, auto_send_at = NULL, updated_at = datetime('now')
            WHERE id = ? AND (? IS NULL OR status = ?) AND answer_image IS NULL
            """,
            (final_answer, answered_by, answered_by_name, answer_image, conversation_id, expected_status, expected_status),
        )
        return cursor.rowcount == 1


def get_conversation(conversation_id: int) -> Optional[sqlite3.Row]:
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM conversations WHERE id = ?", (conversation_id,)
        ).fetchone()


def list_queue() -> list:
    # 已去掉"认领"机制，新对话不会再产生 'claimed' 状态；这里仍然把它当未处理来查，
    # 只是为了兼容旧版本遗留下来、还没处理完的历史数据，不会影响后续新对话。
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT * FROM conversations
            WHERE status IN ('pending', 'claimed')
            ORDER BY created_at ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]


def list_recent(limit: int = 50) -> list:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM conversations ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]


def get_visitor_no_map() -> dict:
    """按 session_id 首次提问时间的先后顺序，给每个会话算出一个稳定的"访客编号"（1、2、3...），
    跟工作台会话列表里看到的编号是同一套规则，供邮件通知等场景批量查询"是哪个客户"。"""
    with get_conn() as conn:
        order_rows = conn.execute(
            "SELECT session_id, MIN(id) AS first_id FROM conversations GROUP BY session_id ORDER BY first_id ASC"
        ).fetchall()
        return {row["session_id"]: idx + 1 for idx, row in enumerate(order_rows)}


def get_visitor_no(session_id: str) -> int:
    """单个会话查访客编号（内部复用 get_visitor_no_map，找不到时返回 0），
    用于邮件通知里标明"是哪个客户"。"""
    return get_visitor_no_map().get(session_id, 0)


def list_sessions(limit: int = 200) -> list:
    """按客户会话（session_id）分组汇总，客服工作台以此实现"一个用户一个对话框"。
    IP 和 session_id 都不适合直接展示给客服（IP 可能拿不到/意义不明，session_id 是随机字符串），
    因此额外分配一个稳定的"访客编号"（按首次提问时间先后顺序，1、2、3...），作为对客服友好的身份标识。"""
    with get_conn() as conn:
        visitor_no_map = get_visitor_no_map()

        rows = conn.execute(
            """
            SELECT
                session_id,
                COUNT(*) AS message_count,
                -- 'claimed' 是已去掉的旧状态值，这里并入 pending 一起统计，兼容历史遗留数据。
                SUM(CASE WHEN status IN ('pending', 'claimed') THEN 1 ELSE 0 END) AS pending_count,
                MAX(created_at) AS last_activity,
                MIN(created_at) AS first_activity
            FROM conversations
            GROUP BY session_id
            ORDER BY last_activity DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        sessions = [dict(r) for r in rows]

        for session in sessions:
            session["visitor_no"] = visitor_no_map.get(session["session_id"], 0)
            last_row = conn.execute(
                """
                SELECT question, client_ip, mode_used, status, product
                FROM conversations
                WHERE session_id = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (session["session_id"],),
            ).fetchone()
            if last_row:
                session["last_question"] = last_row["question"]
                session["last_mode"] = last_row["mode_used"]
                session["last_status"] = last_row["status"]
                session["last_product"] = last_row["product"]
            ip_row = conn.execute(
                """
                SELECT client_ip FROM conversations
                WHERE session_id = ? AND client_ip IS NOT NULL AND client_ip != ''
                ORDER BY id DESC LIMIT 1
                """,
                (session["session_id"],),
            ).fetchone()
            session["client_ip"] = ip_row["client_ip"] if ip_row else None

        return sessions


def get_daily_stats(start_utc: str, end_utc: str) -> dict:
    """统计 [start_utc, end_utc) 时间范围内（UTC，'YYYY-MM-DD HH:MM:SS' 格式，与 created_at 一致）的：
    咨询用户数（按 session_id 去重）、总对话条数、转人工请求次数。
    转人工请求的判定口径：全人工模式下的任意问题，或全AI/协同模式下题库未命中
    （matched 为假或未记录）——与是否实际发出邮件提醒无关（邮件仅在客户主动留邮箱后才发）。"""
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT
                COUNT(DISTINCT session_id) AS user_count,
                COUNT(*) AS conversation_count,
                SUM(
                    CASE
                        WHEN mode_used = 'manual' OR matched = 0 OR matched IS NULL THEN 1
                        ELSE 0
                    END
                ) AS handoff_count
            FROM conversations
            WHERE created_at >= ? AND created_at < ?
            """,
            (start_utc, end_utc),
        ).fetchone()
        return {
            "user_count": row["user_count"] or 0,
            "conversation_count": row["conversation_count"] or 0,
            "handoff_count": row["handoff_count"] or 0,
        }


def list_daily_questions(start_utc: str, end_utc: str) -> list:
    """返回 [start_utc, end_utc) 内的全部提问，按时间顺序，供每日日报列出客户原话。"""
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, session_id, question, product
            FROM conversations
            WHERE created_at >= ? AND created_at < ?
            ORDER BY id ASC
            """,
            (start_utc, end_utc),
        ).fetchall()
        return [dict(r) for r in rows]


def latest_question(session_id: str):
    with get_conn() as conn:
        return conn.execute(
            "SELECT question, product FROM conversations WHERE session_id = ? ORDER BY id DESC LIMIT 1",
            (session_id,),
        ).fetchone()


def list_session_messages(session_id: str) -> list:
    """返回某个用户会话下的全部提问/回复记录，按时间顺序排列，用于客服工作台的连续对话展示。"""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM conversations WHERE session_id = ? ORDER BY id ASC",
            (session_id,),
        ).fetchall()
        return [dict(r) for r in rows]


# ---------------- 客户端聊天记录明细（刷新后逐条重放） ----------------


def add_chat_message(
    session_id: str,
    role: str,
    content: str,
    kind: str = "text",
    conversation_id: Optional[int] = None,
    after_id: Optional[int] = None,
) -> int:
    """落库一条客户端消息气泡。after_id 指定"插在某条已有消息后面"（对应前端的
    addMessageAfter——"人工客服正忙"这类延迟出现的提示要插在自己所属提问的下面，而不是
    永远排到最末尾），此时排序键取前后两条消息 sort_key 的中间值；不指定则排在会话最后。"""
    with get_conn() as conn:
        sort_key = None
        if after_id is not None:
            after_row = conn.execute(
                "SELECT sort_key FROM chat_messages WHERE id = ? AND session_id = ?",
                (after_id, session_id),
            ).fetchone()
            if after_row is not None:
                after_key = after_row["sort_key"]
                next_row = conn.execute(
                    "SELECT MIN(sort_key) AS k FROM chat_messages WHERE session_id = ? AND sort_key > ?",
                    (session_id, after_key),
                ).fetchone()
                sort_key = (after_key + next_row["k"]) / 2 if next_row and next_row["k"] is not None else after_key + 1
        if sort_key is None:
            max_row = conn.execute(
                "SELECT COALESCE(MAX(sort_key), 0) AS k FROM chat_messages WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            sort_key = max_row["k"] + 1
        cursor = conn.execute(
            """
            INSERT INTO chat_messages (session_id, conversation_id, role, kind, content, sort_key)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (session_id, conversation_id, role, kind, content, sort_key),
        )
        return cursor.lastrowid


def update_chat_message(
    message_id: int,
    session_id: str,
    content: Optional[str] = None,
    kind: Optional[str] = None,
    conversation_id: Optional[int] = None,
) -> bool:
    """更新一条消息气泡的内容/类型/所属对话。客户端的等待气泡是"先占位、后更新"的
    （比如"AI 正在思考…"最终被答案原地替换），DOM 里同一个气泡对应这里同一行记录。
    带 session_id 条件是为了保证只能改到自己会话里的消息。"""
    sets = []
    params: list = []
    if content is not None:
        sets.append("content = ?")
        params.append(content)
    if kind is not None:
        sets.append("kind = ?")
        params.append(kind)
    if conversation_id is not None:
        sets.append("conversation_id = ?")
        params.append(conversation_id)
    if not sets:
        sets.append("id = id")
    params.extend([message_id, session_id])
    with get_conn() as conn:
        cursor = conn.execute(
            f"UPDATE chat_messages SET {', '.join(sets)} "
            "WHERE id = ? AND session_id = ? AND kind <> 'agent_push'",
            params,
        )
        return cursor.rowcount == 1


def list_chat_messages(session_id: str) -> list:
    """按显示顺序返回某个会话的全部消息气泡，供客户端刷新页面时逐条重放。"""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, conversation_id, role, kind, content, agent_image FROM chat_messages "
            "WHERE session_id = ? ORDER BY sort_key ASC, id ASC",
            (session_id,),
        ).fetchall()
        return [dict(r) for r in rows]


# ---------------- 客服主动发给客户的消息 ----------------


def session_exists(session_id: str) -> bool:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT 1 FROM conversations WHERE session_id = ? LIMIT 1", (session_id,)
        ).fetchone()
        return row is not None


def add_agent_push(
    session_id: str, content: str, sender_name: str, agent_image: Optional[str] = None
) -> int:
    """客服在没有待回复问题时主动发给客户的一条消息。直接写进 chat_messages（kind='agent_push'），
    客户端按会话轮询取走，刷新页面时跟其他气泡一起原样重放。"""
    with get_conn() as conn:
        max_row = conn.execute(
            "SELECT COALESCE(MAX(sort_key), 0) AS k FROM chat_messages WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        cursor = conn.execute(
            """
            INSERT INTO chat_messages (session_id, conversation_id, role, kind, content, sort_key, sender_name, agent_image)
            VALUES (?, NULL, 'bot', 'agent_push', ?, ?, ?, ?)
            """,
            (session_id, content, max_row["k"] + 1, sender_name, agent_image),
        )
        return cursor.lastrowid


def list_agent_pushes(session_id: str, after_id: int = 0) -> list:
    """某个会话里客服主动发的消息，按时间顺序；after_id 用于客户端增量轮询。"""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, content, sender_name, created_at, agent_image FROM chat_messages "
            "WHERE session_id = ? AND kind = 'agent_push' AND id > ? ORDER BY id ASC",
            (session_id, after_id),
        ).fetchall()
        return [dict(r) for r in rows]


# ---------------- 题库问答（管理员后台可维护） ----------------


def count_faq_items(product_id: str) -> int:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM faq_items WHERE product_id = ?", (product_id,)
        ).fetchone()
        return int(row["c"])


def list_faq_items(product_id: str, q: Optional[str] = None) -> list:
    with get_conn() as conn:
        if q:
            like = f"%{q.strip()}%"
            rows = conn.execute(
                """
                SELECT id, product_id, serial, question, answer, shared, sort_order, updated_at
                FROM faq_items
                WHERE product_id = ? AND (question LIKE ? OR answer LIKE ? OR serial LIKE ?)
                ORDER BY sort_order ASC, id ASC
                """,
                (product_id, like, like, like),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, product_id, serial, question, answer, shared, sort_order, updated_at
                FROM faq_items
                WHERE product_id = ?
                ORDER BY sort_order ASC, id ASC
                """,
                (product_id,),
            ).fetchall()
        return [dict(r) for r in rows]


def get_faq_item(item_id: int) -> Optional[dict]:
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT id, product_id, serial, question, answer, shared, sort_order, updated_at
            FROM faq_items WHERE id = ?
            """,
            (item_id,),
        ).fetchone()
        return dict(row) if row else None


def next_faq_sort_order(product_id: str) -> int:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(sort_order), 0) AS m FROM faq_items WHERE product_id = ?",
            (product_id,),
        ).fetchone()
        return int(row["m"]) + 1


def bulk_insert_faq_items(product_id: str, items: list) -> int:
    """一次性导入一批问答。items 元素为 dict：serial/question/answer/shared/sort_order。"""
    if not items:
        return 0
    with get_conn() as conn:
        conn.executemany(
            """
            INSERT INTO faq_items (product_id, serial, question, answer, shared, sort_order)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    product_id,
                    str(it.get("serial") or ""),
                    str(it["question"]).strip(),
                    str(it["answer"]).strip(),
                    1 if it.get("shared") else 0,
                    int(it.get("sort_order") or 0),
                )
                for it in items
                if str(it.get("question") or "").strip() and str(it.get("answer") or "").strip()
            ],
        )
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM faq_items WHERE product_id = ?", (product_id,)
        ).fetchone()
        return int(row["c"])


def create_faq_item(
    product_id: str,
    question: str,
    answer: str,
    serial: str = "",
    shared: bool = False,
    sort_order: Optional[int] = None,
) -> int:
    question = question.strip()
    answer = answer.strip()
    serial = (serial or "").strip()
    if sort_order is None:
        sort_order = next_faq_sort_order(product_id)
    with get_conn() as conn:
        cursor = conn.execute(
            """
            INSERT INTO faq_items (product_id, serial, question, answer, shared, sort_order)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (product_id, serial, question, answer, 1 if shared else 0, int(sort_order)),
        )
        return cursor.lastrowid


def update_faq_item(
    item_id: int,
    question: str,
    answer: str,
    serial: str = "",
    shared: bool = False,
    sort_order: Optional[int] = None,
) -> bool:
    existing = get_faq_item(item_id)
    if existing is None:
        return False
    question = question.strip()
    answer = answer.strip()
    serial = (serial or "").strip()
    order = int(sort_order) if sort_order is not None else int(existing["sort_order"])
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE faq_items
            SET serial = ?, question = ?, answer = ?, shared = ?, sort_order = ?,
                updated_at = datetime('now')
            WHERE id = ?
            """,
            (serial, question, answer, 1 if shared else 0, order, item_id),
        )
    return True


def delete_faq_item(item_id: int) -> bool:
    with get_conn() as conn:
        cursor = conn.execute("DELETE FROM faq_items WHERE id = ?", (item_id,))
        return cursor.rowcount > 0
