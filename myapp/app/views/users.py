import hashlib
import hmac
import json
from urllib.parse import unquote

from flask import Blueprint, flash, redirect, render_template, request, jsonify, make_response, send_file, url_for
import jwt
import datetime

from app.models.database import get_user_db
from app.models.crypt import hash_password, verify_password
from app.models.config import get_config
from app.models.mailer import send_verification_code
from app.identity import get_current_user, login_required_template, token_required
from app.identity.auth import extract_auth_token, safe_redirect_target
from app.identity.permissions import (
    ACTIVITY_ABSENT_COUNT_COLUMN,
    ACTIVITY_JOINED_COUNT_COLUMN,
    ACTIVITY_ORGANIZED_COUNT_COLUMN,
    ASSOCIATION_ROLE_COLUMN,
    ASSOCIATION_ROLE_VALUES,
    ADMIN_RANK,
    association_role_of,
    association_role_rank,
    CONTACT_INFO_COLUMN,
    EMAIL_COLUMN,
    EMAIL_VERIFIED_COLUMN,
    MANAGE_ACCOUNT_PERMISSION,
    LEGACY_MANAGE_ACCOUNT_COLUMN,
    MEMBER_ORDER_NO_COLUMN,
    NICKNAME_CHANGED_AT_COLUMN,
    NICKNAME_COLUMN,
    NICKNAME_MAX_LEN,
    MEMBER_REVIEW_NOTE_COLUMN,
    PERMISSION_BOTC_EDITION_AUTHOR,
    PERMISSION_STORYTELLER,
    PERMISSION_TRPG_DM,
    PERMISSION_TRPG_MODULE_AUTHOR,
    SCRIPT_BITMAP_COLUMN,
    SOCIAL_ROLE_COLUMN,
    SOCIAL_ROLE_VALUES,
    build_permission_update_fields,
    enrich_user_permissions,
    ensure_user_permission_schema,
    display_name_of,
    permission_bitmap_descriptions,
    user_is_admin,
)
from app.user.blacklist import (
    add_to_blacklist,
    add_to_global_blacklist,
    is_blocked,
    is_globally_blocked,
    remove_from_blacklist,
    remove_from_global_blacklist,
)
from app.user.email_codes import (
    CONFIRM_RESEND_MESSAGE,
    bind_user_email,
    consume_email_code,
    create_email_code,
    find_user_by_account,
    find_user_by_email,
    is_valid_email,
    normalize_email,
    user_email_verified,
)
from app.user.membership import (
    membership_credential_status,
    silent_verify_membership,
    submit_member_order,
    user_is_member,
    user_member_locked,
)

from app.models.usericon import save_user_icon, user_icon_url
from app.models.wechat_bills import (
    import_qr_income_from_text,
    insert_manual_qr_income,
    list_qr_income_rows,
)

# 注意：db和app在主程序中初始化，然后注入
users_bp = Blueprint(
    "users",
    __name__,
    url_prefix="/user",
    template_folder="../user/templates",
    static_folder="../user/static",
    static_url_path="/user/static",
)


def _is_temporary_user(user_row) -> bool:
    if not user_row:
        return False
    password_hash = user_row["password_hash"] if "password_hash" in user_row.keys() else None
    return password_hash is None or password_hash == ""


def _row_get(user, key, default=None):
    if not user:
        return default
    try:
        if key in user.keys():
            val = user[key]
            return default if val is None else val
    except Exception:
        pass
    return default


def _issue_auth_response(user, extra=None):
    token = jwt.encode(
        {"user_id": user["id"], "exp": datetime.datetime.utcnow() + datetime.timedelta(days=365)},
        get_config("secret_key"),
        algorithm="HS256",
    )
    if isinstance(token, bytes):
        token = token.decode("ascii")
    payload = {"status": "success", "id": user["id"], "token": token}
    if extra:
        payload.update(extra)
    resp = make_response(jsonify(payload))
    resp.set_cookie("token", token, httponly=True, samesite="Lax")
    return resp


def _json_body():
    if request.is_json:
        return request.get_json(silent=True) or {}
    return {}


def _req_val(*keys):
    body = _json_body()
    for key in keys:
        v = request.form.get(key)
        if v is None:
            v = body.get(key)
        if v is not None and str(v).strip() != "":
            return v if not isinstance(v, str) else v.strip()
    return None


