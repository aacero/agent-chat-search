import json
import os
import re
import sqlite3
import time
from typing import Any, Dict, List, Optional
from .base import BaseIngestor

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


class OpenCodeIngestor(BaseIngestor):
    def __init__(self, host: str, db_path: Optional[str] = None):
        super().__init__(host)
        if db_path:
            self.db_path = db_path
        else:
            data_home = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
            self.db_path = os.path.join(data_home, "opencode", "opencode.db")

    @staticmethod
    def _parse_model(raw_model: Any) -> str:
        if not raw_model:
            return ""
        data = raw_model
        if isinstance(raw_model, str):
            raw_str = raw_model.strip()
            if not raw_str:
                return ""
            if raw_str.startswith("{"):
                try:
                    data = json.loads(raw_str)
                except Exception:
                    return raw_str
            else:
                return raw_str

        if isinstance(data, dict):
            model_id = str(data.get("id") or "").strip()
            provider_id = str(data.get("providerID") or "").strip()
            if provider_id and not _UUID_RE.match(provider_id):
                return f"{provider_id}/{model_id}" if model_id else provider_id
            return model_id

        return str(data)

    @staticmethod
    def _ms_to_seconds(val: Any, fallback: float = 0.0) -> float:
        if val is None:
            return fallback
        try:
            num = float(val)
        except (TypeError, ValueError):
            return fallback
        if num <= 0:
            return fallback
        # OpenCode stores timestamps in epoch milliseconds
        return num / 1000.0 if num > 1e11 else num

    @staticmethod
    def _format_tool_part(part: Dict[str, Any]) -> str:
        name = part.get("name") or part.get("tool") or "tool"
        state = part.get("state")
        if not isinstance(state, dict):
            state = {}

        lines: List[str] = []
        inp = state.get("input")
        if isinstance(inp, dict) and inp:
            try:
                inp_str = json.dumps(inp, ensure_ascii=False)
            except Exception:
                inp_str = str(inp)
            lines.append(f"[{name}] {inp_str}")
        elif isinstance(inp, str) and inp.strip():
            lines.append(f"[{name}] {inp.strip()}")
        else:
            lines.append(f"[{name}]")

        output_chunks: List[str] = []
        raw_content = state.get("content")
        if isinstance(raw_content, str) and raw_content.strip():
            output_chunks.append(raw_content)
        elif isinstance(raw_content, list):
            for item in raw_content:
                if isinstance(item, dict):
                    txt = item.get("text")
                    if isinstance(txt, str) and txt.strip():
                        output_chunks.append(txt)
                elif isinstance(item, str) and item.strip():
                    output_chunks.append(item)

        raw_output = state.get("output")
        if isinstance(raw_output, str) and raw_output.strip():
            output_chunks.append(raw_output)

        raw_error = state.get("error")
        if isinstance(raw_error, str) and raw_error.strip():
            output_chunks.append(f"Error: {raw_error}")
        elif isinstance(raw_error, dict):
            err_msg = raw_error.get("message") or json.dumps(raw_error, ensure_ascii=False)
            if err_msg:
                output_chunks.append(f"Error: {err_msg}")

        if output_chunks:
            lines.append("\n".join(output_chunks))

        return "\n".join(lines).strip()

    def _extract_assistant_entries(
        self,
        session_uid: str,
        parts: List[Dict[str, Any]],
        default_ts: float,
    ) -> List[tuple]:
        entries: List[tuple] = []
        pending_text: List[str] = []
        pending_ts: float = default_ts

        def flush_text():
            nonlocal pending_text
            if not pending_text:
                return
            combined = self.clean_text("\n".join(pending_text))
            if combined.strip():
                entries.append((
                    session_uid,
                    self.host,
                    "opencode",
                    "assistant",
                    combined,
                    pending_ts,
                ))
            pending_text = []

        for part_item in parts:
            ptype = part_item.get("type", "")
            part_ts = part_item.get("_ts", default_ts)

            if ptype == "text":
                txt = part_item.get("text")
                if isinstance(txt, str) and txt.strip():
                    if not pending_text:
                        pending_ts = part_ts
                    pending_text.append(txt)
            elif ptype == "tool":
                flush_text()
                tool_text = self.clean_text(self._format_tool_part(part_item))
                if tool_text.strip():
                    entries.append((
                        session_uid,
                        self.host,
                        "opencode",
                        "tool",
                        tool_text,
                        part_ts,
                    ))

        flush_text()
        return entries

    def ingest(self, dest_conn: sqlite3.Connection, force: bool = False) -> int:
        if not os.path.exists(self.db_path):
            return 0

        src_conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        src_conn.row_factory = sqlite3.Row
        src_cursor = src_conn.cursor()

        messages_indexed = 0

        try:
            tables = {
                r[0]
                for r in src_cursor.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "session_v2" not in tables or "session_message" not in tables:
                return 0

            has_parts_table = "session_part" in tables
            has_project_table = "project" in tables

            dest_cur = dest_conn.cursor()
            dest_cur.execute(
                "SELECT native_id, message_count, title, indexed_at "
                "FROM sessions WHERE host = ? AND agent = 'opencode'",
                (self.host,),
            )
            existing_sessions = {
                r[0]: (r[1], r[2], r[3]) for r in dest_cur.fetchall()
            }

            if has_project_table:
                src_cursor.execute("""
                    SELECT s.id, s.title, s.slug, s.directory, s.model,
                           s.time_created, s.time_updated, p.worktree AS project_worktree
                    FROM session_v2 s
                    LEFT JOIN project p ON p.id = s.project_id
                """)
            else:
                src_cursor.execute("""
                    SELECT id, title, slug, directory, model,
                           time_created, time_updated, NULL AS project_worktree
                    FROM session_v2
                """)
            sessions = src_cursor.fetchall()

            msg_cur = src_conn.cursor()
            part_cur = src_conn.cursor()

            for s in sessions:
                sess_id = s["id"]
                session_uid = f"{self.host}:opencode:{sess_id}"
                started_at = self._ms_to_seconds(s["time_created"], 0.0)
                updated_at = self._ms_to_seconds(s["time_updated"], started_at)
                raw_title = (s["title"] or "").strip()

                if not force and sess_id in existing_sessions:
                    old_cnt, old_title, old_indexed_at = existing_sessions[sess_id]
                    if (
                        old_cnt
                        and old_cnt > 0
                        and old_indexed_at
                        and updated_at < (old_indexed_at - 5.0)
                        and (not raw_title or old_title == raw_title)
                    ):
                        continue

                msg_cur.execute(
                    """
                    SELECT id, type, seq, time_created, data
                    FROM session_message
                    WHERE session_id = ? AND type IN ('user', 'assistant')
                    ORDER BY seq ASC, time_created ASC
                    """,
                    (sess_id,),
                )
                raw_messages = msg_cur.fetchall()
                if not raw_messages:
                    continue

                parts_by_msg: Dict[str, List[Dict[str, Any]]] = {}
                if has_parts_table:
                    part_cur.execute(
                        """
                        SELECT message_id, ordinal, type, time_created, data
                        FROM session_part
                        WHERE session_id = ?
                        ORDER BY message_id ASC, ordinal ASC
                        """,
                        (sess_id,),
                    )
                    for pr in part_cur.fetchall():
                        try:
                            pdata = json.loads(pr["data"])
                        except Exception:
                            continue
                        if not isinstance(pdata, dict):
                            continue
                        if "type" not in pdata and pr["type"]:
                            pdata["type"] = pr["type"]
                        pdata["_ts"] = self._ms_to_seconds(pr["time_created"], started_at)
                        parts_by_msg.setdefault(pr["message_id"], []).append(pdata)

                batch: List[tuple] = []
                first_user_text = ""
                model = self._parse_model(s["model"])

                for m in raw_messages:
                    try:
                        mdata = json.loads(m["data"])
                    except Exception:
                        continue
                    if not isinstance(mdata, dict):
                        continue

                    msg_ts = self._ms_to_seconds(m["time_created"], started_at)
                    mtype = m["type"]

                    if mtype == "user":
                        raw_text = mdata.get("text", "")
                        if isinstance(raw_text, str):
                            cleaned = self.clean_text(raw_text)
                            if cleaned.strip():
                                if not first_user_text:
                                    first_user_text = cleaned.strip()
                                batch.append((
                                    session_uid,
                                    self.host,
                                    "opencode",
                                    "user",
                                    cleaned,
                                    msg_ts,
                                ))
                    elif mtype == "assistant":
                        if not model and mdata.get("model"):
                            model = self._parse_model(mdata.get("model"))

                        msg_parts = parts_by_msg.get(m["id"])
                        if not msg_parts:
                            inline_content = mdata.get("content")
                            if isinstance(inline_content, list):
                                msg_parts = []
                                for item in inline_content:
                                    if isinstance(item, dict):
                                        copy_item = dict(item)
                                        copy_item["_ts"] = msg_ts
                                        msg_parts.append(copy_item)

                        if msg_parts:
                            batch.extend(
                                self._extract_assistant_entries(session_uid, msg_parts, msg_ts)
                            )

                if not batch:
                    continue

                sess_title = (
                    raw_title
                    or (first_user_text.splitlines()[0][:80] if first_user_text else "")
                    or (s["slug"] or "").strip()
                    or "OpenCode Session"
                )
                project = s["directory"] or s["project_worktree"] or ""

                dest_conn.execute(
                    """
                    INSERT OR REPLACE INTO sessions(
                        uid, host, agent, native_id, title, project, model,
                        started_at, message_count, source_path, indexed_at
                    )
                    VALUES (?, ?, 'opencode', ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session_uid,
                        self.host,
                        sess_id,
                        sess_title,
                        project,
                        model,
                        started_at,
                        len(batch),
                        self.db_path,
                        time.time(),
                    ),
                )

                dest_conn.execute("DELETE FROM messages WHERE session_uid = ?", (session_uid,))
                dest_conn.executemany(
                    """
                    INSERT INTO messages(session_uid, host, agent, role, content, timestamp)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    batch,
                )
                messages_indexed += len(batch)

            dest_conn.commit()
        finally:
            src_conn.close()

        return messages_indexed
