from datetime import datetime

from flask import Blueprint, current_app, flash, jsonify, redirect, render_template, request, send_file, url_for

from app.identity import login_required_template, token_required
from app.identity.permissions import (
    ACTIVITY_ABSENT_COUNT_COLUMN,
    ACTIVITY_JOINED_COUNT_COLUMN,
    ACTIVITY_ORGANIZED_COUNT_COLUMN,
    ASSOCIATION_ROLE_COLUMN,
    CONTACT_INFO_COLUMN,
    MANAGE_ACCOUNT_PERMISSION,
    NICKNAME_COLUMN,
    SCRIPT_BITMAP_COLUMN,
    SOCIAL_ROLE_COLUMN,
    ensure_user_permission_schema,
    nicknames_for,
    user_is_admin,
    user_is_staff,
)
from app.models.database import get_user_db
from app.subsystems.boardgames import api as boardgames_api
from app.subsystems.events.attendee_ids import (
    enrich_events_attendees_user_ids,
    enrich_events_inviter_contacts,
)
from app.subsystems.events.dbutil import (
    BROWSE_BOOKMARK_LIGHT_EVENT_TYPE,
    BROWSE_BOOKMARK_PIGEON_LABEL,
    CLUB_WEEKLY_LABEL,
    DEFAULT_DURATION_HOURS,
    DURATION_HOUR_CHOICES,
    FIXED_GATHERING_LOCATION,
    FREE_EVENT_TYPE_VALUES,
    GATHERING_KIND_PIGEON,
    PRESET_LOCATIONS,
    archive_event,
    create_event,
    delete_event,
    endtime_from_duration,
    gathering_form_options,
    gathering_members_only,
    gathering_spec,
    gathering_starttime_error,
    get_browse_events_page,
    get_event_attendance_records,
    get_event_by_id,
    get_event_listing_by_id,
    friend_event,
    is_event_archived,
    join_event,
    leave_event,
    normalize_gathering_kind,
    note_event,
    signin_event,
    signup_time_conflict,
    board_signin_notices,
    update_event,
)
from app.subsystems.events import fixed_dbutil as fixed
from app.subsystems.events.announcements import (
    RALLY_COOLDOWN_KIND,
    clear_pending_announcements,
    cooldown_remaining_seconds,
    enqueue_event_created,
    enqueue_event_updated,
    event_schedule_changed,
    list_pending_announcements,
    publish_organizer_announcement,
    publish_rally,
    remove_sent_announcement,
    robot_authorized,
)
from app.subsystems.events.chat import (
    CHAT_KINDS,
    KIND_FIXED,
    KIND_FREE,
    KIND_TMP,
    MSG_GAME,
    MSG_IMAGE,
    can_access_room,
    ensure_viewer,
    format_chat_time,
    get_message,
    get_open_room,
    has_unread,
    ignore_rally,
    image_file_path,
    is_participant,
    list_messages,
    list_pending_rallies,
    list_rooms_for,
    mark_read,
    post_game,
    post_image,
    post_message,
)
from app.subsystems.events.themes import browse_theme
from app.user.membership import user_is_member

events_bp = Blueprint(
    "events",
    __name__,
    url_prefix="/lightboard",
    template_folder="templates",
    static_folder="static",
    static_url_path="/static",
)

BROWSE_PAGE_SIZE = 5
BROWSE_MORE_MAX_LIMIT = 20


def _event_can_be_ended(event, attendee_count):
    is_started = event["starttime_obj"] < datetime.now()
    minplayer = event.get("minplayer")
    enough_people = (minplayer is None) or (attendee_count >= minplayer)
    return is_started and enough_people


def _is_admin(user_info) -> bool:
    return user_is_admin(user_info)


def _is_staff(user_info) -> bool:
    return user_is_staff(user_info)


def _same_schedule(event, data):
    def norm(value):
        return (value or "").replace("T", " ").strip()

    return norm(event.get("starttime")) == norm(data.get("starttime")) and norm(
        event.get("endtime")
    ) == norm(data.get("endtime"))


def _reschedule_signup_conflict(players, starttime, endtime, *, exclude_free_id=None, exclude_fixed_id=None):
    """改时间后，已报名的人不能和自己的其他报名重叠。"""
    seen = []
    for player in players:
        name = (player or "").strip()
        if not name or name in seen:
            continue
        seen.append(name)
        conflict = signup_time_conflict(
            name,
            starttime,
            endtime,
            exclude_free_id=exclude_free_id,
            exclude_fixed_id=exclude_fixed_id,
        )
        if conflict:
            return f"{name}{conflict}"
    return None


def _apply_endtime(data, form):
    """把表单里的持续时长写成结束时间。失败时返回提示。"""
    raw = form.get("duration_hours")
    try:
        hours = int(raw)
    except (TypeError, ValueError):
        return "请选择持续时长。"
    if hours not in DURATION_HOUR_CHOICES:
        return "请选择持续时长。"
    try:
        data["endtime"] = endtime_from_duration(data.get("starttime") or "", hours)
    except (TypeError, ValueError):
        return "开始时间无效。"
    return None


def _render_add_event(user_info, selected_event_type="其他"):
    return render_template(
        "add.html",
        current_user=user_info["name"],
        current_user_is_admin=_is_admin(user_info),
        current_user_is_staff=_is_staff(user_info),
        event_type_values=FREE_EVENT_TYPE_VALUES,
        preset_locations=PRESET_LOCATIONS,
        selected_event_type=selected_event_type if selected_event_type in FREE_EVENT_TYPE_VALUES else "其他",
        duration_hour_choices=DURATION_HOUR_CHOICES,
        selected_duration=DEFAULT_DURATION_HOURS,
    )


def _render_edit_event(event, user_info):
    return render_template(
        "edit.html",
        event=event,
        current_user=user_info["name"],
        current_user_is_admin=_is_admin(user_info),
        current_user_is_staff=_is_staff(user_info),
        event_type_values=FREE_EVENT_TYPE_VALUES,
        preset_locations=PRESET_LOCATIONS,
        duration_hour_choices=DURATION_HOUR_CHOICES,
        selected_duration=event.get("duration_hours"),
    )


