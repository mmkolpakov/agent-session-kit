"""Sleep-safe overnight continuity primitives: JSON task DAG, async escalation inbox,
1-screen morning digest, and vendor-agnostic fresh-context outer loop.

Design invariants (Anthropic Long-Running Harnesses, HumanLayer 12-Factor Agents):
- Disk JSON/JSONL protected by advisory `fcntl.flock` is the single source of truth.
- Crash recovery: stale `in_progress` tasks are reclaimed back to `pending` on loop start.
- Default-FAIL: tasks with an `oracle_cmd` cannot close as `done` without a passing JSON
  receipt bound to that `task_id` (and matching `oracle_cmd` if present).
- Non-blocking HITL: hitting `max_attempts` appends a 2-3 option ticket to `inbox.jsonl`,
  marks the task `blocked`, and advances to the next `ready` task; resolving a ticket
  can atomically unblock/skip the task in `tasks.json`.
- Hard 100% budget pause: workers report wave spend via `ASKIT_TASK_SPEND_FILE`, and the
  outer loop halts immediately when `spent_usd >= budget_usd` (or `.ai/STOP` exists).
- Zero vendor or sibling-repo coupling: worker and oracle are plain shell commands.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import math
import os
import re
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Iterator, Sequence

from .redact import redact_text

TASK_SCHEMA_VERSION = 1
VALID_TASK_STATUSES = ("pending", "in_progress", "done", "blocked", "skipped")
DEFAULT_TASKS_FILE = ".ai/tasks.json"
DEFAULT_INBOX_FILE = ".ai/inbox.jsonl"
DEFAULT_DIGEST_FILE = ".ai/digest.md"
DEFAULT_HEARTBEAT_FILE = ".ai/heartbeat.json"

_PERMANENT_ERROR_RE = re.compile(
    r"(syntaxerror|certificate[_\s]+verify[_\s]+failed|self[_\s-]+signed\s+certificate|"
    r"unexpected\s+eof\s+while\s+parsing|sslv3_alert_bad_certificate)",
    re.IGNORECASE,
)

_TRANSIENT_ERROR_RE = re.compile(
    r"(connection\s+(?:reset|refused|aborted|closed)|remote\s+end\s+closed\s+connection|"
    r"(?:read|connect|connection|socket|request|upstream|gateway|worker)\s+timed?\s*out|"
    r"network\s+is\s+unreachable|temporary\s+failure\s+in\s+name\s+resolution|"
    r"name\s+or\s+service\s+not\s+known|broken\s+pipe|"
    r"\b(?:econnreset|etimedout|econnrefused|ehostunreach|enetunreach)\b|"
    r"ssl[^\n]{0,40}(?:eof|timed?\s*out|handshake\s+failed|reset)|"
    r"\bhttp(?:/[\d.]+)?\s*(?:429|500|502|503|504|520|522|524|525)\b|"
    r"\bstatus[_\s=:]+(?:429|500|502|503|504|520|522|524|525)\b|"
    r"\b(?:429\s+too\s+many\s+requests|500\s+internal\s+server\s+error|"
    r"502\s+bad\s+gateway|503\s+service\s+unavailable|504\s+gateway\s+timeout)\b|"
    r"unexpected\s+eof\s+(?:from|while\s+reading|on\s+socket|in\s+stream))",
    re.IGNORECASE,
)


def _is_transient_worker_error(err: str) -> bool:
    if not err or _PERMANENT_ERROR_RE.search(err):
        return False
    return bool(_TRANSIENT_ERROR_RE.search(err))


def _is_pid_alive(pid: Any) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _sleep_interruptible(seconds: float, stop_file: Path) -> bool:
    """Sleep up to `seconds`, waking early (returning True) if `stop_file` appears."""
    rem = float(seconds)
    if not math.isfinite(rem) or rem <= 0.0:
        return stop_file.exists()
    while rem > 0.0:
        if stop_file.exists():
            return True
        step = min(0.5, rem)
        time.sleep(step)
        rem -= step
    return stop_file.exists()


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _resolve_under_root(path: str | Path, root: Path) -> Path:
    p = Path(path)
    return p if p.is_absolute() else (root / p)


@contextlib.contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    lock_path = path.parent / f".{path.name}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def _runner_lock(tasks_path: Path) -> Iterator[None]:
    """Serialize sleep-loop workers for one task file, including worker execution."""
    lock_path = tasks_path.parent / f".{tasks_path.name}.runner.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_name = tf.name
            json.dump(payload, tf, indent=2, ensure_ascii=False)
            tf.write("\n")
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
        tmp_name = None
    finally:
        if tmp_name and os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_name = tf.name
            tf.write(text)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
        tmp_name = None
    finally:
        if tmp_name and os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def load_tasks(path: str | Path) -> dict[str, Any]:
    p = Path(path)
    if not p.is_file():
        return {"schema_version": TASK_SCHEMA_VERSION, "budget_usd": 5.0, "spent_usd": 0.0, "tasks": []}
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
        raise ValueError(f"Invalid tasks ledger format in {p}")
    return data


def init_tasks(path: str | Path, *, budget_usd: float = 5.0, force: bool = False) -> dict[str, Any]:
    p = Path(path)
    with _file_lock(p):
        if p.is_file() and not force:
            return load_tasks(p)
        data: dict[str, Any] = {
            "schema_version": TASK_SCHEMA_VERSION,
            "budget_usd": max(0.0, float(budget_usd)),
            "spent_usd": 0.0,
            "created_at": _utc_now(),
            "updated_at": _utc_now(),
            "tasks": [],
        }
        _atomic_write_json(p, data)
        return data


def _has_cycle(tasks: list[dict[str, Any]]) -> bool:
    adj = {str(t.get("id")): list(t.get("depends_on") or []) for t in tasks}
    visiting: set[str] = set()
    visited: set[str] = set()

    def dfs(node: str) -> bool:
        if node in visiting:
            return True
        if node in visited:
            return False
        visiting.add(node)
        for nxt in adj.get(node, ()):
            if nxt in adj and dfs(nxt):
                return True
        visiting.remove(node)
        visited.add(node)
        return False

    return any(dfs(n) for n in adj)


def add_task(
    path: str | Path,
    *,
    task_id: str,
    title: str,
    goal: str,
    oracle_cmd: str = "",
    depends_on: Sequence[str] = (),
    max_attempts: int = 3,
    budget_usd: float | None = None,
) -> dict[str, Any]:
    p = Path(path)
    tid = task_id.strip()
    if not tid:
        raise ValueError("task_id must be non-empty")
    deps = [d.strip() for d in depends_on if str(d).strip()]
    if tid in deps:
        raise ValueError(f"Task {tid!r} cannot depend on itself")
    with _file_lock(p):
        data = load_tasks(p)
        existing_ids = {t.get("id") for t in data["tasks"]}
        if tid in existing_ids:
            raise ValueError(f"Task {tid!r} already exists in {p}")
        missing_deps = [d for d in deps if d not in existing_ids]
        if missing_deps:
            raise ValueError(f"Task {tid!r} depends on unknown task(s): {missing_deps}")
        entry: dict[str, Any] = {
            "id": tid,
            "title": title.strip(),
            "goal": goal.strip(),
            "oracle_cmd": oracle_cmd.strip(),
            "depends_on": deps,
            "status": "pending",
            "attempts": 0,
            "max_attempts": max(1, int(max_attempts)),
            "budget_usd": float(budget_usd) if budget_usd is not None else None,
            "spent_usd": 0.0,
            "receipt_path": None,
            "diff_ref": None,
            "last_error": None,
            "updated_at": _utc_now(),
        }
        data["tasks"].append(entry)
        if _has_cycle(data["tasks"]):
            raise ValueError(f"Adding task {tid!r} introduces a dependency cycle")
        data["updated_at"] = _utc_now()
        _atomic_write_json(p, data)
        return entry


def get_ready_tasks(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Return unblocked `pending` tasks whose dependencies are all `done` and attempts remain."""
    done_ids = {t.get("id") for t in data.get("tasks", []) if t.get("status") == "done"}
    ready: list[dict[str, Any]] = []
    for t in data.get("tasks", []):
        if t.get("status") != "pending":
            continue
        if int(t.get("attempts", 0)) >= int(t.get("max_attempts", 3)):
            continue
        deps = t.get("depends_on") or []
        if all(d in done_ids for d in deps):
            ready.append(t)
    return ready