def _req_bool(*keys) -> bool:
    body = _json_body()
    for key in keys:
        v = request.form.get(key)
        if v is None:
            v = body.get(key)
        if v is None:
            continue
        if isinstance(v, bool):
            return v
        if isinstance(v, (int, float)):
            return int(v) != 0
        if isinstance(v, str):
            return v.strip().lower() in ("1", "true", "yes", "on")
    return False


def _dispatch_send_code(email: str, purpose: str):
    code, err, need_confirm = create_email_code(
        email,
        purpose=purpose,
        confirm_resend=_req_bool("confirm_resend"),
    )
    if need_confirm:
        return jsonify({"status": "confirm_resend", "reason": CONFIRM_RESEND_MESSAGE})
    if err:
        return jsonify({"status": "failed", "reason": err})
    ok, detail = send_verification_code(email, code, purpose=purpose)
    if not ok:
        return jsonify({"status": "failed", "reason": f"发送失败：{detail}"})
    return jsonify({"status": "success", "delivery": detail})


def _serialize_user_profile(user):
    member_order = _row_get(user, MEMBER_ORDER_NO_COLUMN, "") or ""
    email = _row_get(user, EMAIL_COLUMN, "") or ""
    return {
        "status": "success",
        "username": user["name"],
        "nickname": display_name_of(user),
        "id": user["id"],
        PERMISSION_STORYTELLER: user[PERMISSION_STORYTELLER],
        PERMISSION_BOTC_EDITION_AUTHOR: user[PERMISSION_BOTC_EDITION_AUTHOR],
        PERMISSION_TRPG_DM: user[PERMISSION_TRPG_DM],
        PERMISSION_TRPG_MODULE_AUTHOR: user[PERMISSION_TRPG_MODULE_AUTHOR],
        ASSOCIATION_ROLE_COLUMN: association_role_of(user),
        "association_rank": association_role_rank(user),
        SOCIAL_ROLE_COLUMN: user.get(SOCIAL_ROLE_COLUMN, "保密"),
        CONTACT_INFO_COLUMN: user.get(CONTACT_INFO_COLUMN, "保密"),
        ACTIVITY_ORGANIZED_COUNT_COLUMN: user.get(ACTIVITY_ORGANIZED_COUNT_COLUMN, 0),
        ACTIVITY_JOINED_COUNT_COLUMN: user.get(ACTIVITY_JOINED_COUNT_COLUMN, 0),
        ACTIVITY_ABSENT_COUNT_COLUMN: user.get(ACTIVITY_ABSENT_COUNT_COLUMN, 0),
        "email": email,
        "email_verified": bool(_row_get(user, EMAIL_VERIFIED_COLUMN, 0)),
        "member_order_no": member_order,
        "member_review_note": _row_get(user, MEMBER_REVIEW_NOTE_COLUMN, "") or "",
        "member_credential_status": membership_credential_status(user),
        "member_locked": user_member_locked(user),
        "member_pending": bool(member_order) and not user_is_member(user),
        "lastLogin": user["lastLogin"],
    }


def _parse_nickname_changed_at(value):
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.datetime.strptime(text[:26], fmt)
        except ValueError:
            continue
    try:
        return datetime.datetime.fromisoformat(text.replace("Z", ""))
    except ValueError:
        return None


def _nickname_cooldown_remaining(changed_at):
    when = _parse_nickname_changed_at(changed_at)
    if when is None:
        return None
    until = when + datetime.timedelta(hours=48)
    now = datetime.datetime.utcnow()
    if now >= until:
        return None
    return until - now


