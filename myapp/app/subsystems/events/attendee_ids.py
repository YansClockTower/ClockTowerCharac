"""为活动列表中的报名者补充 user_info.id 和展示用昵称。"""

from app.identity.permissions import NICKNAME_COLUMN, ensure_user_permission_schema
from app.models.database import get_user_db


def _attendances(events):
    for ev in events or []:
        for attendance in ev.get("attendee_notes") or []:
            yield attendance
        for table in ev.get("tables") or []:
            for attendance in table.get("attendees") or []:
                yield attendance


def enrich_events_attendees_user_ids(events):
    """就地写入 user_id 与 display_name。无账号时 user_id 为空，展示名退回用户名。"""
    attendances = list(_attendances(events))
    names = set()
    for attendance in attendances:
        player = (attendance.get("player") or "").strip()
        if player:
            names.add(player)
    for ev in events or []:
        for table in ev.get("tables") or []:
            owner = (table.get("owner_name") or "").strip()
            if owner:
                names.add(owner)
    labels = {}
    ids = {}
    if names:
        ensure_user_permission_schema()
        user_db = get_user_db()
        placeholders = ",".join("?" * len(names))
        rows = user_db.execute(
            f"SELECT id, name, {NICKNAME_COLUMN} FROM user_info WHERE name IN ({placeholders})",
            tuple(names),
        ).fetchall()
        user_db.close()
        for row in rows:
            ids[row["name"]] = row["id"]
            nick = (row[NICKNAME_COLUMN] or "").strip()
            labels[row["name"]] = nick or row["name"]
    for attendance in attendances:
        player = attendance.get("player")
        attendance["user_id"] = ids.get(player)
        attendance["display_name"] = labels.get(player, player or "")
    for ev in events or []:
        for table in ev.get("tables") or []:
            owner = table.get("owner_name") or ""
            table["owner_display"] = labels.get(owner, owner)


_BLANK_CONTACTS = {"", "保密", "未填写", "无", "-", "—"}


def enrich_events_inviter_contacts(events):
    """就地写入 inviter_wechat 与 inviter_display。未填写或「保密」视为没有微信号。"""
    names = set()
    for ev in events or []:
        name = (ev.get("inviter") or "").strip()
        if name:
            names.add(name)
    lookup = {}
    labels = {}
    if names:
        ensure_user_permission_schema()
        user_db = get_user_db()
        placeholders = ",".join("?" * len(names))
        rows = user_db.execute(
            f"SELECT name, contact_info, {NICKNAME_COLUMN} FROM user_info WHERE name IN ({placeholders})",
            tuple(names),
        ).fetchall()
        user_db.close()
        for row in rows:
            raw = (row["contact_info"] or "").strip()
            lookup[row["name"]] = "" if raw in _BLANK_CONTACTS else raw
            nick = (row[NICKNAME_COLUMN] or "").strip()
            labels[row["name"]] = nick or row["name"]
    for ev in events or []:
        name = (ev.get("inviter") or "").strip()
        ev["inviter_wechat"] = lookup.get(name, "")
        ev["inviter_display"] = labels.get(name, name)
