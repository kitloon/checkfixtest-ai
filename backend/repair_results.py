"""Find the repair submission a verification actually checks."""
import json


def latest_result(con, ticket_id):
    """Use the newest repair submission since the current fixing cycle began."""
    event = con.execute(
        """SELECT id,kind,data FROM events WHERE ticket_id=?
           AND kind IN ('ai_fix_result','transition','reopened','status_returned')
           ORDER BY id DESC LIMIT 1""",
        (ticket_id,),
    ).fetchone()
    if event and event["kind"] == "ai_fix_result":
        return {"id": event["id"], "data": json.loads(event["data"])}
    return None


def matching_event_id(con, ticket_id, build_version):
    result = latest_result(con, ticket_id)
    if result and result["data"].get("build_version") == build_version:
        return result["id"]
    return None