def _format_cooldown(delta):
    total = int(delta.total_seconds())
    if total < 60:
        return "不到 1 分钟"
    hours, minutes = divmod(total // 60, 60)
    if hours:
        return f"{hours} 小时 {minutes} 分钟"
    return f"{minutes} 分钟"


# ---------------- 路由 ----------------
@users_bp.route("/")
@login_required_template
def user_page(user_info):
    ensure_user_permission_schema()
    user_db = get_user_db()
    row = user_db.execute("SELECT * FROM user_info WHERE id=?", (user_info["id"],)).fetchone()
    user_db.close()
    profile = enrich_user_permissions(dict(row)) if row else user_info
    if profile is not None:
        profile = dict(profile)
        profile["member_credential_status"] = membership_credential_status(profile)
        profile["display_name"] = display_name_of(profile)
        remain = _nickname_cooldown_remaining(profile.get(NICKNAME_CHANGED_AT_COLUMN))
        profile["nickname_locked"] = remain is not None
        profile["nickname_cooldown_text"] = _format_cooldown(remain) if remain else ""
    return render_template("view_user.html", user_info=profile)


@users_bp.route("/nickname", methods=["POST"])
@login_required_template
def update_nickname(user_info):
    nickname = (request.form.get("nickname") or "").strip()
    if not nickname or len(nickname) > NICKNAME_MAX_LEN:
        flash(f"昵称需要 1 到 {NICKNAME_MAX_LEN} 个字。", "error")
        return redirect(url_for("users.user_page"))

    ensure_user_permission_schema()
    user_db = get_user_db()
    row = user_db.execute(
        f"SELECT name, {NICKNAME_COLUMN}, {NICKNAME_CHANGED_AT_COLUMN} FROM user_info WHERE id=?",
        (user_info["id"],),
    ).fetchone()
    if not row:
        user_db.close()
        flash("未找到该用户。", "error")
        return redirect(url_for("users.user_page"))
    current = ((row[NICKNAME_COLUMN] or "").strip() or (row["name"] or "").strip())
    if nickname == current:
        user_db.close()
        flash("昵称没有变化。", "error")
        return redirect(url_for("users.user_page"))
    remain = _nickname_cooldown_remaining(row[NICKNAME_CHANGED_AT_COLUMN])
    if remain is not None:
        user_db.close()
        flash(f"48 小时内只能修改一次昵称，还需等待 {_format_cooldown(remain)}。", "error")
        return redirect(url_for("users.user_page"))
    changed_at = datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    user_db.execute(
        f"UPDATE user_info SET {NICKNAME_COLUMN}=?, {NICKNAME_CHANGED_AT_COLUMN}=? WHERE id=?",
        (nickname, changed_at, user_info["id"]),
    )
    user_db.commit()
    user_db.close()
    flash("昵称已更新。", "success")
    return redirect(url_for("users.user_page"))


@users_bp.route("/profile/<int:user_id>", methods=["GET"])
@login_required_template
def view_user_profile(user_info, user_id):
    """查看其他用户公开资料（只读）；与本人中心区分。"""
    if int(user_id) == int(user_info["id"]):
        return redirect(url_for("users.user_page"))

    ensure_user_permission_schema()
    user_db = get_user_db()
    row = user_db.execute("SELECT * FROM user_info WHERE id=?", (user_id,)).fetchone()
    user_db.close()
    if not row:
        flash("未找到该用户。", "error")
        return redirect(url_for("events.browse_events"))

    profile = enrich_user_permissions(dict(row))
    profile.pop("password_hash", None)
    return render_template(
        "view_user_public.html",
        profile=profile,
        blacklisted=is_blocked(user_info["id"], profile["id"]),
        viewer_is_admin=user_is_admin(user_info),
        globally_blacklisted=is_globally_blocked(profile["id"]),
    )


@users_bp.route("/profile/<int:user_id>/blacklist", methods=["POST"])
@login_required_template
def toggle_blacklist(user_info, user_id):
    if int(user_id) == int(user_info["id"]):
        flash("不能把自己加入黑名单。", "error")
        return redirect(url_for("users.user_page"))

    ensure_user_permission_schema()
    user_db = get_user_db()
    row = user_db.execute("SELECT id, name FROM user_info WHERE id=?", (user_id,)).fetchone()
    user_db.close()
    if not row:
        flash("未找到该用户。", "error")
        return redirect(url_for("events.browse_events"))

    action = (request.form.get("action") or "").strip()
    if action in ("add_global", "remove_global") and not user_is_admin(user_info):
        ok, message = False, "只有管理员可以操作全局黑名单。"
    elif action == "add":
        ok, message = add_to_blacklist(
            user_info["id"],
            row["id"],
            user_info["name"],
            row["name"],
        )
    elif action == "remove":
        ok, message = remove_from_blacklist(user_info["id"], row["id"])
    elif action == "add_global":
        ok, message = add_to_global_blacklist(user_info["id"], row["id"], row["name"])
    elif action == "remove_global":
        ok, message = remove_from_global_blacklist(row["id"])
    else:
        ok, message = False, "无效的黑名单操作。"
    flash(message, "success" if ok else "error")
    return redirect(url_for("users.view_user_profile", user_id=user_id))


@users_bp.route("/login")
def user_login():
    raw_next = request.args.get("next")
    next_url = ""
    if raw_next:
        next_url = safe_redirect_target(unquote(raw_next)) or ""
    return render_template("login.html", next_url=next_url)

@users_bp.route("/register_submit", methods=["POST"])
def register():
    username = _req_val("username")
    password = _req_val("password")
    email = normalize_email(_req_val("email") or "")
    code = _req_val("code")

    if not username or not password:
        return jsonify({"status": "failed", "reason": "请填写用户昵称和密码"})
    if not email or not is_valid_email(email):
        return jsonify({"status": "failed", "reason": "请填写有效邮箱"})
    if not code:
        return jsonify({"status": "failed", "reason": "请填写邮箱验证码"})
    if len(password) < 6:
        return jsonify({"status": "failed", "reason": "密码至少 6 位"})

    ensure_user_permission_schema()
    if find_user_by_email(email):
        return jsonify({"status": "failed", "reason": "该邮箱已被注册"})

    if not consume_email_code(email, code, purpose="register"):
        return jsonify({"status": "failed", "reason": "验证码无效或已过期"})

    user_db = get_user_db()
    existing_user = user_db.execute("SELECT * FROM user_info WHERE name=?", (username,)).fetchone()

    if existing_user and not _is_temporary_user(existing_user):
        user_db.close()
        return jsonify({"status": "failed", "reason": "该用户昵称已被占用，请换一个显示名"})

    hashed_pw = hash_password(password)
    if existing_user and _is_temporary_user(existing_user):
        user_db.execute(
            f"""
            UPDATE user_info
            SET
                password_hash = ?,
                icon = ?,
                title = ?,
                {MANAGE_ACCOUNT_PERMISSION} = 0,
                {SCRIPT_BITMAP_COLUMN} = 0,
                {ASSOCIATION_ROLE_COLUMN} = '普通玩家',
                {SOCIAL_ROLE_COLUMN} = '保密',
                {CONTACT_INFO_COLUMN} = '保密',
                {EMAIL_COLUMN} = ?,
                {EMAIL_VERIFIED_COLUMN} = 1,
                lastLogin = ?
            WHERE name = ?
            """,
            (hashed_pw, "", "", email, datetime.datetime.utcnow(), username),
        )
    else:
        user_db.execute(
            f"""INSERT INTO user_info
            (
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
                {EMAIL_COLUMN},
                {EMAIL_VERIFIED_COLUMN},
                lastLogin,
                {NICKNAME_COLUMN}
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                username,
                hashed_pw,
                "",
                "",
                False,
                0,
                "普通玩家",
                "保密",
                "保密",
                0,
                0,
                0,
                email,
                1,
                datetime.datetime.utcnow(),
                username,
            ),
        )
    user_db.commit()
    user = user_db.execute("SELECT * FROM user_info WHERE name=?", (username,)).fetchone()
    user_db.close()
    return _issue_auth_response(user)


@users_bp.route("/send_code", methods=["POST"])
def send_code():
    email = normalize_email(_req_val("email") or "")
    if not email or not is_valid_email(email):
        return jsonify({"status": "failed", "reason": "请填写有效邮箱"})
    if find_user_by_email(email):
        return jsonify({"status": "failed", "reason": "该邮箱已被注册"})
    return _dispatch_send_code(email, purpose="register")


@users_bp.route("/send_reset_code", methods=["POST"])
def send_reset_code():
    account = _req_val("account", "username", "email") or ""
    user = find_user_by_account(account)
    if not user:
        return jsonify({"status": "failed", "reason": "未找到该账号"})
    if not user_email_verified(user):
        return jsonify({"status": "failed", "reason": "尚未验证邮箱，无法重设密码"})
    email = normalize_email(user["email"])
    return _dispatch_send_code(email, purpose="reset")


@users_bp.route("/reset_password_submit", methods=["POST"])
def reset_password_submit():
    account = _req_val("account", "username", "email") or ""
    code = _req_val("code") or ""
    password = _req_val("password", "new_password") or ""
    password2 = _req_val("password2", "new_password2")
    if not account or not code or not password:
        return jsonify({"status": "failed", "reason": "请填写完整信息"})
    if len(password) < 6:
        return jsonify({"status": "failed", "reason": "密码至少 6 位"})
    if password2 is not None and password != password2:
        return jsonify({"status": "failed", "reason": "两次密码不一致"})

    user = find_user_by_account(account)
    if not user:
        return jsonify({"status": "failed", "reason": "未找到该账号"})
    if not user_email_verified(user):
        return jsonify({"status": "failed", "reason": "尚未验证邮箱，无法重设密码"})
    email = normalize_email(user["email"])
    if not consume_email_code(email, code, purpose="reset"):
        return jsonify({"status": "failed", "reason": "验证码无效或已过期"})

    ensure_user_permission_schema()
    user_db = get_user_db()
    user_db.execute(
        "UPDATE user_info SET password_hash = ? WHERE id = ?",
        (hash_password(password), user["id"]),
    )
    user_db.commit()
    latest = user_db.execute("SELECT * FROM user_info WHERE id = ?", (user["id"],)).fetchone()
    user_db.close()
    return _issue_auth_response(latest)


@users_bp.route("/send_bind_code", methods=["POST"])
@token_required
def send_bind_code(current_user):
    email = normalize_email(_req_val("email") or "")
    if not email or not is_valid_email(email):
        return jsonify({"status": "failed", "reason": "请填写有效邮箱"})
    other = find_user_by_email(email)
    if other and other["id"] != current_user["id"]:
        return jsonify({"status": "failed", "reason": "该邮箱已被其他账号使用"})
    return _dispatch_send_code(email, purpose="bind")


@users_bp.route("/bind_email_submit", methods=["POST"])
@token_required
def bind_email_submit(current_user):
    email = normalize_email(_req_val("email") or "")
    code = _req_val("code") or ""
    if not email or not is_valid_email(email):
        return jsonify({"status": "failed", "reason": "请填写有效邮箱"})
    if not code:
        return jsonify({"status": "failed", "reason": "请填写验证码"})
    if not consume_email_code(email, code, purpose="bind"):
        return jsonify({"status": "failed", "reason": "验证码无效或已过期"})
    ok, err = bind_user_email(current_user["name"], email)
    if not ok:
        return jsonify({"status": "failed", "reason": err or "绑定失败"})
    return jsonify({"status": "success", "email": email, "email_verified": True})


@users_bp.route("/login_submit", methods=["POST"])
def login():
    account = _req_val("username")
    password = _req_val("password")

    if not account or not password:
        return jsonify({"status": "failed", "reason": "Missing username or password"})

    user = find_user_by_account(account)

    if not user or _is_temporary_user(user):
        return jsonify({"status": "failed", "reason": "用户不存在，请先注册"})
    if not verify_password(user["password_hash"], password):
        return jsonify({"status": "failed", "reason": "密码有误"})

    return _issue_auth_response(user)
@users_bp.route("/logout", methods=["POST"])
def logout():
    resp = make_response(jsonify({"status": "success"}))
    resp.delete_cookie("token")
    return resp


@users_bp.route("/establish_session", methods=["POST"])
def establish_session():
    """用 Cookie 或 Bearer 中的 JWT 校验后（再）下发 HttpOnly Cookie，便于整页导航与 WebView 补全会话。"""
    token = extract_auth_token()
    if not token:
        return jsonify({"status": "failed", "reason": "缺少 token"}), 401
    user = get_current_user(update_last_login=False)
    if not user:
        return jsonify({"status": "failed", "reason": "无效或过期 token"}), 401
    resp = make_response(jsonify({"status": "success"}))
    resp.set_cookie("token", token, httponly=True, samesite="Lax")
    return resp


@users_bp.route("/me", methods=["GET"])
@token_required
def me(current_user):  # 须 Cookie 或 Authorization: Bearer；前端请用 ClockTowerAuth.authFetch
    ensure_user_permission_schema()
    user_db = get_user_db()
    row = user_db.execute("SELECT * FROM user_info WHERE id=?", (current_user["id"],)).fetchone()
    user_db.close()
    if not row:
        return jsonify({"status": "failed", "reason": "User not found"}), 404
    user = enrich_user_permissions(dict(row))
    user_data = _serialize_user_profile(user)

    secret_key = get_config("secret_key")
    payload = json.dumps(user_data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    signature = hmac.new(
        secret_key.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return jsonify({**user_data, "signature": signature})


@users_bp.route("/verify_email", methods=["GET"])
@login_required_template
def verify_email(user_info):
    ensure_user_permission_schema()
    user_db = get_user_db()
    row = user_db.execute("SELECT * FROM user_info WHERE id=?", (user_info["id"],)).fetchone()
    user_db.close()
    profile = enrich_user_permissions(dict(row)) if row else user_info
    return render_template("verify_email.html", user=profile, current_user=user_info["name"])


@users_bp.route("/membership", methods=["GET", "POST"])
@login_required_template
def membership(user_info):
    ensure_user_permission_schema()
    if request.method == "POST":
        order_no = request.form.get("order_no") or ""
        ok, status, message = submit_member_order(user_info["name"], order_no)
        flash(message, "success" if ok else "error")
        if status == "granted":
            flash("会员资质已通过验证。", "success")
        return redirect(url_for("users.membership"))

    user_db = get_user_db()
    row = user_db.execute("SELECT * FROM user_info WHERE id=?", (user_info["id"],)).fetchone()
    user_db.close()
    profile = enrich_user_permissions(dict(row)) if row else user_info
    return render_template(
        "membership.html",
        user=profile,
        is_member=user_is_member(profile),
        member_locked=user_member_locked(profile),
        current_user=user_info["name"],
    )


@users_bp.route("/skip_email_prompt", methods=["POST"])
@token_required
def skip_email_prompt(_current_user):
    """前端可用 localStorage；此接口返回成功以便兼容。"""
    return jsonify({"status": "success"})


@users_bp.route("/read_icon/<int:id>", methods=["GET"])
def read_icon(id):
    return send_file(user_icon_url(id), mimetype=f'image/jpg')
    
# --- 新增上传头像路由 ---
@users_bp.route("/upload_icon", methods=["POST"])
@token_required
def upload_icon(current_user):  # current_user 由 token_required；fetch 须带 Cookie 或 Authorization: Bearer
    # 确保上传目录存在
    # 1. 检查请求中是否有文件部分
    if 'image' not in request.files:
        return jsonify({"status": "failed", "reason": "未找到图片文件"}), 400

    image = request.files['image']

    # 2. 检查文件名是否为空
    if image.filename == '':
        return jsonify({"status": "failed", "reason": "文件名不能为空"}), 400

    status, reason = save_user_icon(current_user['id'], image)
    if status:
        return jsonify({
            "status": "success",
            "reason": "成功上传"
        })
    else:
        return jsonify({"status": "failed", "reason": reason}), 500
        
@users_bp.route("/view_user/<int:user_id>", methods=["POST"])
def view_user(user_id):
    user_db = get_user_db()
    user = user_db.execute("SELECT * FROM user_info WHERE id=?", (user_id,)).fetchone()
    user_db.close()
    if not user:
        return jsonify({"status": "failed", "reason": "User not found"})
    user = enrich_user_permissions(dict(user))
    return jsonify(_serialize_user_profile(user))


@users_bp.route("/view_user_by_name", methods=["POST"])
def view_user_by_name():
    # 须 Cookie 或 Authorization: Bearer；前端请用 ClockTowerAuth.authFetch（与 token_required 一致）
    operator = get_current_user(update_last_login=False)
    if not operator:
        return jsonify({"status": "failed", "reason": "请先登录"}), 401
    if not user_is_admin(operator):
        return jsonify({"status": "failed", "reason": "您没有权限查看其他用户档案"}), 403

    payload = request.get_json(silent=True) if request.is_json else {}
    if payload is None:
        payload = {}
    username = request.form.get("username") or payload.get("username")
    if not username:
        return jsonify({"status": "failed", "reason": "缺少用户名"})

    user_db = get_user_db()
    user = user_db.execute("SELECT * FROM user_info WHERE name=?", (username,)).fetchone()
    user_db.close()
    if not user:
        return jsonify({"status": "failed", "reason": "目标用户不存在"})
    user = enrich_user_permissions(dict(user))
    return jsonify(_serialize_user_profile(user))

@users_bp.route("/edit_user", methods=["GET"])
def edit_user():
    user = get_current_user(update_last_login=False)
    if not user:
        return redirect(url_for('users.user_page'))
    if not user_is_admin(user):
        return "❌ 您没有权限编辑其他用户，请联系管理员。"
    return render_template("edit_user.html")


@users_bp.route("/import_wechat_bills", methods=["GET", "POST"])
def import_wechat_bills():
    """管理员：批量粘贴 CSV，或手动录入单条订单。"""
    user = get_current_user(update_last_login=False)
    if not user:
        return redirect(url_for("users.user_page"))
    if not user_is_admin(user):
        return "❌ 您没有权限导入账单，请联系管理员。"

    error = None
    pasted = ""
    manual_order = ""
    manual_peer = ""
    manual_note = ""
    if request.method == "POST":
        mode = (request.form.get("mode") or "csv").strip()
        if mode == "manual":
            manual_order = (request.form.get("order_no") or "").strip()
            manual_peer = (request.form.get("peer") or "").strip()
            manual_note = (request.form.get("note") or "").strip()
            status, detail = insert_manual_qr_income(
                manual_order,
                manual_peer,
                note=manual_note,
                source_label=f"manual:{user.get('name') or 'admin'}",
            )
            if status == "ok":
                flash(f"已手动导入订单 {detail['订单号']}（用户名：{detail['交易对方']}）。", "success")
                return redirect(url_for("users.import_wechat_bills"))
            if status == "duplicate":
                error = (
                    f"订单号已存在，拒绝重复导入："
                    f"{detail['订单号']}（已有用户名：{detail['交易对方']}，核销：{detail['核销']}）。"
                )
            else:
                error = detail if isinstance(detail, str) else "手动导入失败。"
        else:
            pasted = (request.form.get("bill_csv") or "").strip()
            if not pasted:
                error = "请粘贴微信导出的账单 CSV 全文。"
            else:
                try:
                    stats = import_qr_income_from_text(
                        pasted,
                        source_label=f"web_paste:{user.get('name') or 'admin'}",
                    )
                    flash(
                        f"解析 {stats['parsed']} 条，新写入 {stats['inserted']} 条，"
                        f"跳过重复 {stats['skipped']} 条；库中现有 {stats['total']} 条。",
                        "success",
                    )
                    return redirect(url_for("users.import_wechat_bills"))
                except ValueError as exc:
                    error = str(exc)
                except Exception:
                    error = "导入失败，请检查粘贴内容是否为完整的微信账单 CSV。"

    all_rows = list_qr_income_rows()
    recent = list(reversed(all_rows))[:20]
    return render_template(
        "import_wechat_bills.html",
        current_user=user.get("name"),
        error=error,
        pasted=pasted,
        manual_order=manual_order,
        manual_peer=manual_peer,
        manual_note=manual_note,
        recent=recent,
        total_count=len(all_rows),
    )


@users_bp.route("/permission_update", methods=["POST"])
def permission_update():
    # 须 Cookie 或 Authorization: Bearer；前端请用 ClockTowerAuth.authFetch
    ensure_user_permission_schema()
    user = get_current_user(update_last_login=False)
    if not user:
        return redirect(url_for('users.user_page'))
    if not user_is_admin(user):
        return jsonify({"status": "failed", "reason": "您没有权限编辑其他用户"})
    
    username = request.form.get("username") or (request.json.get("username") if request.is_json else None)

    payload = request.get_json(silent=True) if request.is_json else {}
    if payload is None:
        payload = {}
    form_payload = request.form.to_dict() if request.form else {}
    merged_payload = {}
    merged_payload.update(form_payload)
    merged_payload.update(payload)

    user_db = get_user_db()
    user = user_db.execute("SELECT * FROM user_info WHERE name=?", (username,)).fetchone()
    if not user:
        user_db.close()
        return jsonify({"status": "failed", "reason": "目标用户不存在"})
    update_fields = build_permission_update_fields(merged_payload, dict(user))
    set_clause = ", ".join(f"{key}=?" for key in update_fields)
    update_values = list(update_fields.values())
    update_values.append(username)
    user_db.execute(f"UPDATE user_info SET {set_clause} WHERE name=?", update_values)
    user_db.commit()
    user_db.close()

    return jsonify({"status": "success"})


@users_bp.route("/association_role_update", methods=["POST"])
def association_role_update():
    # 须 Cookie 或 Authorization: Bearer；前端请用 ClockTowerAuth.authFetch
    ensure_user_permission_schema()
    user = get_current_user(update_last_login=False)
    if not user:
        return redirect(url_for('users.user_page'))
    if not user_is_admin(user):
        return jsonify({"status": "failed", "reason": "您没有权限编辑其他用户"})

    payload = request.get_json(silent=True) if request.is_json else {}
    if payload is None:
        payload = {}
    username = request.form.get("username") or payload.get("username")
    association_role = request.form.get(ASSOCIATION_ROLE_COLUMN) or payload.get(ASSOCIATION_ROLE_COLUMN)

    if not username:
        return jsonify({"status": "failed", "reason": "缺少目标用户名"})
    if association_role not in ASSOCIATION_ROLE_VALUES:
        return jsonify({"status": "failed", "reason": "无效的协会身份"})

    user_db = get_user_db()
    target = user_db.execute("SELECT id FROM user_info WHERE name=?", (username,)).fetchone()
    if not target:
        user_db.close()
        return jsonify({"status": "failed", "reason": "目标用户不存在"})
    user_db.execute(
        f"""
        UPDATE user_info
        SET {ASSOCIATION_ROLE_COLUMN}=?,
            {MANAGE_ACCOUNT_PERMISSION}=?
        WHERE name=?
        """,
        (association_role, int(association_role_rank({ASSOCIATION_ROLE_COLUMN: association_role}) == ADMIN_RANK), username),
    )
    column_names = {
        row["name"] for row in user_db.execute("PRAGMA table_info(user_info)").fetchall()
    }
    if LEGACY_MANAGE_ACCOUNT_COLUMN in column_names:
        user_db.execute(
            f"UPDATE user_info SET {LEGACY_MANAGE_ACCOUNT_COLUMN}=? WHERE name=?",
            (int(association_role_rank({ASSOCIATION_ROLE_COLUMN: association_role}) == ADMIN_RANK), username),
        )
    user_db.commit()
    user_db.close()
    return jsonify({"status": "success", ASSOCIATION_ROLE_COLUMN: association_role})


@users_bp.route("/social_role_update", methods=["POST"])
@users_bp.route("/profile_update", methods=["POST"])
@token_required
def social_role_update(current_user):  # 须 Cookie 或 Authorization: Bearer
    ensure_user_permission_schema()
    payload = request.get_json(silent=True) if request.is_json else {}
    if payload is None:
        payload = {}
    social_role = request.form.get(SOCIAL_ROLE_COLUMN) or payload.get(SOCIAL_ROLE_COLUMN)
    contact_info = request.form.get(CONTACT_INFO_COLUMN) or payload.get(CONTACT_INFO_COLUMN)

    update_parts = []
    update_values = []
    if social_role is not None:
        if social_role not in SOCIAL_ROLE_VALUES:
            return jsonify({"status": "failed", "reason": "无效的社会身份"})
        update_parts.append(f"{SOCIAL_ROLE_COLUMN}=?")
        update_values.append(social_role)

    if contact_info is not None:
        contact_info = str(contact_info).strip()
        if len(contact_info) > 128:
            return jsonify({"status": "failed", "reason": "联系方式过长（最多128字符）"})
        if not contact_info:
            contact_info = "保密"
        update_parts.append(f"{CONTACT_INFO_COLUMN}=?")
        update_values.append(contact_info)

    if not update_parts:
        return jsonify({"status": "failed", "reason": "未提供可更新字段"})

    user_db = get_user_db()
    update_values.append(current_user["id"])
    user_db.execute(f"UPDATE user_info SET {', '.join(update_parts)} WHERE id=?", update_values)
    user_db.commit()
    latest = user_db.execute(
        f"SELECT {SOCIAL_ROLE_COLUMN}, {CONTACT_INFO_COLUMN} FROM user_info WHERE id=?",
        (current_user["id"],),
    ).fetchone()
    user_db.close()
    return jsonify(
        {
            "status": "success",
            SOCIAL_ROLE_COLUMN: latest[SOCIAL_ROLE_COLUMN] if latest else (social_role or "保密"),
            CONTACT_INFO_COLUMN: latest[CONTACT_INFO_COLUMN] if latest else (contact_info or "保密"),
        }
    )


@users_bp.route("/permission_bitmap_definition", methods=["GET"])
@token_required
def permission_bitmap_definition(_current_user):  # 须 Cookie 或 Authorization: Bearer
    return jsonify({"status": "success", "bitmap_definition": permission_bitmap_descriptions()})