def _ensure_temporary_user(user_db, username):
    existing = user_db.execute("SELECT id FROM user_info WHERE name=?", (username,)).fetchone()
    if existing:
        return
    user_db.execute(
        f"""
        INSERT INTO user_info (
            name,
            password_hash,
            icon,
            title,
            {MANAGE_ACCOUNT_PERMISSION},
            {SCRIPT_BITMAP_COLUMN},
            {ASSOCIATION_ROLE_COLUMN},
            {SOCIAL_ROLE_COLUMN},
            {CONTACT_INFO_COLUMN},
            {ACTIVITY_ORGANIZED_COUNT_COLUMN},
            {ACTIVITY_JOINED_COUNT_COLUMN},
            {ACTIVITY_ABSENT_COUNT_COLUMN},
            lastLogin,
            {NICKNAME_COLUMN}
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            username,
            "",
            "",
            "",
            0,
            0,
            "普通玩家",
            "保密",
            "保密",
            0,
            0,
            0,
            datetime.utcnow(),
            username,
        ),
    )


def _browse_tab_and_filters_for_tab(tab_raw):
    """活动板书签：tab=all | light | pigeon | my。"""
    tab = (tab_raw or "all").strip()
    if tab not in ("all", "light", "pigeon", "my"):
        tab = "all"
    filters = {}
    if tab == "light":
        filters["event_type"] = BROWSE_BOOKMARK_LIGHT_EVENT_TYPE
        filters["free_only"] = True
    elif tab == "pigeon":
        filters["fixed_only"] = True
    elif tab == "my":
        filters["my_activities_only"] = True
    return tab, filters


def _browse_filters_from_request():
    return _browse_tab_and_filters_for_tab(request.args.get("tab"))


def _browse_merged_page(current_user, browse_filters, limit, offset):
    """合并自由聚会与固定聚会，按开始时间降序分页。"""
    if browse_filters.get("fixed_only"):
        free = []
    else:
        free = get_browse_events_page(current_user, browse_filters, limit=None, offset=0)
    fixed_list = fixed.list_fixed_events_for_browse(current_user, browse_filters)
    page, total = fixed.merge_browse_items(free, fixed_list, limit=limit, offset=offset)
    return page, total


def _redirect_after_fixed_table_action(event_id=None):
    """开桌、编辑、报名、退桌、承诺后回到活动列表。event_id 仅保留给调用处，不再打开详情页。"""
    tab = (request.form.get("tab") or "").strip()
    if (request.form.get("next") or "").strip() == "browse":
        if tab:
            return redirect(url_for("events.browse_events", tab=tab))
        return redirect(url_for("events.browse_events"))
    return redirect(url_for("events.browse_events", tab="pigeon"))


@events_bp.route("/")
@login_required_template
def browse_events(user_info):
    current_user = user_info["name"]
    current_user_is_admin = user_is_admin(user_info)
    current_user_is_member = user_is_member(user_info)
    browse_tab, browse_filters = _browse_filters_from_request()
    events, events_total = _browse_merged_page(current_user, browse_filters, BROWSE_PAGE_SIZE, 0)
    enrich_events_attendees_user_ids(events)
    enrich_events_inviter_contacts(events)
    events_loaded = len(events)
    has_more_browse = events_loaded < events_total
    browse_next_offset = events_loaded
    preview = request.args.get("theme") if current_app.debug else None
    return render_template(
        "browse.html",
        theme=browse_theme(datetime.now().date(), preview),
        preview=preview,
        events=events,
        events_total=events_total,
        events_loaded=events_loaded,
        browse_tab=browse_tab,
        browse_page_size=BROWSE_PAGE_SIZE,
        browse_next_offset=browse_next_offset,
        browse_has_more=has_more_browse,
        has_more_browse=has_more_browse,
        current_user=current_user,
        current_user_is_admin=current_user_is_admin,
        current_user_is_member=current_user_is_member,
        current_user_is_staff=_is_staff(user_info),
        pigeon_tab_label=BROWSE_BOOKMARK_PIGEON_LABEL,
        now=datetime.now,
        games=_label_game_people(boardgames_api.list_picker_rows()),
        picker_owners=boardgames_api.PICKER_OWNER_FILTERS,
        picker_owner_labels=nicknames_for(boardgames_api.PICKER_OWNER_FILTERS),
        self_brought_id=fixed.SELF_BROUGHT_GAME_ID,
        self_brought_name=fixed.SELF_BROUGHT_GAME_NAME,
        rally_cooldown=cooldown_remaining_seconds(RALLY_COOLDOWN_KIND, int(user_info["id"])),
        signin_notice=board_signin_notices(current_user),
    )


@events_bp.route("/browse_more")
@login_required_template
def browse_events_more(user_info):
    """分页追加活动卡片 HTML 片段（JSON）。"""
    current_user = user_info["name"]
    current_user_is_admin = user_is_admin(user_info)
    current_user_is_member = user_is_member(user_info)
    browse_tab, browse_filters = _browse_tab_and_filters_for_tab(request.args.get("tab"))
    try:
        offset = max(0, int(request.args.get("offset", 0)))
    except ValueError:
        offset = 0
    try:
        limit = int(request.args.get("limit", BROWSE_PAGE_SIZE))
    except ValueError:
        limit = BROWSE_PAGE_SIZE
    limit = max(1, min(BROWSE_MORE_MAX_LIMIT, limit))

    events, total = _browse_merged_page(current_user, browse_filters, limit, offset)
    enrich_events_attendees_user_ids(events)
    enrich_events_inviter_contacts(events)
    loaded_total = offset + len(events)
    html = render_template(
        "browse_cards_mixed.html",
        events=events,
        current_user=current_user,
        current_user_is_admin=current_user_is_admin,
        current_user_is_member=current_user_is_member,
        browse_tab=browse_tab,
        now=datetime.now,
    )
    return jsonify(
        {
            "status": "success",
            "html": html,
            "next_offset": loaded_total,
            "has_more": loaded_total < total,
            "loaded_total": loaded_total,
            "total": total,
        }
    )


@events_bp.route("/choose_mode")
@login_required_template
def choose_event_mode(user_info):
    return render_template(
        "choose_mode.html",
        current_user=user_info["name"],
        current_user_is_staff=_is_staff(user_info),
        current_user_is_member=user_is_member(user_info),
        club_weekly_label=CLUB_WEEKLY_LABEL,
        gathering_options=gathering_form_options(),
    )


@events_bp.route("/join/<int:event_id>", methods=["POST"])
@login_required_template
def join_event_route(user_info, event_id):
    current_user = user_info["name"]
    ev = get_event_by_id(event_id)
    if ev is None:
        flash("活动不存在。", "error")
        return redirect(url_for("events.browse_events"))
    if is_event_archived(ev):
        flash("活动已归档，无法报名。", "warning")
        return redirect(url_for("events.browse_events"))
    success, error = join_event(event_id, current_user)
    if success:
        flash("报名成功！期待您的参与。", "success")
    else:
        flash(error, "warning")
    return redirect(url_for("events.browse_events"))


@events_bp.route("/signin/<int:event_id>", methods=["POST"])
@token_required
def signin_event_route(current_user, event_id):  # fetch 须带 Cookie 或 Authorization: Bearer（见 browse.html）
    data = request.get_json()
    signcode = data.get("signcode")
    success, error = signin_event(event_id, current_user["name"], signcode)
    if success:
        return jsonify({"success": True, "message": "签到成功"}), 200
    return jsonify({"success": False, "message": error}), 200


@events_bp.route("/leave/<int:event_id>", methods=["POST"])
@login_required_template
def leave_event_route(user_info, event_id):
    current_user = user_info["name"]
    ev = get_event_by_id(event_id)
    if ev and is_event_archived(ev):
        flash("活动已归档，无法取消报名。", "warning")
        return redirect(url_for("events.browse_events"))
    if leave_event(event_id, current_user):
        flash("已取消报名。", "info")
    else:
        flash("您未曾报名此活动。", "error")
    return redirect(url_for("events.browse_events"))


@events_bp.route("/set_joininfo/<int:event_id>", methods=["POST"])
@token_required
def set_joininfo_route(current_user, event_id):  # fetch 须带 Cookie 或 Authorization: Bearer（见 browse.html）
    if not request.is_json:
        return jsonify({"success": False, "message": "Missing JSON in request"}), 400

    data = request.get_json()
    current_username = current_user["name"]
    ev = get_event_by_id(event_id)
    if ev is None:
        return jsonify({"success": False, "message": "活动不存在"}), 200
    if is_event_archived(ev):
        return jsonify({"success": False, "message": "活动已归档"}), 200

    note = data.get("note")
    if note:
        success, error = note_event(event_id, current_username, note)
        if success:
            return jsonify({"success": True, "message": "备注已成功保存"}), 200
        return jsonify({"success": False, "message": f"备注失败：{error}"}), 200

    friend = data.get("friend")
    listing = get_event_listing_by_id(event_id, current_username)
    if listing is None:
        return jsonify({"success": False, "message": "活动不存在"}), 200
    try:
        if friend == "+":
            maxp = listing.get("maxplayer")
            if maxp is not None and int(maxp) > int(listing.get("attendee_count", 0)):
                success, error = friend_event(event_id, current_username, int(listing["user_friends"]) + 1)
                if success:
                    return jsonify({"success": True, "message": "随行人已成功保存"}), 200
                return jsonify({"success": False, "message": f"随行人设置失败：{error}"}), 200
            return jsonify({"success": False, "message": "随行人设置失败：已达人数上限。"}), 200
        if friend == "-":
            if int(listing["user_friends"]) > 0:
                success, error = friend_event(event_id, current_username, int(listing["user_friends"]) - 1)
                if success:
                    return jsonify({"success": True, "message": "随行人已成功保存"}), 200
                return jsonify({"success": False, "message": f"随行人设置失败：{error}"}), 200
            return jsonify({"success": False, "message": "随行人设置失败：你没有随行人。"}), 200
    except Exception:
        return jsonify({"success": False, "message": "服务器内部错误"}), 500

    return jsonify({"success": False, "message": "服务器内部错误"}), 500


@events_bp.route("/add", methods=["GET", "POST"])
@login_required_template
def add_event_route(user_info):
    if request.method == "POST":
        try:
            minplayer_str = request.form.get("minplayer")
            maxplayer_str = request.form.get("maxplayer")
            minplayer = int(minplayer_str) if minplayer_str else None
            maxplayer = int(maxplayer_str) if maxplayer_str else None
        except ValueError:
            flash("最小/最大玩家数必须是数字！", "error")
            return _render_add_event(user_info, request.form.get("event_type", "其他"))

        event_type = request.form.get("event_type", "其他")
        if event_type not in FREE_EVENT_TYPE_VALUES:
            flash("活动类型无效，请重新选择。", "error")
            return _render_add_event(user_info, event_type)

        location = (request.form.get("location") or "").strip()
        if location == FIXED_GATHERING_LOCATION:
            flash("南体活动室仅用于布鸽桌游聚会（固定聚会）。", "error")
            return _render_add_event(user_info, event_type)

        data = {
            "name": request.form["name"],
            "inviter": user_info["name"],
            "location": location,
            "starttime": request.form["starttime"],
            "locktime": request.form["locktime"],
            "description": request.form.get("description", ""),
            "minplayer": minplayer,
            "maxplayer": maxplayer,
            "event_type": event_type,
        }
        if data["name"] and data["location"] and data["starttime"]:
            end_err = _apply_endtime(data, request.form)
            if end_err:
                flash(end_err, "error")
                return _render_add_event(user_info, event_type)
            event_id = create_event(data)
            enqueue_event_created(KIND_FREE, event_id)
            flash("活动添加成功！", "success")
            return redirect(url_for("events.browse_events"))
    return _render_add_event(user_info)


@events_bp.route("/edit/<int:event_id>", methods=["GET", "POST"])
@login_required_template
def edit_event_route(user_info, event_id):
    event = get_event_by_id(event_id)
    current_user = user_info["name"]
    current_user_is_admin = _is_admin(user_info)
    if event is None or (not current_user_is_admin and event["inviter"] != current_user):
        flash("您无权编辑此活动或活动不存在。", "error")
        return redirect(url_for("events.browse_events"))

    if is_event_archived(event):
        flash("该活动已归档，无法编辑。", "warning")
        return redirect(url_for("events.browse_events"))

    if request.method == "POST":
        try:
            minplayer_str = request.form.get("minplayer")
            maxplayer_str = request.form.get("maxplayer")
            minplayer = int(minplayer_str) if minplayer_str else None
            maxplayer = int(maxplayer_str) if maxplayer_str else None
        except ValueError:
            flash("最小/最大玩家数必须是数字！", "error")
            return _render_edit_event(event, user_info)

        event_type = request.form.get("event_type", "其他")
        if event_type not in FREE_EVENT_TYPE_VALUES:
            flash("活动类型无效，请重新选择。", "error")
            return _render_edit_event(event, user_info)

        location = (request.form.get("location") or "").strip()
        if location == FIXED_GATHERING_LOCATION:
            flash("南体活动室仅用于布鸽桌游聚会（固定聚会）。", "error")
            return _render_edit_event(event, user_info)

        data = {
            "name": request.form["name"],
            "location": location,
            "starttime": request.form["starttime"],
            "locktime": request.form["locktime"],
            "description": request.form.get("description", ""),
            "minplayer": minplayer,
            "maxplayer": maxplayer,
            "event_type": event_type,
        }
        if data["name"] and data["location"] and data["starttime"]:
            end_err = _apply_endtime(data, request.form)
            if end_err:
                flash(end_err, "error")
                return _render_edit_event(event, user_info)
            if not _same_schedule(event, data):
                attendees = [row["player"] for row in get_event_attendance_records(event_id)]
                conflict = _reschedule_signup_conflict(
                    attendees,
                    data["starttime"],
                    data.get("endtime"),
                    exclude_free_id=event_id,
                )
                if conflict:
                    flash(conflict, "error")
                    return _render_edit_event(event, user_info)
            rebroadcast = event_schedule_changed(
                event, data["location"], data["starttime"], data.get("endtime")
            )
            update_event(event_id, data)
            enqueue_event_updated(KIND_FREE, event_id, rebroadcast=rebroadcast)
            flash("活动更新成功！", "success")
            return redirect(url_for("events.browse_events"))
        else:
            flash("活动信息不完整（名字/地点/开始时间）！", "error")
            return _render_edit_event(event, user_info)
    return _render_edit_event(event, user_info)


@events_bp.route("/delete/<int:event_id>", methods=["POST"])
@events_bp.route("/archive/<int:event_id>", methods=["POST"])
@login_required_template
def archive_event_route(user_info, event_id):
    ensure_user_permission_schema()
    event = get_event_by_id(event_id)
    current_user = user_info["name"]
    current_user_is_admin = user_is_admin(user_info)
    if event is None or (not current_user_is_admin and event["inviter"] != current_user):
        flash("您无权归档此活动或活动不存在。", "error")
        return redirect(url_for("events.browse_events"))

    if is_event_archived(event):
        flash("该活动已经归档。", "info")
        return redirect(url_for("events.browse_events"))

    listing = get_event_listing_by_id(event_id, current_user)
    attendee_count = int(listing.get("attendee_count", 0)) if listing else 0

    if _event_can_be_ended(event, attendee_count):
        attendance_records = get_event_attendance_records(event_id)
        user_db = get_user_db()
        _ensure_temporary_user(user_db, event["inviter"])

        user_db.execute(
            f"""
            UPDATE user_info
            SET {ACTIVITY_ORGANIZED_COUNT_COLUMN} = COALESCE({ACTIVITY_ORGANIZED_COUNT_COLUMN}, 0) + 1
            WHERE name = ?
            """,
            (event["inviter"],),
        )
        for attendance in attendance_records:
            player = attendance["player"]
            _ensure_temporary_user(user_db, player)
            if int(attendance.get("signed", 0)) > 0:
                user_db.execute(
                    f"""
                    UPDATE user_info
                    SET {ACTIVITY_JOINED_COUNT_COLUMN} = COALESCE({ACTIVITY_JOINED_COUNT_COLUMN}, 0) + 1
                    WHERE name = ?
                    """,
                    (player,),
                )
            else:
                user_db.execute(
                    f"""
                    UPDATE user_info
                    SET {ACTIVITY_ABSENT_COUNT_COLUMN} = COALESCE({ACTIVITY_ABSENT_COUNT_COLUMN}, 0) + 1
                    WHERE name = ?
                    """,
                    (player,),
                )
        user_db.commit()
        user_db.close()
        archive_event(event_id)
        clear_pending_announcements(KIND_FREE, event_id)
        flash("活动已结束，参与记录已归档。", "success")
    else:
        # 如果活动无法结束（可能根本没组起来），就直接删除即可，不需要归档。
        delete_event(event_id)
        clear_pending_announcements(KIND_FREE, event_id)
        flash("活动和所有相关报名记录已成功删除！", "success")

    return redirect(url_for("events.browse_events"))


# ----- 社团周常（布鸽桌游聚会 / YOYO桌游聚会） -----


def _render_fixed_add(user_info, selected_kind=GATHERING_KIND_PIGEON, selected_location=None):
    kind = normalize_gathering_kind(selected_kind)
    spec = gathering_spec(kind)
    locations = list(spec["locations"])
    location = selected_location if selected_location in locations else locations[0]
    return render_template(
        "fixed_add.html",
        current_user=user_info["name"],
        club_weekly_label=CLUB_WEEKLY_LABEL,
        gathering_options=gathering_form_options(),
        selected_kind=kind,
        selected_location=location,
        time_hint=spec["time_hint"],
        duration_hour_choices=DURATION_HOUR_CHOICES,
        selected_duration=DEFAULT_DURATION_HOURS,
    )


def _render_fixed_edit(event, user_info):
    kind = normalize_gathering_kind(event.get("gathering_kind"))
    spec = gathering_spec(kind)
    locations = list(spec["locations"])
    current_location = event.get("location")
    if current_location and current_location not in locations:
        locations = [current_location] + locations
    return render_template(
        "fixed_edit.html",
        event=event,
        current_user=user_info["name"],
        fixed_label=spec["label"],
        gathering_locations=locations,
        time_hint=spec["time_hint"],
        members_only=spec["members_only"],
        duration_hour_choices=DURATION_HOUR_CHOICES,
        selected_duration=event.get("duration_hours"),
    )


def _require_fixed_staff(user_info):
    if _is_staff(user_info):
        return None
    return "仅干事及以上可发布社团周常活动。"


def _deny_fixed_participation(user_info, event, *, allow_admin=False):
    """布鸽周常仅会员可报名；YOYO 周常对非会员开放。"""
    if allow_admin and _is_admin(user_info):
        return None
    if event is not None and not gathering_members_only(event.get("gathering_kind")):
        return None
    if user_is_member(user_info):
        return None
    return "布鸽桌游聚会仅限正式会员查看与报名，请先验证会员资质。"


def _fixed_payload_from_form(form, locked_kind=None):
    kind = normalize_gathering_kind(
        locked_kind if locked_kind is not None else form.get("gathering_kind")
    )
    spec = gathering_spec(kind)
    starttime = form.get("starttime", "")
    time_err = gathering_starttime_error(kind, starttime)
    if time_err:
        return None, time_err
    if len(spec["locations"]) == 1:
        location = spec["locations"][0]
    else:
        location = (form.get("location") or "").strip()
        if location not in spec["locations"]:
            rooms = "、".join(spec["locations"])
            return None, f"请选择{spec['label']}的地点：{rooms}。"
    try:
        minplayer_str = form.get("minplayer")
        maxplayer_str = form.get("maxplayer")
        minplayer = int(minplayer_str) if minplayer_str else None
        maxplayer = int(maxplayer_str) if maxplayer_str else None
    except ValueError:
        return None, "最小/最大玩家数必须是数字！"
    data = {
        "name": (form.get("name") or "").strip(),
        "location": location,
        "starttime": starttime,
        "locktime": form.get("locktime", ""),
        "description": form.get("description", ""),
        "minplayer": minplayer,
        "maxplayer": maxplayer,
        "gathering_kind": kind,
    }
    if not (data["name"] and data["starttime"] and data["locktime"]):
        return None, "请完整填写名称、开始时间与锁定时间。"
    end_err = _apply_endtime(data, form)
    if end_err:
        return None, end_err
    return data, None


@events_bp.route("/fixed/add", methods=["GET", "POST"])
@login_required_template
def fixed_add_route(user_info):
    deny = _require_fixed_staff(user_info)
    if deny:
        flash(deny, "error")
        return redirect(url_for("events.choose_event_mode"))
    if request.method == "POST":
        data, err = _fixed_payload_from_form(request.form)
        if err:
            flash(err, "error")
            return _render_fixed_add(
                user_info,
                selected_kind=request.form.get("gathering_kind"),
                selected_location=request.form.get("location"),
            )
        data["inviter"] = user_info["name"]
        event_id = fixed.create_fixed_event(data)
        enqueue_event_created(KIND_FIXED, event_id)
        label = gathering_spec(data["gathering_kind"])["label"]
        if gathering_members_only(data["gathering_kind"]):
            flash(f"{label}已发布！正式会员可在活动面板创建分桌与报名。", "success")
        else:
            flash(f"{label}已发布！参与者可在活动面板创建分桌与报名。", "success")
        return redirect(url_for("events.browse_events", tab="pigeon"))
    return _render_fixed_add(user_info)


@events_bp.route("/fixed/<int:event_id>")
@login_required_template
def fixed_detail_route(user_info, event_id):
    """旧的分桌详情页已并入活动列表，保留地址以免旧链接失效。"""
    return redirect(url_for("events.browse_events", tab="pigeon"))


@events_bp.route("/fixed/<int:event_id>/tables", methods=["POST"])
@login_required_template
def fixed_create_table_route(user_info, event_id):
    deny = _deny_fixed_participation(user_info, fixed.get_fixed_event_by_id(event_id))
    if deny:
        flash(deny, "warning")
        return redirect(url_for("users.membership"))
    current_user = user_info["name"]
    raw_id = (request.form.get("board_game_id") or "").strip()
    if raw_id in ("", "0", "self"):
        board_game_id = fixed.SELF_BROUGHT_GAME_ID
    else:
        try:
            board_game_id = int(raw_id)
        except ValueError:
            flash("请选择有效的桌游。", "error")
            return _redirect_after_fixed_table_action(event_id)
    note = request.form.get("note") or ""
    min_players = request.form.get("self_min_players")
    max_players = request.form.get("self_max_players")
    self_game_name = request.form.get("self_game_name") or ""
    ok, err, _tid = fixed.create_table(
        event_id,
        current_user,
        board_game_id,
        note=note,
        min_players=min_players,
        max_players=max_players,
        self_game_name=self_game_name,
    )
    if ok:
        if board_game_id == fixed.SELF_BROUGHT_GAME_ID:
            flash("开桌成功（组局者自备）！您已自动加入该桌。", "success")
        else:
            flash("开桌成功！您已自动加入该桌。请催促桌游所有者确认承诺。", "success")
    else:
        flash(err or "开桌失败。", "error")
    return _redirect_after_fixed_table_action(event_id)


@events_bp.route("/fixed/tables/<int:table_id>/edit", methods=["POST"])
@login_required_template
def fixed_update_table_route(user_info, table_id):
    event_id = fixed.get_table_event_id(table_id)
    deny = _deny_fixed_participation(
        user_info,
        fixed.get_fixed_event_by_id(event_id) if event_id else None,
        allow_admin=True,
    )
    if deny:
        flash(deny, "warning")
        return redirect(url_for("users.membership"))
    raw_id = (request.form.get("board_game_id") or "").strip()
    if raw_id in ("", "0", "self"):
        board_game_id = fixed.SELF_BROUGHT_GAME_ID
    else:
        try:
            board_game_id = int(raw_id)
        except ValueError:
            flash("请选择有效的桌游。", "error")
            return _redirect_after_fixed_table_action(fixed.get_table_event_id(table_id))
    ok, err = fixed.update_table(
        table_id,
        user_info["name"],
        is_admin=_is_admin(user_info),
        board_game_id=board_game_id,
        note=request.form.get("note") or "",
        min_players=request.form.get("self_min_players"),
        max_players=request.form.get("self_max_players"),
        self_game_name=request.form.get("self_game_name") or "",
    )
    if ok:
        flash("已保存对此桌的修改。", "success")
    else:
        flash(err or "编辑失败。", "error")
    return _redirect_after_fixed_table_action(fixed.get_table_event_id(table_id))


@events_bp.route("/fixed/tables/<int:table_id>/join", methods=["POST"])
@login_required_template
def fixed_join_table_route(user_info, table_id):
    event_id = fixed.get_table_event_id(table_id)
    deny = _deny_fixed_participation(
        user_info, fixed.get_fixed_event_by_id(event_id) if event_id else None
    )
    if deny:
        flash(deny, "warning")
        return redirect(url_for("users.membership"))
    ok, err = fixed.join_table(table_id, user_info["name"])
    if ok:
        flash("已报名该桌。", "success")
    else:
        flash(err or "报名失败。", "warning")
    return _redirect_after_fixed_table_action()


@events_bp.route("/fixed/tables/<int:table_id>/leave", methods=["POST"])
@login_required_template
def fixed_leave_table_route(user_info, table_id):
    event_id = fixed.get_table_event_id(table_id)
    deny = _deny_fixed_participation(
        user_info, fixed.get_fixed_event_by_id(event_id) if event_id else None
    )
    if deny:
        flash(deny, "warning")
        return redirect(url_for("users.membership"))
    ok, err = fixed.leave_table(table_id, user_info["name"])
    if ok:
        flash("已退出该桌。", "info")
    else:
        flash(err or "退桌失败。", "warning")
    return _redirect_after_fixed_table_action()


@events_bp.route("/fixed/tables/<int:table_id>/confirm", methods=["POST"], endpoint="fixed_confirm_table_route")
@events_bp.route("/fixed/tables/<int:table_id>/reject", methods=["POST"], endpoint="fixed_reject_table_route")
@login_required_template
def fixed_set_table_commitment_route(user_info, table_id):
    event_id = fixed.get_table_event_id(table_id)
    deny = _deny_fixed_participation(
        user_info, fixed.get_fixed_event_by_id(event_id) if event_id else None
    )
    if deny:
        flash(deny, "warning")
        return redirect(url_for("users.membership"))
    approved = request.path.rstrip("/").endswith("/confirm")
    ok, err = fixed.set_table_commitment(table_id, user_info["name"], approved)
    if ok:
        flash(
            "已确认承诺：允许使用该桌游 / 能将桌游带到场地。"
            if approved
            else "已拒绝本桌使用该桌游。",
            "success" if approved else "info",
        )
    else:
        flash(err or "操作失败。", "warning")
    return _redirect_after_fixed_table_action()


@events_bp.route("/fixed/<int:event_id>/signin", methods=["POST"])
@token_required
def fixed_signin_route(current_user, event_id):
    event = fixed.get_fixed_event_by_id(event_id)
    if (
        event is not None
        and gathering_members_only(event.get("gathering_kind"))
        and not user_is_member(current_user)
    ):
        return jsonify({"success": False, "message": "仅限正式会员签到"}), 200
    data = request.get_json(silent=True) or {}
    signcode = data.get("signcode")
    success, error = fixed.signin_fixed_event(event_id, current_user["name"], signcode)
    if success:
        return jsonify({"success": True, "message": "签到成功"}), 200
    return jsonify({"success": False, "message": error}), 200


@events_bp.route("/fixed/<int:event_id>/edit", methods=["GET", "POST"])
@login_required_template
def fixed_edit_route(user_info, event_id):
    event = fixed.get_fixed_event_by_id(event_id)
    current_user = user_info["name"]
    if event is None or (not _is_admin(user_info) and event["inviter"] != current_user):
        flash("您无权编辑此活动或活动不存在。", "error")
        return redirect(url_for("events.browse_events"))
    if is_event_archived(event):
        flash("该活动已归档，无法编辑。", "warning")
        return redirect(url_for("events.browse_events", tab="pigeon"))

    if request.method == "POST":
        data, err = _fixed_payload_from_form(
            request.form, locked_kind=event.get("gathering_kind")
        )
        if err:
            flash(err, "error")
            return _render_fixed_edit(event, user_info)
        if not _same_schedule(event, data):
            attendees = [
                row["player"] for row in fixed.get_fixed_event_attendance_records(event_id)
            ]
            conflict = _reschedule_signup_conflict(
                attendees,
                data["starttime"],
                data.get("endtime"),
                exclude_fixed_id=event_id,
            )
            if conflict:
                flash(conflict, "error")
                return _render_fixed_edit(event, user_info)
        rebroadcast = event_schedule_changed(
            event, data["location"], data["starttime"], data.get("endtime")
        )
        fixed.update_fixed_event(event_id, data)
        enqueue_event_updated(KIND_FIXED, event_id, rebroadcast=rebroadcast)
        label = gathering_spec(data["gathering_kind"])["label"]
        flash(f"{label}信息已更新。", "success")
        return redirect(url_for("events.browse_events", tab="pigeon"))
    return _render_fixed_edit(event, user_info)


@events_bp.route("/fixed/<int:event_id>/archive", methods=["POST"])
@login_required_template
def fixed_archive_route(user_info, event_id):
    ensure_user_permission_schema()
    event = fixed.get_fixed_event_by_id(event_id)
    current_user = user_info["name"]
    if event is None or (not _is_admin(user_info) and event["inviter"] != current_user):
        flash("您无权归档此活动或活动不存在。", "error")
        return redirect(url_for("events.browse_events"))
    if is_event_archived(event):
        flash("该活动已经归档。", "info")
        return redirect(url_for("events.browse_events"))

    detail = fixed.get_fixed_event_detail(event_id, current_user)
    attendee_count = int(detail.get("attendee_count", 0)) if detail else 0

    if _event_can_be_ended(event, attendee_count):
        attendance_records = fixed.get_fixed_event_attendance_records(event_id)
        user_db = get_user_db()
        _ensure_temporary_user(user_db, event["inviter"])
        user_db.execute(
            f"""
            UPDATE user_info
            SET {ACTIVITY_ORGANIZED_COUNT_COLUMN} = COALESCE({ACTIVITY_ORGANIZED_COUNT_COLUMN}, 0) + 1
            WHERE name = ?
            """,
            (event["inviter"],),
        )
        for attendance in attendance_records:
            player = attendance["player"]
            _ensure_temporary_user(user_db, player)
            if int(attendance.get("signed", 0)) > 0:
                user_db.execute(
                    f"""
                    UPDATE user_info
                    SET {ACTIVITY_JOINED_COUNT_COLUMN} = COALESCE({ACTIVITY_JOINED_COUNT_COLUMN}, 0) + 1
                    WHERE name = ?
                    """,
                    (player,),
                )
            else:
                user_db.execute(
                    f"""
                    UPDATE user_info
                    SET {ACTIVITY_ABSENT_COUNT_COLUMN} = COALESCE({ACTIVITY_ABSENT_COUNT_COLUMN}, 0) + 1
                    WHERE name = ?
                    """,
                    (player,),
                )
        user_db.commit()
        user_db.close()
        fixed.archive_fixed_event(event_id)
        clear_pending_announcements(KIND_FIXED, event_id)
        flash("固定聚会已结束，参与记录已归档。", "success")
    else:
        fixed.delete_fixed_event(event_id)
        clear_pending_announcements(KIND_FIXED, event_id)
        flash("固定聚会及分桌报名已删除。", "success")

    return redirect(url_for("events.browse_events"))


def _chat_game_image_url(image_path):
    path = (image_path or "").strip()
    if not path:
        return None
    if path.startswith("http://") or path.startswith("https://") or path.startswith("/"):
        return path
    return url_for("static", filename=path)


def _chat_game_card(game_id):
    try:
        gid = int(game_id)
    except (TypeError, ValueError):
        return {
            "game_id": None,
            "game_name": "桌游已失效",
            "game_meta": "",
            "game_image_url": None,
            "game_url": None,
            "game_missing": True,
        }
    game = boardgames_api.get_game_by_id(gid)
    if not game:
        return {
            "game_id": gid,
            "game_name": "桌游已下架",
            "game_meta": "",
            "game_image_url": None,
            "game_url": None,
            "game_missing": True,
        }
    min_p = game.get("min_players")
    max_p = game.get("max_players")
    if min_p is not None and max_p is not None:
        meta = f"{min_p}–{max_p} 人"
    elif min_p is not None:
        meta = f"最少 {min_p} 人"
    elif max_p is not None:
        meta = f"最多 {max_p} 人"
    else:
        meta = ""
    owner = (game.get("owner") or "").strip()
    if owner:
        from app.identity.permissions import nicknames_for

        shown = nicknames_for([owner]).get(owner, owner)
        meta = f"{meta} · {shown}" if meta else shown
    return {
        "game_id": gid,
        "game_name": game.get("board_game_name") or f"桌游 #{gid}",
        "game_meta": meta,
        "game_image_url": _chat_game_image_url(game.get("image_path")),
        "game_url": url_for("boardgames.game_detail", game_id=gid),
        "game_missing": False,
    }


def _chat_kind_open(kind):
    return kind in CHAT_KINDS or kind == KIND_TMP


def _chat_join_message(kind):
    if kind == KIND_TMP:
        return "请先打开聊天室链接加入。"
    return "请先报名后再进入聊天室。"


def _chat_message_payload(message, current_user):
    msg_type = message.get("msg_type") or "text"
    payload = {
        "id": message["id"],
        "sender": message["sender"],
        "body": message["body"],
        "msg_type": msg_type,
        "time_label": format_chat_time(message.get("created_at") or ""),
        "mine": message["sender"] == current_user,
        "image_url": None,
        "game": None,
    }
    if msg_type == MSG_IMAGE:
        payload["body"] = "[图片]"
        payload["image_url"] = url_for("events.chat_image_route", message_id=message["id"])
    elif msg_type == MSG_GAME:
        card = _chat_game_card(message.get("body"))
        payload["body"] = f"[桌游] {card['game_name']}"
        payload["game"] = card
    return payload


def _attach_sender_labels(payloads):
    from app.identity.permissions import nicknames_for

    present = [item for item in payloads if item]
    labels = nicknames_for(item.get("sender") for item in present)
    for item in present:
        sender = item.get("sender") or ""
        item["sender_label"] = sender if sender == "系统" else labels.get(sender, sender)
    return payloads


def _chat_payloads(messages, current_user):
    payloads = [_chat_message_payload(message, current_user) for message in messages]
    return _attach_sender_labels(payloads)


def _chat_one(message, current_user):
    if not message:
        return None
    return _chat_payloads([message], current_user)[0]


def _label_game_people(games):
    from app.identity.permissions import nicknames_for

    names = []
    for game in games or []:
        names.append(game.get("owner") or "")
        names.append(game.get("borrower") or "")
    labels = nicknames_for(names)
    for game in games or []:
        owner = (game.get("owner") or "").strip()
        borrower = (game.get("borrower") or "").strip()
        if owner:
            game["owner_display"] = labels.get(owner, owner)
        if borrower:
            game["borrower_display"] = labels.get(borrower, borrower)
    return games


@events_bp.route("/messages")
@login_required_template
def chat_list_route(user_info):
    rooms = list_rooms_for(user_info["name"], is_admin=_is_admin(user_info))
    rallies = list_pending_rallies(user_info["name"])
    labels = nicknames_for(item.get("caller") for item in rallies)
    for item in rallies:
        caller = (item.get("caller") or "").strip()
        item["caller_label"] = labels.get(caller, caller) if caller else "有人"
    return render_template(
        "chat_list.html",
        rooms=rooms,
        rallies=rallies,
        current_user=user_info["name"],
    )


@events_bp.route("/messages/tmp", methods=["POST"])
@login_required_template
def chat_rally_route(user_info):
    payload = request.get_json(silent=True) or {}
    title = payload.get("title")
    if title is None:
        title = request.form.get("title")
    body = payload.get("body")
    if body is None:
        body = request.form.get("body")
    ok, err, room, message, remain = publish_rally(
        user_info["id"], user_info["name"], title or "", body or ""
    )
    if not ok or room is None:
        status = 429 if remain > 0 else 400
        return jsonify({
            "ok": False,
            "message": err or "发送失败。",
            "cooldown_seconds": remain,
        }), status
    return jsonify({
        "ok": True,
        "url": url_for("events.chat_room_route", kind=KIND_TMP, event_id=room["event_id"]),
        "message": _chat_one(message, user_info["name"]) if message else None,
        "cooldown_seconds": remain,
    })


@events_bp.route("/messages/unread")
@login_required_template
def chat_unread_route(user_info):
    return jsonify({"unread": has_unread(user_info["name"])})


@events_bp.route("/messages/tmp/<int:event_id>/join", methods=["POST"])
@login_required_template
def chat_rally_join_route(user_info, event_id):
    room = get_open_room(KIND_TMP, event_id)
    if room is None:
        flash("号召聊天室不存在。", "info")
        return redirect(url_for("events.chat_list_route"))
    player = user_info["name"]
    if not is_participant(room["id"], player):
        ensure_viewer(room["id"], player)
    return redirect(url_for("events.chat_room_route", kind=KIND_TMP, event_id=event_id))


@events_bp.route("/messages/tmp/<int:event_id>/ignore", methods=["POST"])
@login_required_template
def chat_rally_ignore_route(user_info, event_id):
    ok, err = ignore_rally(event_id, user_info["name"])
    if not ok:
        flash(err or "无法忽略这条号召。", "info")
    return redirect(url_for("events.chat_list_route"))


@events_bp.route("/messages/image/<int:message_id>")
@login_required_template
def chat_image_route(user_info, message_id):
    message = get_message(message_id)
    if message is None or (message.get("msg_type") or "text") != MSG_IMAGE:
        return "图片不存在", 404
    if not can_access_room(message["room_id"], user_info["name"], is_admin=_is_admin(user_info)):
        return "无权查看", 403
    path = image_file_path(message)
    if not path:
        return "图片不存在", 404
    return send_file(path)


@events_bp.route("/messages/<kind>/<int:event_id>")
@login_required_template
def chat_room_route(user_info, kind, event_id):
    if not _chat_kind_open(kind):
        flash("聊天室不存在。", "error")
        return redirect(url_for("events.chat_list_route"))
    room = get_open_room(kind, event_id)
    if room is None:
        flash("号召聊天室不存在。" if kind == KIND_TMP else "聊天室已关闭。", "info")
        return redirect(url_for("events.chat_list_route"))
    player = user_info["name"]
    is_admin = _is_admin(user_info)
    if kind == KIND_TMP and not is_participant(room["id"], player):
        ensure_viewer(room["id"], player)
    allowed = can_access_room(room["id"], player, is_admin=is_admin)
    messages = []
    games = []
    if allowed:
        if not is_participant(room["id"], player):
            ensure_viewer(room["id"], player)
        messages = _chat_payloads(list_messages(room["id"]), player)
        mark_read(room["id"], player)
        for row in boardgames_api.list_picker_rows():
            games.append(
                {
                    "id": row["id"],
                    "name": row.get("board_game_name") or "",
                    "owner": row.get("owner") or "",
                    "owner_display": "",
                    "min_players": row.get("min_players"),
                    "max_players": row.get("max_players"),
                    "image_url": _chat_game_image_url(row.get("image_path")),
                }
            )
        _label_game_people(games)
    is_organizer = bool(
        allowed and kind in CHAT_KINDS and player == (room.get("inviter") or "")
    )
    announce_cooldown = cooldown_remaining_seconds(kind, event_id) if is_organizer else 0
    return render_template(
        "chat_room.html",
        room=room,
        messages=messages,
        allowed=allowed,
        current_user=player,
        chat_games=games,
        is_organizer=is_organizer,
        announce_cooldown=announce_cooldown,
    )


@events_bp.route("/messages/<kind>/<int:event_id>/poll")
@login_required_template
def chat_poll_route(user_info, kind, event_id):
    room = get_open_room(kind, event_id) if _chat_kind_open(kind) else None
    if room is None:
        return jsonify({"ok": False, "message": "聊天室已关闭。"}), 404
    player = user_info["name"]
    is_admin = _is_admin(user_info)
    if not can_access_room(room["id"], player, is_admin=is_admin):
        return jsonify({"ok": False, "message": _chat_join_message(kind)}), 403
    if not is_participant(room["id"], player):
        ensure_viewer(room["id"], player)
    try:
        after_id = int(request.args.get("after", 0))
    except (TypeError, ValueError):
        after_id = 0
    messages = _chat_payloads(list_messages(room["id"], after_id=after_id), player)
    mark_read(room["id"], player)
    return jsonify({"ok": True, "messages": messages})


@events_bp.route("/messages/<kind>/<int:event_id>/send", methods=["POST"])
@login_required_template
def chat_send_route(user_info, kind, event_id):
    room = get_open_room(kind, event_id) if _chat_kind_open(kind) else None
    if room is None:
        return jsonify({"ok": False, "message": "聊天室已关闭。"}), 404
    player = user_info["name"]
    is_admin = _is_admin(user_info)
    if not can_access_room(room["id"], player, is_admin=is_admin):
        return jsonify({"ok": False, "message": _chat_join_message(kind)}), 403
    if not is_participant(room["id"], player):
        ensure_viewer(room["id"], player)
    image = request.files.get("image")
    if image and (image.filename or "").strip():
        ok, err, message = post_image(room["id"], player, image)
    else:
        payload = request.get_json(silent=True) or {}
        game_id = payload.get("game_id")
        if game_id is None:
            game_id = request.form.get("game_id")
        if game_id not in (None, ""):
            ok, err, message = post_game(room["id"], player, game_id)
        else:
            body = payload.get("body")
            if body is None:
                body = request.form.get("body")
            ok, err, message = post_message(room["id"], player, body or "")
    if not ok:
        return jsonify({"ok": False, "message": err or "发送失败。"}), 400
    return jsonify({"ok": True, "message": _chat_one(message, player)})


@events_bp.route("/messages/<kind>/<int:event_id>/announce", methods=["POST"])
@login_required_template
def chat_announce_route(user_info, kind, event_id):
    room = get_open_room(kind, event_id) if kind in CHAT_KINDS else None
    if room is None:
        return jsonify({"ok": False, "message": "聊天室已关闭。"}), 404
    player = user_info["name"]
    if player != (room.get("inviter") or ""):
        return jsonify({"ok": False, "message": "只有活动组织者可以发公告。"}), 403
    if not can_access_room(room["id"], player, is_admin=_is_admin(user_info)):
        return jsonify({"ok": False, "message": "请先报名后再发言。"}), 403
    payload = request.get_json(silent=True) or {}
    body = payload.get("body")
    if body is None:
        body = request.form.get("body")
    ok, err, message, remain = publish_organizer_announcement(
        kind, event_id, room["id"], player, body or ""
    )
    if not ok:
        status = 429 if remain > 0 else 400
        return jsonify({"ok": False, "message": err or "发送失败。", "cooldown_seconds": remain}), status
    return jsonify({
        "ok": True,
        "message": _chat_one(message, player),
        "cooldown_seconds": remain,
    })


@events_bp.route("/api/wechat/announcements", methods=["GET"])
def wechat_announcements_route():
    if not robot_authorized(request.headers.get("Authorization")):
        return jsonify({"ok": False, "message": "未授权"}), 401
    return jsonify({"announcements": list_pending_announcements()})


@events_bp.route("/api/wechat/announcements/<int:announcement_id>/sent", methods=["POST"])
def wechat_announcement_sent_route(announcement_id):
    if not robot_authorized(request.headers.get("Authorization")):
        return jsonify({"ok": False, "message": "未授权"}), 401
    if not remove_sent_announcement(announcement_id):
        return jsonify({"ok": False, "message": "公告不存在或已移除"}), 404
    return jsonify({"ok": True})