def _find_task(data: dict[str, Any], task_id: str) -> dict[str, Any]:
    for t in data.get("tasks", []):
        if t.get("id") == task_id:
            return t
    raise KeyError(f"Task {task_id!r} not found")


def _receipt_is_pass(
    receipt_path: str | Path,
    *,
    expected_task_id: str,
    expected_oracle_cmd: str = "",
) -> bool:
    p = Path(receipt_path)
    if not p.is_file():
        return False
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(obj, dict):
        return False
    rec_tid = obj.get("task_id")
    if str(rec_tid or "") != expected_task_id:
        return False
    if expected_oracle_cmd and str(obj.get("oracle_cmd") or "").strip() != expected_oracle_cmd.strip():
        return False
    verdict = str(obj.get("verdict") or obj.get("status") or "").upper()
    return verdict == "PASS" or obj.get("ok") is True


def complete_task(
    path: str | Path,
    task_id: str,
    *,
    receipt_path: str | None = None,
    diff_ref: str | None = None,
    spent_usd: float = 0.0,
    allow_no_oracle: bool = False,
) -> dict[str, Any]:
    """Mark a task `done` under Default-FAIL (requires passing task-bound receipt when `oracle_cmd` is set)."""
    p = Path(path)
    with _file_lock(p):
        data = load_tasks(p)
        t = _find_task(data, task_id)
        oracle_cmd = str(t.get("oracle_cmd") or "")
        if oracle_cmd and not allow_no_oracle:
            if not receipt_path or not _receipt_is_pass(
                receipt_path, expected_task_id=task_id, expected_oracle_cmd=oracle_cmd
            ):
                raise ValueError(
                    f"Default-FAIL: task {task_id!r} defines oracle_cmd and requires a passing JSON receipt matching task_id"
                )
        t["status"] = "done"
        if receipt_path:
            t["receipt_path"] = str(receipt_path)
        if diff_ref:
            t["diff_ref"] = str(diff_ref)
        if spent_usd > 0:
            t["spent_usd"] = round(float(t.get("spent_usd") or 0.0) + float(spent_usd), 6)
            data["spent_usd"] = round(float(data.get("spent_usd") or 0.0) + float(spent_usd), 6)
        t["last_error"] = None
        t["updated_at"] = _utc_now()
        data["updated_at"] = _utc_now()
        _atomic_write_json(p, data)
        return t


