"""Built-in full-featured Codex Chat engine (history reader, live JSONL runner, multi-account failover)."""

from __future__ import annotations

import base64
import datetime
import io
import json
import logging
import os
import pathlib
import sqlite3
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable

from .codex_client import CREATE_NO_WINDOW, find_codex_exe, probe_rate_limits
from .config import AppConfig
from .relay import get_thread_cwd, is_thread_locked
from .security import redact_text
from .switcher import (
    SwitcherAccount,
    is_codex_desktop_running,
    load_accounts,
    stop_codex_desktop,
    switch_active_account,
    sync_refreshed_tokens,
)

logger = logging.getLogger("codex_warmup.chat")

RATE_LIMIT_MARKERS = (
    "usagelimitexceeded",
    "usage limit",
    "rate limit",
    "rate_limit",
    "too many requests",
    "429",
    "лимит использования исчерпан",
    "upgrade to pro",
)


def _is_rate_limit_error(text: str) -> bool:
    low = (text or "").lower()
    return any(m in low for m in RATE_LIMIT_MARKERS)


def _clean_path(raw: str | None) -> str:
    if not raw:
        return ""
    s = str(raw)
    if s.startswith("\\\\?\\"):
        s = s[4:]
    return s


def make_image_data_url(path_str: str, max_dim: int = 420) -> str | None:
    """Load a local image file and return a compact base64 data URL thumbnail (or None if missing)."""
    p = pathlib.Path(_clean_path(path_str))
    if not p.exists() or not p.is_file():
        return None
    try:
        from PIL import Image

        with Image.open(p) as im:
            im = im.convert("RGBA" if im.mode in ("RGBA", "LA", "P") else "RGB")
            if max(im.size) > max_dim:
                im.thumbnail((max_dim, max_dim))
            buf = io.BytesIO()
            if im.mode == "RGBA":
                im.save(buf, format="PNG", optimize=True)
                mime = "image/png"
            else:
                im.save(buf, format="JPEG", quality=82, optimize=True)
                mime = "image/jpeg"
            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
            return f"data:{mime};base64,{b64}"
    except Exception:
        return None


def save_uploaded_image(data_url: str, filename_hint: str = "paste.png") -> str:
    """Save a data URL (from clipboard paste or drag-and-drop) to a local file for `codex --image`."""
    out_dir = pathlib.Path.home() / ".codex" / "attachments" / "codex-warmup"
    out_dir.mkdir(parents=True, exist_ok=True)
    ext = ".png"
    if "," in data_url:
        header, b64_part = data_url.split(",", 1)
        if "jpeg" in header or "jpg" in header:
            ext = ".jpg"
        elif "webp" in header:
            ext = ".webp"
    else:
        b64_part = data_url
    raw_bytes = base64.b64decode(b64_part)
    safe_stem = "".join(c for c in pathlib.Path(filename_hint).stem if c.isalnum() or c in ("-", "_"))[:24] or "img"
    dest = out_dir / f"{safe_stem}-{uuid.uuid4().hex[:8]}{ext}"
    dest.write_bytes(raw_bytes)
    return str(dest)


