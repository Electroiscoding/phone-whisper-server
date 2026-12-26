import datetime
import uuid


def _iso_now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _deep_link(public_url, workspace_id=""):
    base = str(public_url or "").rstrip("/")
    if not base:
        return ""
    if workspace_id:
        return f"{base}/swades/?workspace={workspace_id}"
    return f"{base}/swades/"


def build_routine_event(run, workspace_name="", public_url=""):
    if not isinstance(run, dict) or run.get("source") != "routine":
        return None
    status = run.get("status")
    if status not in ("done", "error"):
        return None
    raw_res = str(run.get("result") or "")
    if run.get("suppressed") or "[SILENT]" in raw_res:
        return None

    r_name = run.get("routine_name") or run.get("routine_id") or "routine"
    ws_id = run.get("workspace_id") or ""
    ev_type = "swades.routine.completed" if status == "done" else "swades.routine.failed"
    snippet = raw_res.strip()[:500]
    return {
        "specversion": "1.0",
        "id": f"swades-run-{run.get('id') or uuid.uuid4().hex[:12]}",
        "source": "swades.daemon",
        "type": ev_type,
        "time": _iso_now(),
        "subject": r_name,
        "datacontenttype": "application/json",
        "data": {
            "run_id": run.get("id", ""),
            "routine_id": run.get("routine_id", ""),
            "routine_name": r_name,
            "workspace_id": ws_id,
            "workspace_name": workspace_name or ws_id,
            "status": status,
            "summary": f"{r_name} {status}",
            "output_snippet": snippet,
            "git_branch": run.get("git_branch", ""),
            "deep_link": _deep_link(public_url, ws_id),
        },
    }


def build_hitl_event(approval, public_url=""):
    if not isinstance(approval, dict):
        return None
    aid = approval.get("action_id") or approval.get("id") or ""
    if not aid:
        return None
    conn = approval.get("connector") or "connector"
    tool = approval.get("tool") or "action"
    return {
        "specversion": "1.0",
        "id": f"swades-hitl-{aid}",
        "source": "swades.daemon",
        "type": "swades.hitl.pending",
        "time": _iso_now(),
        "subject": f"{conn}:{tool}",
        "datacontenttype": "application/json",
        "data": {
            "action_id": aid,
            "connector": conn,
            "tool": tool,
            "summary": f"Approval needed for {conn}.{tool}",
            "output_snippet": str(approval.get("params") or "")[:300],
            "git_branch": "",
            "deep_link": _deep_link(public_url),
        },
    }