def add_inbox_ticket(
    inbox_path: str | Path,
    *,
    task_id: str,
    question: str,
    options: Sequence[str],
    default_option: str = "",
    diff_ref: str | None = None,
) -> dict[str, Any]:
    opts = [o.strip() for o in options if str(o).strip()]
    if len(opts) < 2:
        raise ValueError("Escalation ticket must provide at least 2 concrete options")
    ticket = {
        "ticket_id": f"inc_{uuid.uuid4().hex[:10]}",
        "task_id": task_id.strip(),
        "question": redact_text(question.strip()),
        "options": opts,
        "default_option": default_option.strip() or opts[0],
        "diff_ref": diff_ref,
        "status": "open",
        "choice": None,
        "created_at": _utc_now(),
        "resolved_at": None,
    }
    p = Path(inbox_path)
    with _file_lock(p):
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(ticket, ensure_ascii=False) + "\n")
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
    return ticket


def load_inbox(inbox_path: str | Path) -> list[dict[str, Any]]:
    p = Path(inbox_path)
    if not p.is_file():
        return []
    tickets: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for raw in p.read_text(encoding="utf-8").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        tid = str(obj.get("ticket_id") or "")
        if not tid:
            continue
        if tid not in tickets:
            order.append(tid)
        tickets[tid] = obj
    return [tickets[tid] for tid in order]


VALID_INBOX_ACTIONS = ("auto", "retry", "skip", "none")


def resolve_inbox_ticket(
    inbox_path: str | Path,
    ticket_id: str,
    choice: str,
    *,
    tasks_path: str | Path | None = None,
    action: str = "auto",
) -> dict[str, Any]:
    p = Path(inbox_path)
    choice_s = choice.strip()
    act = (action or "auto").strip().lower()
    if act not in VALID_INBOX_ACTIONS:
        raise ValueError(f"Invalid inbox action {action!r}; expected one of {VALID_INBOX_ACTIONS}")
    if act == "auto":
        low = choice_s.lower()
        if low.startswith("retry"):
            effective_action = "retry"
        elif low.startswith("defer") or low.startswith("skip"):
            effective_action = "skip"
        else:
            effective_action = "none"
    else:
        effective_action = act

    with _file_lock(p):
        items = load_inbox(p)
        target = None
        for it in items:
            if it.get("ticket_id") == ticket_id:
                target = dict(it)
                break
        if target is None:
            raise KeyError(f"Inbox ticket {ticket_id!r} not found")
        target["status"] = "resolved"
        target["choice"] = choice_s
        target["action"] = effective_action
        target["resolved_at"] = _utc_now()
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(target, ensure_ascii=False) + "\n")

    # Optionally reflect resolution back into tasks.json so human choices take effect
    if tasks_path is not None and effective_action in ("retry", "skip") and Path(tasks_path).is_file():
        tp = Path(tasks_path)
        with _file_lock(tp):
            data = load_tasks(tp)
            try:
                t = _find_task(data, str(target.get("task_id") or ""))
            except KeyError:
                t = None
            if t is not None and t.get("status") == "blocked":
                if effective_action == "retry":
                    t["status"] = "pending"
                    t["attempts"] = 0
                    t["last_error"] = None
                    t["updated_at"] = _utc_now()
                    data["updated_at"] = _utc_now()
                    _atomic_write_json(tp, data)
                elif effective_action == "skip":
                    t["status"] = "skipped"
                    t["updated_at"] = _utc_now()
                    data["updated_at"] = _utc_now()
                    _atomic_write_json(tp, data)
    return target