def list_chat_threads(limit: int = 80) -> list[dict[str, Any]]:
    """List non-archived Codex threads with project folder, model, effort, and lock status."""
    db_path = pathlib.Path.home() / ".codex" / "state_5.sqlite"
    if not db_path.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        cur = con.cursor()
        rows = cur.execute(
            """
            SELECT id,
                   COALESCE(NULLIF(name, ''), title, preview, 'Новый чат'),
                   cwd,
                   updated_at,
                   model,
                   reasoning_effort,
                   COALESCE(is_pinned, 0),
                   approval_mode,
                   sandbox_policy
            FROM threads
            WHERE COALESCE(archived, 0) = 0
            ORDER BY COALESCE(is_pinned, 0) DESC, updated_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        con.close()
        now_ts = int(time.time())
        for r in rows:
            tid = str(r[0])
            raw_title = " ".join(str(r[1] or "Новый чат").split())
            # Strip attached-file preamble if present in title
            if "# Files" in raw_title and "## My request:" in raw_title:
                raw_title = raw_title.split("## My request:", 1)[1].strip() or raw_title
            title = (raw_title[:84] + "…") if len(raw_title) > 85 else raw_title
            cwd_clean = _clean_path(r[2])
            folder = pathlib.Path(cwd_clean).name if cwd_clean else "Без папки"
            upd = int(r[3] or 0)
            age_sec = max(0, now_ts - upd) if upd else 999999
            out.append(
                {
                    "id": tid,
                    "short_id": tid[:8],
                    "title": title,
                    "cwd": cwd_clean,
                    "folder": folder,
                    "updated_at": upd,
                    "updated_str": datetime.datetime.fromtimestamp(upd).strftime("%d.%m %H:%M") if upd else "",
                    "recently_active": age_sec < 60,
                    "locked": is_thread_locked(tid),
                    "model": r[4] or "",
                    "effort": r[5] or "",
                    "pinned": bool(r[6]),
                    "approval_mode": r[7] or "",
                    "sandbox_policy": r[8] or "",
                }
            )
    except Exception as exc:
        logger.warning("Failed to list chat threads: %s", exc)
    return out


def _normalize_history_item(
    item_id: str,
    turn_id: str,
    ordinal: int,
    created_ms: int,
    item_type: str,
    raw_json: str,
    include_thumbs: bool = True,
) -> dict[str, Any] | None:
    try:
        obj = json.loads(raw_json)
    except Exception:
        return None

    itype = item_type or str(obj.get("type") or "")
    base = {
        "id": item_id,
        "turn_id": turn_id,
        "ordinal": ordinal,
        "ts": int(created_ms / 1000) if created_ms else 0,
        "type": itype,
    }

    if itype == "userMessage":
        texts: list[str] = []
        images: list[dict[str, Any]] = []
        for part in obj.get("content") or []:
            pt = part.get("type")
            if pt == "text" and part.get("text"):
                texts.append(str(part["text"]))
            elif pt == "localImage" and part.get("path"):
                p = _clean_path(part["path"])
                thumb = make_image_data_url(p, max_dim=360) if include_thumbs else None
                images.append({"path": p, "name": pathlib.Path(p).name, "thumb": thumb})
            elif pt == "localAudio" and part.get("path"):
                p = _clean_path(part["path"])
                texts.append(f"🎙 Аудио: {pathlib.Path(p).name}")
        return {**base, "text": "\n".join(texts).strip(), "images": images}

    if itype == "agentMessage":
        txt = str(obj.get("text") or "").strip()
        if not txt:
            return None
        return {**base, "text": txt, "phase": obj.get("phase") or "final_answer"}

    if itype == "commandExecution":
        cmd = str(obj.get("command") or "")
        # Extract friendly inner command if wrapped in PowerShell -Command
        actions = obj.get("commandActions") or []
        short_cmd = ""
        if actions and isinstance(actions[0], dict) and actions[0].get("command"):
            short_cmd = str(actions[0]["command"])
        out_txt = str(obj.get("aggregatedOutput") or "")
        if len(out_txt) > 4000:
            out_txt = out_txt[:4000] + "\n… (вывод обрезан)"
        return {
            **base,
            "command": (short_cmd or cmd)[:600],
            "cwd": _clean_path(obj.get("cwd")),
            "status": str(obj.get("status") or "completed"),
            "exit_code": obj.get("exitCode"),
            "output": out_txt,
        }

    if itype == "fileChange":
        changes = []
        for ch in (obj.get("changes") or [])[:20]:
            diff_txt = str(ch.get("diff") or "")
            if len(diff_txt) > 3500:
                diff_txt = diff_txt[:3500] + "\n… (diff обрезан)"
            kind = ch.get("kind")
            kind_str = kind.get("type") if isinstance(kind, dict) else str(kind or "edit")
            changes.append(
                {
                    "path": _clean_path(ch.get("path")),
                    "name": pathlib.Path(_clean_path(ch.get("path"))).name,
                    "kind": kind_str,
                    "diff": diff_txt,
                }
            )
        return {**base, "changes": changes, "status": str(obj.get("status") or "completed")}

    if itype == "mcpToolCall":
        res = obj.get("result")
        res_preview = ""
        if isinstance(res, dict):
            content = res.get("content")
            if isinstance(content, list) and content:
                texts = [str(c.get("text") or "") for c in content if isinstance(c, dict) and c.get("text")]
                res_preview = "\n".join(texts)
            if not res_preview and res.get("structuredContent") is not None:
                res_preview = json.dumps(res["structuredContent"], ensure_ascii=False, indent=2)
        if len(res_preview) > 2500:
            res_preview = res_preview[:2500] + "…"
        args_str = json.dumps(obj.get("arguments") or {}, ensure_ascii=False)
        if len(args_str) > 600:
            args_str = args_str[:600] + "…"
        return {
            **base,
            "server": str(obj.get("server") or "mcp"),
            "tool": str(obj.get("tool") or "call"),
            "status": str(obj.get("status") or "completed"),
            "arguments": args_str,
            "result": res_preview,
        }

    if itype == "imageView":
        p = _clean_path(obj.get("path"))
        thumb = make_image_data_url(p, max_dim=260) if include_thumbs else None
        return {**base, "path": p, "name": pathlib.Path(p).name if p else "image", "thumb": thumb}

    if itype == "imageGeneration":
        p = _clean_path(obj.get("savedPath"))
        thumb = make_image_data_url(p, max_dim=480) if (include_thumbs and p) else None
        return {
            **base,
            "path": p,
            "prompt": str(obj.get("revisedPrompt") or "")[:300],
            "status": str(obj.get("status") or "completed"),
            "thumb": thumb,
        }

    if itype == "webSearch":
        results = []
        for r in (obj.get("results") or [])[:6]:
            if isinstance(r, dict):
                results.append(
                    {
                        "title": str(r.get("title") or r.get("domain") or ""),
                        "url": str(r.get("url") or ""),
                        "snippet": str(r.get("snippet") or "")[:180],
                    }
                )
        return {**base, "query": str(obj.get("query") or ""), "results": results}

    if itype == "reasoning":
        summary = obj.get("summary") or []
        content = obj.get("content") or []
        parts = [str(x).strip() for x in (summary + content) if str(x).strip()]
        if not parts:
            return None
        return {**base, "text": "\n".join(parts)[:1000]}

    if itype == "contextCompaction":
        return {**base, "text": "Контекст сжат автоматически"}

    if itype == "subAgentActivity":
        return {**base, "kind": str(obj.get("kind") or ""), "path": str(obj.get("agentPath") or "")}

    return None


def get_thread_history(
    thread_id: str,
    *,
    limit: int = 120,
    before_ordinal: int | None = None,
    after_ordinal: int | None = None,
) -> dict[str, Any]:
    """Read normalized conversation items + turn errors from ~/.codex/thread_history_1.sqlite."""
    db_path = pathlib.Path.home() / ".codex" / "thread_history_1.sqlite"
    if not db_path.exists():
        return {"items": [], "has_more": False, "min_ordinal": None, "max_ordinal": None, "locked": False}

    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        cur = con.cursor()

        if after_ordinal is not None:
            rows = cur.execute(
                """
                SELECT item_id, turn_id, rollout_ordinal, created_at_ms, item_type, item_json
                FROM thread_items
                WHERE thread_id = ? AND rollout_ordinal > ?
                ORDER BY rollout_ordinal ASC, created_at_ms ASC
                LIMIT ?
                """,
                (thread_id, int(after_ordinal), limit),
            ).fetchall()
            has_more = False
        elif before_ordinal is not None:
            rows = cur.execute(
                """
                SELECT item_id, turn_id, rollout_ordinal, created_at_ms, item_type, item_json
                FROM thread_items
                WHERE thread_id = ? AND rollout_ordinal < ?
                ORDER BY rollout_ordinal DESC, created_at_ms DESC
                LIMIT ?
                """,
                (thread_id, int(before_ordinal), limit + 1),
            ).fetchall()
            has_more = len(rows) > limit
            rows = list(reversed(rows[:limit]))
        else:
            rows = cur.execute(
                """
                SELECT item_id, turn_id, rollout_ordinal, created_at_ms, item_type, item_json
                FROM thread_items
                WHERE thread_id = ?
                ORDER BY rollout_ordinal DESC, created_at_ms DESC
                LIMIT ?
                """,
                (thread_id, limit + 1),
            ).fetchall()
            has_more = len(rows) > limit
            rows = list(reversed(rows[:limit]))

        # Also read turn errors for turns visible in this slice
        turn_ids = list({str(r[1]) for r in rows})
        turn_errors: dict[str, dict[str, Any]] = {}
        if turn_ids:
            placeholders = ",".join("?" for _ in turn_ids)
            err_rows = cur.execute(
                f"SELECT turn_id, status, error_json, completed_at FROM thread_turns WHERE thread_id = ? AND turn_id IN ({placeholders}) AND error_json IS NOT NULL",
                [thread_id, *turn_ids],
            ).fetchall()
            for tid_row, st, ej, comp in err_rows:
                try:
                    eo = json.loads(ej)
                    msg = eo.get("message") or str(ej)
                except Exception:
                    msg = str(ej)
                turn_errors[str(tid_row)] = {"message": redact_text(str(msg)), "ts": int(comp or 0)}

        con.close()

        items: list[dict[str, Any]] = []
        thumb_budget = 24
        min_ord: int | None = None
        max_ord: int | None = None
        last_index_by_turn: dict[str, int] = {}

        for item_id, turn_id, ordinal, created_ms, item_type, raw_json in rows:
            ord_int = int(ordinal)
            if min_ord is None or ord_int < min_ord:
                min_ord = ord_int
            if max_ord is None or ord_int > max_ord:
                max_ord = ord_int

            allow_thumb = thumb_budget > 0
            norm = _normalize_history_item(
                str(item_id),
                str(turn_id),
                ord_int,
                int(created_ms or 0),
                str(item_type or ""),
                str(raw_json or ""),
                include_thumbs=allow_thumb,
            )
            if norm is None:
                continue
            if norm.get("thumb") or (norm.get("images") and any(i.get("thumb") for i in norm["images"])):
                thumb_budget -= 1
            items.append(norm)
            last_index_by_turn[str(turn_id)] = len(items) - 1

        # Inject turn error notices right after the last item of each failed turn
        for tid_key, err_info in sorted(turn_errors.items(), key=lambda kv: last_index_by_turn.get(kv[0], -1), reverse=True):
            idx = last_index_by_turn.get(tid_key)
            if idx is not None:
                items.insert(
                    idx + 1,
                    {
                        "id": f"turn-err-{tid_key}",
                        "turn_id": tid_key,
                        "ordinal": items[idx]["ordinal"],
                        "ts": err_info["ts"],
                        "type": "turnError",
                        "text": err_info["message"],
                    },
                )

        return {
            "items": items,
            "has_more": has_more,
            "min_ordinal": min_ord,
            "max_ordinal": max_ord,
            "locked": is_thread_locked(thread_id),
        }
    except Exception as exc:
        logger.warning("Failed to load thread history for %s: %s", thread_id[:8], exc)
        return {"items": [], "has_more": False, "min_ordinal": None, "max_ordinal": None, "error": str(exc)}


def archive_chat_thread(codex_exe: str, thread_id: str) -> tuple[bool, str]:
    try:
        p = subprocess.run(
            [codex_exe, "archive", thread_id],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
            creationflags=CREATE_NO_WINDOW,
        )
        if p.returncode == 0:
            return True, "Чат архивирован"
        return False, (p.stderr or p.stdout or f"код {p.returncode}").strip()[:200]
    except Exception as exc:
        return False, str(exc)


def delete_chat_thread(codex_exe: str, thread_id: str) -> tuple[bool, str]:
    try:
        p = subprocess.run(
            [codex_exe, "delete", thread_id],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
            creationflags=CREATE_NO_WINDOW,
        )
        if p.returncode == 0:
            return True, "Чат удалён"
        return False, (p.stderr or p.stdout or f"код {p.returncode}").strip()[:200]
    except Exception as exc:
        return False, str(exc)


def _normalize_live_exec_item(item: dict[str, Any]) -> dict[str, Any] | None:
    """Convert a `codex exec --json` item payload into the same normalized UI shape as SQLite history."""
    itype = str(item.get("type") or "")
    iid = str(item.get("id") or uuid.uuid4().hex[:8])
    ts = int(time.time())

    if itype in ("agent_message", "message", "agentMessage"):
        txt = str(item.get("text") or "").strip()
        if not txt:
            return None
        return {"id": iid, "type": "agentMessage", "ts": ts, "text": txt, "phase": item.get("phase") or "final_answer"}

    if itype in ("reasoning",):
        txt = str(item.get("text") or "").strip()
        if not txt:
            summary = item.get("summary") or []
            txt = "\n".join(str(x) for x in summary if x).strip()
        if not txt:
            return None
        return {"id": iid, "type": "reasoning", "ts": ts, "text": txt}

    if itype in ("command_execution", "commandExecution"):
        out_txt = str(item.get("aggregated_output") or item.get("aggregatedOutput") or item.get("output") or "")
        if len(out_txt) > 4000:
            out_txt = out_txt[:4000] + "\n… (вывод обрезан)"
        return {
            "id": iid,
            "type": "commandExecution",
            "ts": ts,
            "command": str(item.get("command") or "")[:600],
            "cwd": _clean_path(item.get("cwd")),
            "status": str(item.get("status") or "in_progress"),
            "exit_code": item.get("exit_code") if "exit_code" in item else item.get("exitCode"),
            "output": out_txt,
        }

    if itype in ("file_change", "fileChange"):
        changes = []
        for ch in (item.get("changes") or [])[:20]:
            p = _clean_path(ch.get("path"))
            kind = ch.get("kind")
            kind_str = kind.get("type") if isinstance(kind, dict) else str(kind or "edit")
            changes.append({"path": p, "name": pathlib.Path(p).name if p else "file", "kind": kind_str, "diff": str(ch.get("diff") or "")[:3000]})
        return {"id": iid, "type": "fileChange", "ts": ts, "changes": changes, "status": str(item.get("status") or "completed")}

    if itype in ("mcp_tool_call", "mcpToolCall"):
        return {
            "id": iid,
            "type": "mcpToolCall",
            "ts": ts,
            "server": str(item.get("server") or "mcp"),
            "tool": str(item.get("tool") or "call"),
            "status": str(item.get("status") or "in_progress"),
            "arguments": json.dumps(item.get("arguments") or {}, ensure_ascii=False)[:500],
            "result": str(item.get("result") or "")[:1500],
        }

    if itype in ("web_search", "webSearch"):
        return {"id": iid, "type": "webSearch", "ts": ts, "query": str(item.get("query") or ""), "results": []}

    return None


@dataclass
class ChatSendRequest:
    prompt: str
    thread_id: str | None = None  # None = start brand-new chat
    cwd: str | None = None
    model: str = ""
    effort: str = ""
    access_mode: str = "full"  # "full" | "workspace" | "readonly"
    account_id: str = "auto"  # "auto" or specific switcher/local account id
    images: list[str] | None = None
    auto_switch_on_limit: bool = True
    auto_close_codex: bool = True


class ChatRunner:
    """Executes interactive chat turns with live JSONL streaming and seamless multi-account failover."""

    def __init__(self, cfg_loader: Callable[[], AppConfig], on_event: Callable[[dict[str, Any]], None]) -> None:
        self._cfg_loader = cfg_loader
        self._on_event = on_event
        self._stop_event = threading.Event()
        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self.active_thread_id: str | None = None
        self.active_account_label: str = ""
        self.started_at: float | None = None

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def status_dict(self) -> dict[str, Any]:
        return {
            "running": self.is_running,
            "thread_id": self.active_thread_id,
            "account": self.active_account_label,
            "started_at": self.started_at,
        }

    def start(self, req: ChatSendRequest) -> tuple[bool, str]:
        if self.is_running:
            return False, "Уже выполняется запрос в чате. Дождитесь завершения или нажмите Стоп."
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_worker, args=(req,), daemon=True)
        self._thread.start()
        return True, "Отправлено"

    def stop(self) -> None:
        self._stop_event.set()
        p = self._proc
        if p and p.poll() is None:
            try:
                p.terminate()
            except Exception:
                pass

    def _emit(self, event: dict[str, Any]) -> None:
        try:
            self._on_event(event)
        except Exception:
            pass

    def _select_account(
        self,
        cfg: AppConfig,
        codex_exe: str,
        preferred_id: str,
        exclude_ids: set[str],
    ) -> tuple[SwitcherAccount | None, str]:
        accounts = load_accounts(cfg)
        if not accounts:
            return None, "Нет доступных аккаунтов."

        if preferred_id and preferred_id != "auto" and preferred_id not in exclude_ids:
            acc = next((a for a in accounts if a.id == preferred_id), None)
            if acc:
                return acc, ""

        # Auto-pick best account with free 5h and 7d quota
        best_acc: SwitcherAccount | None = None
        best_score = (-1, -1)
        for acc in accounts:
            if acc.id in exclude_ids:
                continue
            snap = probe_rate_limits(cfg, codex_exe, acc)
            if not snap.ok:
                continue
            s_used = snap.secondary.used_percent if snap.secondary else 0
            p_used = snap.primary.used_percent if snap.primary else 0
            if s_used >= 100 or p_used >= 97:
                continue
            score = (100 - p_used, 100 - s_used)
            if score > best_score:
                best_score = score
                best_acc = acc

        if best_acc:
            return best_acc, ""
        # Fallback to active account if probe failed or all are full (so first attempt still reports real server message)
        if not exclude_ids:
            active = next((a for a in accounts if a.is_active_in_switcher), accounts[0])
            return active, ""
        return None, "У остальных аккаунтов тоже закончился лимит."

    def _release_lock_if_needed(self, thread_id: str | None, auto_close_codex: bool) -> bool:
        if not thread_id or not is_thread_locked(thread_id):
            return True
        if not auto_close_codex:
            self._emit(
                {
                    "type": "notice",
                    "level": "warn",
                    "text": "Чат открыт и заблокирован в Codex Desktop. Закройте Codex Desktop или включите авто-освобождение.",
                }
            )
            return False
        if is_codex_desktop_running():
            self._emit(
                {
                    "type": "notice",
                    "level": "info",
                    "text": "Освобождаю блокировку чата (временно закрываю Codex Desktop)...",
                }
            )
            stop_codex_desktop(wait_timeout_sec=10.0)
        for _ in range(16):
            if not is_thread_locked(thread_id):
                return True
            time.sleep(0.4)
        return not is_thread_locked(thread_id)

    def _build_cmd(
        self,
        codex_exe: str,
        req: ChatSendRequest,
        thread_id: str | None,
        prompt: str,
        images: list[str],
    ) -> list[str]:
        if thread_id:
            cmd = [codex_exe, "exec", "resume", "--skip-git-repo-check", "--json"]
            if req.access_mode == "full":
                cmd.append("--dangerously-bypass-approvals-and-sandbox")
            elif req.access_mode == "workspace":
                cmd.extend(["--approvals-reviewer", "auto-review"])
            if req.model:
                cmd.extend(["--model", req.model])
            if req.effort:
                cmd.extend(["--effort", req.effort])
            for img in images:
                cmd.extend(["--image", img])
            cmd.append(thread_id)
            cmd.append(prompt)
            return cmd

        # Brand-new chat
        cmd = [codex_exe, "exec", "--skip-git-repo-check", "--json"]
        if req.access_mode == "full":
            cmd.append("--dangerously-bypass-approvals-and-sandbox")
        elif req.access_mode == "readonly":
            cmd.extend(["--sandbox", "read-only"])
        else:
            cmd.append("--approve-for-me")
        if req.cwd and pathlib.Path(req.cwd).exists():
            cmd.extend(["-C", req.cwd])
        if req.model:
            cmd.extend(["--model", req.model])
        if req.effort:
            cmd.extend(["--effort", req.effort])
        for img in images:
            cmd.extend(["--image", img])
        cmd.append(prompt)
        return cmd

    def _run_worker(self, req: ChatSendRequest) -> None:
        self.started_at = time.time()
        self.active_thread_id = req.thread_id
        cfg = self._cfg_loader()

        try:
            codex_exe = find_codex_exe(cfg.codex_exe)
        except Exception as exc:
            self._emit({"type": "error", "text": str(exc)})
            self._emit({"type": "done", "ok": False, "thread_id": self.active_thread_id})
            return

        tried_accounts: set[str] = set()
        current_thread_id = req.thread_id
        current_prompt = req.prompt
        current_images = list(req.images or [])
        preferred_acc_id = req.account_id
        max_failovers = 4 if req.auto_switch_on_limit else 1

        try:
            for attempt in range(max_failovers):
                if self._stop_event.is_set():
                    break

                acc, err_pick = self._select_account(cfg, codex_exe, preferred_acc_id, tried_accounts)
                if acc is None:
                    self._emit({"type": "error", "text": err_pick or "Нет свободного аккаунта."})
                    break

                tried_accounts.add(acc.id)
                preferred_acc_id = "auto"  # subsequent failover attempts pick any other free account
                self.active_account_label = acc.masked_email

                if current_thread_id:
                    if not self._release_lock_if_needed(current_thread_id, req.auto_close_codex):
                        self._emit({"type": "error", "text": "Не удалось снять блокировку чата (открыт в другом процессе)."})
                        break

                switch_active_account(cfg, acc, restart_desktop=False)
                self._emit(
                    {
                        "type": "turn_started",
                        "thread_id": current_thread_id,
                        "account": acc.masked_email,
                        "attempt": attempt + 1,
                        "started_at": self.started_at,
                    }
                )

                cmd = self._build_cmd(codex_exe, req, current_thread_id, current_prompt, current_images)
                run_cwd = None
                if req.cwd and pathlib.Path(req.cwd).exists():
                    run_cwd = req.cwd
                elif current_thread_id:
                    run_cwd = get_thread_cwd(current_thread_id)

                proc = subprocess.Popen(
                    cmd,
                    cwd=run_cwd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=CREATE_NO_WINDOW,
                )
                self._proc = proc
                errors: list[str] = []

                try:
                    assert proc.stdout is not None
                    while True:
                        if self._stop_event.is_set():
                            proc.terminate()
                            break
                        line = proc.stdout.readline()
                        if not line:
                            if proc.poll() is not None:
                                break
                            time.sleep(0.1)
                            continue
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            ev = json.loads(line)
                        except json.JSONDecodeError:
                            continue

                        ev_type = str(ev.get("type") or "")
                        if ev_type == "thread.started" and ev.get("thread_id"):
                            current_thread_id = str(ev["thread_id"])
                            self.active_thread_id = current_thread_id
                            self._emit({"type": "thread_created", "thread_id": current_thread_id})
                        elif ev_type in ("item.started", "item.updated", "item.completed"):
                            raw_item = ev.get("item")
                            if isinstance(raw_item, dict):
                                norm = _normalize_live_exec_item(raw_item)
                                if norm:
                                    self._emit({"type": "item", "event": ev_type, "thread_id": current_thread_id, "item": norm})
                        elif ev_type in ("error", "turn.failed"):
                            m = ev.get("message") or (ev.get("error") or {}).get("message") or str(ev)
                            errors.append(str(m))

                    rc = proc.wait(timeout=15)
                    stderr_tail = (proc.stderr.read() if proc.stderr else "").strip()[-400:]
                finally:
                    self._proc = None
                    auth_file = pathlib.Path(cfg.codex_auth_file)
                    if auth_file.exists():
                        try:
                            sync_refreshed_tokens(cfg, acc, json.loads(auth_file.read_text(encoding="utf-8")))
                        except Exception:
                            pass

                if self._stop_event.is_set():
                    self._emit({"type": "notice", "level": "warn", "text": "Генерация остановлена пользователем."})
                    break

                if rc == 0 and not errors:
                    self._emit({"type": "done", "ok": True, "thread_id": current_thread_id})
                    return

                err_text = redact_text(" | ".join(errors) or stderr_tail or f"exit code {rc}")
                if req.auto_switch_on_limit and _is_rate_limit_error(err_text) and current_thread_id and attempt + 1 < max_failovers:
                    self._emit(
                        {
                            "type": "notice",
                            "level": "warn",
                            "text": f"⚡ Лимит исчерпан на {acc.masked_email} — переключаюсь на следующий свободный аккаунт и продолжаю...",
                        }
                    )
                    current_prompt = "продолжай"
                    current_images = []
                    time.sleep(1.5)
                    continue

                self._emit({"type": "error", "text": err_text})
                break

            self._emit({"type": "done", "ok": False, "thread_id": current_thread_id})
        except Exception as exc:
            logger.exception("Chat runner error")
            self._emit({"type": "error", "text": redact_text(str(exc))})
            self._emit({"type": "done", "ok": False, "thread_id": current_thread_id})
        finally:
            self.started_at = None