def fail_task(
    path: str | Path,
    task_id: str,
    *,
    reason: str,
    inbox_path: str | Path = DEFAULT_INBOX_FILE,
    spent_usd: float = 0.0,
    diff_ref: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Record a failed attempt; auto-block & append non-blocking escalation ticket at max_attempts."""
    p = Path(path)
    ticket: dict[str, Any] | None = None
    need_ticket_args: dict[str, Any] | None = None
    with _file_lock(p):
        data = load_tasks(p)
        t = _find_task(data, task_id)
        t["attempts"] = int(t.get("attempts", 0)) + 1
        t["last_error"] = redact_text(reason.strip())[:400]
        if diff_ref:
            t["diff_ref"] = str(diff_ref)
        if spent_usd > 0:
            t["spent_usd"] = round(float(t.get("spent_usd") or 0.0) + float(spent_usd), 6)
            data["spent_usd"] = round(float(data.get("spent_usd") or 0.0) + float(spent_usd), 6)

        if t["attempts"] >= int(t.get("max_attempts", 3)):
            t["status"] = "blocked"
            need_ticket_args = {
                "task_id": task_id,
                "question": f"Task {task_id} ({t.get('title')}) failed {t['attempts']}x: {t['last_error']}",
                "options": [
                    "retry-with-hint (reset attempts & add constraint)",
                    "split-task (break into smaller subtasks)",
                    "defer-or-drop (mark skipped)",
                ],
                "default_option": "retry-with-hint (reset attempts & add constraint)",
                "diff_ref": t.get("diff_ref"),
            }
        else:
            t["status"] = "pending"
        t["updated_at"] = _utc_now()
        data["updated_at"] = _utc_now()
        _atomic_write_json(p, data)
        result_task = dict(t)

    if need_ticket_args is not None:
        ticket = add_inbox_ticket(inbox_path, **need_ticket_args)
    return result_task, ticket


def build_morning_digest(
    tasks_path: str | Path = DEFAULT_TASKS_FILE,
    inbox_path: str | Path = DEFAULT_INBOX_FILE,
) -> tuple[str, dict[str, Any]]:
    """Build a 1-screen morning digest (<=10 min review) from tasks.json + inbox.jsonl."""
    data = load_tasks(tasks_path)
    tasks = data.get("tasks", [])
    inbox = load_inbox(inbox_path)
    open_tickets = [t for t in inbox if t.get("status") == "open"]

    done = [t for t in tasks if t.get("status") == "done"]
    blocked = [t for t in tasks if t.get("status") == "blocked"]
    skipped = [t for t in tasks if t.get("status") == "skipped"]
    pending = [t for t in tasks if t.get("status") in ("pending", "in_progress")]
    budget = float(data.get("budget_usd") or 0.0)
    spent = float(data.get("spent_usd") or 0.0)

    lines = [
        f"# Morning Digest ({_utc_now()})",
        "",
        f"- **Progress:** {len(done)}/{len(tasks)} done · {len(blocked)} blocked · {len(skipped)} skipped · {len(pending)} remaining",
        f"- **Budget:** ${spent:.4f} / ${budget:.2f}" + (" **(PAUSED AT CAP)**" if spent >= budget else ""),
        f"- **Open decisions:** {len(open_tickets)}",
        "",
        "## DONE",
    ]
    if done:
        for t in done:
            ref = f" · diff={t['diff_ref']}" if t.get("diff_ref") else ""
            rec = f" · receipt={t['receipt_path']}" if t.get("receipt_path") else ""
            lines.append(f"- `{t['id']}` — {t['title']}{ref}{rec}")
    else:
        lines.append("- *(none)*")

    lines.append("")
    lines.append("## BLOCKED / DECISIONS NEEDED")
    if open_tickets:
        for idx, tk in enumerate(open_tickets, 1):
            lines.append(f"{idx}. **`{tk['ticket_id']}`** (task `{tk['task_id']}`): {tk['question']}")
            for oi, opt in enumerate(tk.get("options") or [], 1):
                star = " *(default)*" if opt == tk.get("default_option") else ""
                lines.append(f"   - ({oi}) {opt}{star}")
            if tk.get("diff_ref"):
                lines.append(f"   - ref: `{tk['diff_ref']}`")
    elif blocked:
        for t in blocked:
            lines.append(f"- `{t['id']}` — {t['title']} ({t.get('last_error') or 'blocked'})")
    else:
        lines.append("- *(none — zero human decisions required)*")

    lines.append("")
    lines.append("## REMAINING")
    if pending:
        for t in pending:
            lines.append(f"- `{t['id']}` ({t['status']}, attempts={t.get('attempts',0)}/{t.get('max_attempts',3)}) — {t['title']}")
    else:
        lines.append("- *(queue empty)*")

    summary = {
        "generated_at": _utc_now(),
        "total": len(tasks),
        "done": len(done),
        "blocked": len(blocked),
        "skipped": len(skipped),
        "remaining": len(pending),
        "open_tickets": len(open_tickets),
        "budget_usd": budget,
        "spent_usd": spent,
    }
    return "\n".join(lines) + "\n", summary


def _reclaim_stale_in_progress(tasks_path: Path) -> int:
    """Crash recovery: reset any leftover `in_progress` tasks to `pending` on loop start."""
    reclaimed = 0
    with _file_lock(tasks_path):
        data = load_tasks(tasks_path)
        for t in data.get("tasks", []):
            if t.get("status") == "in_progress":
                t["status"] = "pending"
                t["last_error"] = "reclaimed stale in_progress after prior crash/interrupt"
                t["updated_at"] = _utc_now()
                reclaimed += 1
        if reclaimed:
            data["updated_at"] = _utc_now()
            _atomic_write_json(tasks_path, data)
    return reclaimed


def _read_wave_spend(spend_file: Path) -> float:
    if not spend_file.is_file():
        return 0.0
    try:
        raw = spend_file.read_text(encoding="utf-8").strip()
        if not raw:
            return 0.0
        if raw.startswith("{"):
            obj = json.loads(raw)
            if isinstance(obj, dict):
                raw_val = obj.get("spent_usd", obj.get("usd"))
                if isinstance(raw_val, bool):
                    return 0.0
                val = float(raw_val)
            else:
                return 0.0
        else:
            val = float(raw)
        return val if math.isfinite(val) and val > 0.0 else 0.0
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return 0.0


def build_live_status(
    tasks_path: str | Path = DEFAULT_TASKS_FILE,
    inbox_path: str | Path = DEFAULT_INBOX_FILE,
    heartbeat_path: str | Path = DEFAULT_HEARTBEAT_FILE,
) -> tuple[str, dict[str, Any]]:
    """Build a 1-screen live status & velocity snapshot (zero LLM calls, disk-only)."""
    tp = Path(tasks_path)
    ip = Path(inbox_path)
    hp = Path(heartbeat_path)

    if tp.is_file():
        data = load_tasks(tp)
        tasks = list(data.get("tasks", []))
        budget = float(data.get("budget_usd") or 0.0)
        spent = float(data.get("spent_usd") or 0.0)
        ready = get_ready_tasks(data)
    else:
        tasks = []
        budget = 0.0
        spent = 0.0
        ready = []

    done = [t for t in tasks if t.get("status") == "done"]
    in_prog = [t for t in tasks if t.get("status") == "in_progress"]
    blocked = [t for t in tasks if t.get("status") == "blocked"]
    skipped = [t for t in tasks if t.get("status") == "skipped"]
    open_tickets = [tk for tk in load_inbox(ip) if tk.get("status") == "open"]

    hb: dict[str, Any] = {}
    if hp.is_file():
        try:
            raw_hb = json.loads(hp.read_text(encoding="utf-8"))
            if isinstance(raw_hb, dict):
                hb = raw_hb
        except (OSError, json.JSONDecodeError):
            hb = {}

    hb_pid = hb.get("pid")
    hb_state = str(hb.get("status") or "")
    pid_alive = _is_pid_alive(hb_pid)
    if hb_state == "running":
        runner_state = "RUNNING" if pid_alive else "STALE_CRASHED"
    elif hb_state:
        runner_state = hb_state.upper()
    else:
        runner_state = "NOT_STARTED"

    durs = [float(x) for x in (hb.get("wave_durations_s") or []) if isinstance(x, (int, float)) and x > 0]
    raw_avg = (sum(durs) / len(durs)) if durs else 0.0
    avg_wave_s = round(raw_avg, 2) if raw_avg > 0 else 0.0
    waves_per_hr = round(3600.0 / raw_avg, 1) if raw_avg > 0 else 0.0
    active_task = hb.get("active_task_id") or (in_prog[0]["id"] if in_prog else None)
    transient_retries = int(hb.get("transient_retries") or 0)
    last_event = str(hb.get("last_event") or "-")
    stop_reason = hb.get("stop_reason")
    updated_at = str(hb.get("updated_at") or "-")

    summary = {
        "checked_at": _utc_now(),
        "runner_state": runner_state,
        "pid": hb_pid,
        "pid_alive": pid_alive,
        "active_task_id": active_task,
        "total": len(tasks),
        "done": len(done),
        "in_progress": len(in_prog),
        "ready": len(ready),
        "blocked": len(blocked),
        "skipped": len(skipped),
        "open_tickets": len(open_tickets),
        "budget_usd": budget,
        "spent_usd": spent,
        "waves_run": int(hb.get("waves_run") or 0),
        "avg_wave_s": avg_wave_s,
        "waves_per_hour": waves_per_hr,
        "transient_retries": transient_retries,
        "stop_reason": stop_reason,
        "last_event": last_event,
        "heartbeat_updated_at": updated_at,
    }

    pid_str = f" (pid={hb_pid}, alive={'yes' if pid_alive else 'no'})" if hb_pid else ""
    vel_str = f"{waves_per_hr:.1f} waves/hr (avg {avg_wave_s:.1f}s)" if avg_wave_s > 0 else "n/a"
    lines = [
        f"# Live Runner Status ({summary['checked_at']})",
        f"- **Runner:** {runner_state}{pid_str} · updated={updated_at}",
        f"- **Active task:** `{active_task}`" if active_task else "- **Active task:** *(idle)*",
        f"- **Queue:** {len(done)}/{len(tasks)} done · {len(ready)} ready · {len(in_prog)} in_progress · {len(blocked)} blocked · {len(skipped)} skipped",
        f"- **Velocity:** {vel_str} · waves={summary['waves_run']} · transient_retries={transient_retries}",
        f"- **Budget:** ${spent:.4f} / ${budget:.2f} · open_decisions={len(open_tickets)}",
        f"- **Last event:** {last_event}",
    ]
    if stop_reason:
        lines.append(f"- **Stop reason:** `{stop_reason}`")
    return "\n".join(lines) + "\n", summary


def _requeue_transient_task(tasks_path: Path, task_id: str, reason: str, spent_usd: float = 0.0) -> None:
    """Return task to pending after a transient network glitch without burning attempts."""
    with _file_lock(tasks_path):
        data = load_tasks(tasks_path)
        t = _find_task(data, task_id)
        t["status"] = "pending"
        t["last_error"] = redact_text(f"transient (auto-retrying): {reason.strip()}")[:400]
        if spent_usd > 0:
            t["spent_usd"] = round(float(t.get("spent_usd") or 0.0) + float(spent_usd), 6)
            data["spent_usd"] = round(float(data.get("spent_usd") or 0.0) + float(spent_usd), 6)
        t["updated_at"] = _utc_now()
        data["updated_at"] = _utc_now()
        _atomic_write_json(tasks_path, data)


def _run_sleep_loop_unlocked(
    *,
    tasks_path: str | Path = DEFAULT_TASKS_FILE,
    inbox_path: str | Path = DEFAULT_INBOX_FILE,
    digest_path: str | Path = DEFAULT_DIGEST_FILE,
    heartbeat_path: str | Path = DEFAULT_HEARTBEAT_FILE,
    worker_cmd: str,
    cwd: str | Path = ".",
    max_waves: int = 10,
    budget_usd: float | None = None,
    stop_file: str | Path = ".ai/STOP",
    wave_timeout_s: int = 600,
    oracle_timeout_s: int = 180,
    retry_backoff_s: float = 15.0,
    max_transient_retries: int = 3,
) -> dict[str, Any]:
    """Fresh-context unattended outer loop over `tasks.json` with crash recovery, heartbeat status, transient network auto-resume, hard budget pause & Default-FAIL."""
    root = Path(cwd).resolve()
    tpath = _resolve_under_root(tasks_path, root)
    ipath = _resolve_under_root(inbox_path, root)
    dpath = _resolve_under_root(digest_path, root)
    hpath = _resolve_under_root(heartbeat_path, root)
    spath = _resolve_under_root(stop_file, root)

    if hpath.resolve() in {tpath.resolve(), ipath.resolve(), dpath.resolve(), spath.resolve()}:
        raise ValueError(f"heartbeat_path {hpath} must not collide with tasks/inbox/digest/stop files")
    backoff_s = float(retry_backoff_s)
    if not math.isfinite(backoff_s) or backoff_s < 0.0 or backoff_s > 3600.0:
        raise ValueError(f"retry_backoff_s must be a finite number in [0, 3600], got {retry_backoff_s!r}")

    reclaimed = _reclaim_stale_in_progress(tpath)
    waves_run = 0
    transient_retries_total = 0
    transient_by_task: dict[str, int] = {}
    wave_durations: list[float] = []
    stop_reason = "queue_empty"
    receipts_dir = tpath.parent / "wave_receipts"
    receipts_dir.mkdir(parents=True, exist_ok=True)
    max_t_retries = max(0, int(max_transient_retries))

    hb: dict[str, Any] = {
        "schema_version": 1,
        "pid": os.getpid(),
        "status": "running",
        "started_at": _utc_now(),
        "updated_at": _utc_now(),
        "active_task_id": None,
        "waves_run": 0,
        "transient_retries": 0,
        "wave_durations_s": [],
        "last_event": f"started (reclaimed_in_progress={reclaimed})",
        "stop_reason": None,
    }

    def _write_hb(event: str, *, active_task_id: str | None = None, status: str = "running", final_reason: str | None = None) -> None:
        hb["status"] = status
        hb["updated_at"] = _utc_now()
        hb["active_task_id"] = active_task_id
        hb["waves_run"] = waves_run
        hb["transient_retries"] = transient_retries_total
        hb["wave_durations_s"] = wave_durations[-50:]
        hb["last_event"] = redact_text(event)[:240]
        hb["stop_reason"] = final_reason
        _atomic_write_json(hpath, hb)

    _write_hb(hb["last_event"])

    while waves_run < max(1, int(max_waves)):
        if spath.exists():
            stop_reason = "stop_file"
            break
        data = load_tasks(tpath)
        cap = float(budget_usd) if budget_usd is not None else float(data.get("budget_usd") or 0.0)
        spent = float(data.get("spent_usd") or 0.0)
        if spent >= cap:
            stop_reason = "budget_hard_pause"
            break
        ready = get_ready_tasks(data)
        if not ready:
            stop_reason = "queue_empty"
            break

        task = ready[0]
        tid = str(task["id"])
        with _file_lock(tpath):
            fresh_data = load_tasks(tpath)
            t_ref = _find_task(fresh_data, tid)
            t_ref["status"] = "in_progress"
            t_ref["updated_at"] = _utc_now()
            _atomic_write_json(tpath, fresh_data)

        wave_t0 = time.monotonic()
        attempt_idx = waves_run + 1
        _write_hb(f"running wave {attempt_idx} task {tid}", active_task_id=tid)
        spend_file = receipts_dir / f".{tid}_wave{attempt_idx}_{transient_retries_total}.spend"
        if spend_file.exists():
            spend_file.unlink()

        env = dict(os.environ)
        env["ASKIT_TASK_ID"] = tid
        env["ASKIT_TASK_TITLE"] = str(task.get("title") or "")
        env["ASKIT_TASK_GOAL"] = str(task.get("goal") or "")
        env["ASKIT_TASK_ORACLE_CMD"] = str(task.get("oracle_cmd") or "")
        env["ASKIT_TASKS_FILE"] = str(tpath)
        env["ASKIT_INBOX_FILE"] = str(ipath)
        env["ASKIT_TASK_SPEND_FILE"] = str(spend_file)

        worker_err: str | None = None
        try:
            wproc = subprocess.run(
                worker_cmd,
                shell=True,
                cwd=str(root),
                env=env,
                capture_output=True,
                text=True,
                timeout=max(5, int(wave_timeout_s)),
                stdin=subprocess.DEVNULL,
            )
            if wproc.returncode != 0:
                snippet = " ".join((wproc.stderr or wproc.stdout or "").split())[:240]
                worker_err = f"worker exited {wproc.returncode}: {snippet}"
        except subprocess.TimeoutExpired:
            worker_err = f"worker timed out after {wave_timeout_s}s"

        wave_spend = _read_wave_spend(spend_file)
        if spend_file.exists():
            try:
                spend_file.unlink()
            except OSError:
                pass

        if worker_err:
            if _is_transient_worker_error(worker_err) and transient_by_task.get(tid, 0) < max_t_retries:
                transient_by_task[tid] = transient_by_task.get(tid, 0) + 1
                transient_retries_total += 1
                _requeue_transient_task(tpath, tid, worker_err, spent_usd=wave_spend)
                _write_hb(
                    f"transient error on {tid} (retry {transient_by_task[tid]}/{max_t_retries} after {backoff_s:.0f}s): {worker_err}",
                    active_task_id=tid,
                )
                if _sleep_interruptible(backoff_s, spath):
                    stop_reason = "stop_file"
                    break
                continue
            waves_run += 1
            wave_durations.append(round(max(0.001, time.monotonic() - wave_t0), 3))
            fail_task(tpath, tid, reason=worker_err, inbox_path=ipath, spent_usd=wave_spend)
            _write_hb(f"wave {waves_run} {tid} worker failed", active_task_id=None)
            continue

        waves_run += 1
        oracle_cmd = str(task.get("oracle_cmd") or "").strip()
        if not oracle_cmd:
            wave_durations.append(round(max(0.001, time.monotonic() - wave_t0), 3))
            fail_task(
                tpath,
                tid,
                reason="Default-FAIL: task has no oracle_cmd configured",
                inbox_path=ipath,
                spent_usd=wave_spend,
            )
            _write_hb(f"wave {waves_run} {tid} missing oracle_cmd", active_task_id=None)
            continue

        oracle_ok = False
        oracle_msg = ""
        try:
            oproc = subprocess.run(
                oracle_cmd,
                shell=True,
                cwd=str(root),
                env=env,
                capture_output=True,
                text=True,
                timeout=max(5, int(oracle_timeout_s)),
                stdin=subprocess.DEVNULL,
            )
            oracle_ok = oproc.returncode == 0
            snippet = " ".join((oproc.stderr or oproc.stdout or "").split())[:240]
            oracle_msg = f"oracle exit={oproc.returncode}: {snippet}"
        except subprocess.TimeoutExpired:
            oracle_ok = False
            oracle_msg = f"oracle timed out after {oracle_timeout_s}s"

        rec_file = receipts_dir / f"{tid}_wave{waves_run}.json"
        _atomic_write_json(
            rec_file,
            {
                "task_id": tid,
                "wave": waves_run,
                "verdict": "PASS" if oracle_ok else "FAIL",
                "oracle_cmd": oracle_cmd,
                "detail": redact_text(oracle_msg),
                "recorded_at": _utc_now(),
            },
        )
        wave_durations.append(round(max(0.001, time.monotonic() - wave_t0), 2))

        if oracle_ok:
            complete_task(tpath, tid, receipt_path=str(rec_file), spent_usd=wave_spend)
            _write_hb(f"wave {waves_run} {tid} DONE", active_task_id=None)
        else:
            fail_task(tpath, tid, reason=oracle_msg, inbox_path=ipath, spent_usd=wave_spend)
            _write_hb(f"wave {waves_run} {tid} oracle FAIL", active_task_id=None)
    else:
        # Distinguish cleanly between hitting max_waves while work remains vs finishing on the exact last wave
        stop_reason = "max_waves" if get_ready_tasks(load_tasks(tpath)) else "queue_empty"

    _write_hb(f"stopped ({stop_reason})", active_task_id=None, status="idle", final_reason=stop_reason)
    md, summary = build_morning_digest(tpath, ipath)
    _atomic_write_text(dpath, md)
    summary["waves_run"] = waves_run
    summary["reclaimed_in_progress"] = reclaimed
    summary["transient_retries"] = transient_retries_total
    summary["stop_reason"] = stop_reason
    summary["digest_path"] = str(dpath)
    summary["heartbeat_path"] = str(hpath)
    return summary


def run_sleep_loop(
    *,
    tasks_path: str | Path = DEFAULT_TASKS_FILE,
    inbox_path: str | Path = DEFAULT_INBOX_FILE,
    digest_path: str | Path = DEFAULT_DIGEST_FILE,
    heartbeat_path: str | Path = DEFAULT_HEARTBEAT_FILE,
    worker_cmd: str,
    cwd: str | Path = ".",
    max_waves: int = 10,
    budget_usd: float | None = None,
    stop_file: str | Path = ".ai/STOP",
    wave_timeout_s: int = 600,
    oracle_timeout_s: int = 180,
    retry_backoff_s: float = 15.0,
    max_transient_retries: int = 3,
) -> dict[str, Any]:
    """Run the unattended loop while excluding a second runner on the same queue."""
    root = Path(cwd).resolve()
    tpath = _resolve_under_root(tasks_path, root)
    with _runner_lock(tpath):
        return _run_sleep_loop_unlocked(
            tasks_path=tasks_path,
            inbox_path=inbox_path,
            digest_path=digest_path,
            heartbeat_path=heartbeat_path,
            worker_cmd=worker_cmd,
            cwd=cwd,
            max_waves=max_waves,
            budget_usd=budget_usd,
            stop_file=stop_file,
            wave_timeout_s=wave_timeout_s,
            oracle_timeout_s=oracle_timeout_s,
            retry_backoff_s=retry_backoff_s,
            max_transient_retries=max_transient_retries,
        )
