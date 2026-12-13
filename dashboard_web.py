import asyncio
import calendar
import csv
import datetime
import hmac
import io
import json
import os
import re
import time
from urllib.parse import quote
import discord
from flask import jsonify, request, session, Response


def _format_duration_hm(seconds: int) -> str:
    seconds = max(0, int(seconds or 0))
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    if hours > 0:
        return f"{hours}시간 {minutes}분"
    if minutes > 0:
        return f"{minutes}분"
    return f"{seconds}초"


def _strip_nick_tags(name: str) -> str:
    if not name:
        return ""
    cleaned = re.sub(r'\[[^\]]*\]\s*', '', name).strip()
    return re.sub(r'\s+', ' ', cleaned).strip().lower()


def _resolve_member_info(guild, user_id: int, fallback_nick: str = "") -> dict:
    if guild:
        member = guild.get_member(user_id)
        if member:
            return {
                "user_id": str(user_id),
                "display_name": member.display_name,
                "username": member.name,
                "avatar_url": str(member.display_avatar.url),
                "in_server": True,
            }
    disp = f"{fallback_nick} (퇴장)" if fallback_nick else f"알수없음 ({user_id})"
    return {
        "user_id": str(user_id),
        "display_name": disp,
        "username": fallback_nick or str(user_id),
        "avatar_url": "https://cdn.discordapp.com/embed/avatars/0.png",
        "in_server": False,
    }


def _parse_session_participants(p_raw, guild=None) -> list:
    """
    voice_game_sessions.participants 컬럼을 파싱해
    [{"key": str, "user_id": str, "name": str}, ...] 리스트로 반환합니다.
    호야.py는 {"user_id": "nickname"} 딕셔너리 JSON으로 저장하며,
    구형 리스트 형식도 함께 호환 처리합니다.
    """
    if p_raw is None:
        return []
    parsed = p_raw
    if isinstance(p_raw, str):
        try:
            parsed = json.loads(p_raw)
        except Exception:
            return []

    uniq = {}
    if isinstance(parsed, dict):
        for raw_k, raw_v in parsed.items():
            uid_str = str(raw_k).strip()
            saved_nick = str(raw_v).strip() if raw_v is not None else ""
            resolved_nick = saved_nick
            if guild and uid_str.isdigit():
                m = guild.get_member(int(uid_str))
                if m:
                    resolved_nick = m.display_name
            if not resolved_nick:
                resolved_nick = uid_str
            if not resolved_nick:
                continue
            key = f"id:{uid_str}" if uid_str.isdigit() else f"name:{_strip_nick_tags(resolved_nick) or resolved_nick.lower()}"
            uniq[key] = {
                "key": key,
                "user_id": uid_str if uid_str.isdigit() else "",
                "name": resolved_nick,
            }
    elif isinstance(parsed, (list, tuple)):
        for item in parsed:
            s_val = str(item).strip()
            if not s_val:
                continue
            uid_str = ""
            resolved_nick = s_val
            if s_val.isdigit():
                uid_str = s_val
                if guild:
                    m = guild.get_member(int(s_val))
                    if m:
                        resolved_nick = m.display_name
            key = f"id:{uid_str}" if uid_str else f"name:{_strip_nick_tags(resolved_nick) or resolved_nick.lower()}"
            uniq[key] = {
                "key": key,
                "user_id": uid_str,
                "name": resolved_nick,
            }
    return list(uniq.values())


def register_dashboard_routes(app, ctx: dict):
    """
    호야 봇 Flask 앱에 실시간 웹 대시보드 페이지 및 API 라우트를 등록합니다.
    """
    app.secret_key = os.getenv("DASHBOARD_SECRET_KEY") or os.urandom(32)
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

    def db_placeholder() -> str:
        return "%s" if ctx.get("DATABASE_URL") else "?"

    def lookup_fallback_nicknames(user_ids) -> dict:
        """서버에 없는 유저 ID의 최근 기록된 닉네임을 DB에서 찾아 {int_uid: nick}으로 반환합니다."""
        missing = [int(u) for u in set(user_ids) if str(u).isdigit()]
        if not missing:
            return {}
        found = {}
        try:
            conn = ctx["get_db_connection"]()
            cursor = conn.cursor()
            p = db_placeholder()
            placeholders = ",".join([p] * len(missing))
            try:
                cursor.execute(
                    f"SELECT user_id, user_name FROM voice_activity_logs WHERE user_id IN ({placeholders}) AND user_name IS NOT NULL AND user_name != '' ORDER BY id DESC",
                    tuple(missing),
                )
                for uid, uname in cursor.fetchall():
                    uid_i = int(uid)
                    if uid_i not in found and uname:
                        found[uid_i] = str(uname).strip()
            except Exception:
                pass
            still_missing = [u for u in missing if u not in found]
            if still_missing:
                ph2 = ",".join([p] * len(still_missing))
                try:
                    cursor.execute(
                        f"SELECT creator_id, creator_nick FROM voice_game_sessions WHERE creator_id IN ({ph2}) AND creator_nick IS NOT NULL AND creator_nick != '' ORDER BY session_id DESC",
                        tuple(still_missing),
                    )
                    for uid, cnick in cursor.fetchall():
                        uid_i = int(uid)
                        if uid_i not in found and cnick:
                            found[uid_i] = str(cnick).strip()
                except Exception:
                    pass
            cursor.close()
            conn.close()
        except Exception:
            pass
        return found

    def get_primary_guild():
        bot = ctx["bot"]
        guilds = list(bot.guilds) if bot else []
        if not guilds:
            return None
        guilds.sort(key=lambda g: g.member_count or len(g.members), reverse=True)
        return guilds[0]

    def get_admin_password() -> str:
        return os.getenv("DASHBOARD_PASSWORD", "heavenadmin")

    def is_admin_authenticated() -> bool:
        return bool(session.get("is_admin") is True)

    def run_bot_coro(coro, timeout=25):
        bot = ctx["bot"]
        if not bot or not bot.loop or not bot.is_ready():
            coro.close()
            raise RuntimeError("디스코드 봇이 아직 준비되지 않았습니다. 잠시 후 다시 시도해 주세요.")
        fut = asyncio.run_coroutine_threadsafe(coro, bot.loop)
        return fut.result(timeout=timeout)

    @app.route("/", methods=["GET", "HEAD"])
    def dashboard_home():
        if request.method == "HEAD":
            return Response("Bot is alive!", status=200)
        return Response(DASHBOARD_HTML, mimetype="text/html; charset=utf-8")

    @app.route("/health", methods=["GET", "HEAD"])
    def health_check():
        bot = ctx["bot"]
        return jsonify({
            "status": "ok",
            "bot_ready": bool(bot and bot.is_ready()),
            "server_time_kst": ctx["get_kst_now"]().strftime("%Y-%m-%d %H:%M:%S"),
        })

    # =========================
    # 공지 / 내전 일정 보드 API
    # =========================
    @app.route("/api/notices", methods=["GET"])
    def api_get_notices():
        notices = []
        try:
            conn = ctx["get_db_connection"]()
            cursor = conn.cursor()
            cursor.execute("SELECT id, tag, title, content, event_time, created_by, created_at FROM web_notices ORDER BY id DESC LIMIT 10")
            rows = cursor.fetchall()
            cursor.close()
            conn.close()
            for r in rows:
                notices.append({
                    "id": r[0],
                    "tag": r[1] or "📢 공지",
                    "title": r[2] or "",
                    "content": r[3] or "",
                    "event_time": r[4] or "",
                    "created_by": r[5] or "관리자",
                    "created_at": r[6] or "",
                })
        except Exception as e:
            print(f"❌ 공지 목록 조회 오류: {e}")
        return jsonify({"notices": notices})

    @app.route("/api/admin/notices", methods=["POST"])
    def api_create_notice():
        if not is_admin_authenticated():
            return jsonify({"error": "관리자 로그인이 필요합니다."}), 401
        data = request.get_json(silent=True) or {}
        tag = str(data.get("tag") or "📢 공지").strip()[:20]
        title = str(data.get("title") or "").strip()[:100]
        content = str(data.get("content") or "").strip()[:500]
        event_time = str(data.get("event_time") or "").strip()[:60]
        if not title:
            return jsonify({"error": "제목을 입력해 주세요."}), 400
        now_str = ctx["get_kst_now"]().strftime("%Y-%m-%d %H:%M")
        try:
            conn = ctx["get_db_connection"]()
            cursor = conn.cursor()
            p = db_placeholder()
            cursor.execute(
                f"INSERT INTO web_notices (tag, title, content, event_time, created_by, created_at) VALUES ({p}, {p}, {p}, {p}, {p}, {p})",
                (tag, title, content, event_time, "관리자", now_str),
            )
            conn.commit()
            cursor.close()
            conn.close()
            return jsonify({"ok": True})
        except Exception as e:
            return jsonify({"error": f"공지 등록 실패: {e}"}), 500

    @app.route("/api/admin/notices/<int:notice_id>", methods=["DELETE"])
    def api_delete_notice(notice_id: int):
        if not is_admin_authenticated():
            return jsonify({"error": "관리자 로그인이 필요합니다."}), 401
        try:
            conn = ctx["get_db_connection"]()
            cursor = conn.cursor()
            p = db_placeholder()
            cursor.execute(f"DELETE FROM web_notices WHERE id = {p}", (notice_id,))
            conn.commit()
            cursor.close()
            conn.close()
            return jsonify({"ok": True})
        except Exception as e:
            return jsonify({"error": f"공지 삭제 실패: {e}"}), 500

    # =========================
    # 실시간 현황 API
    # =========================
    @app.route("/api/overview", methods=["GET"])
    def api_overview():
        bot = ctx["bot"]
        guild = get_primary_guild()
        now_kst = ctx["get_kst_now"]()
        now_ts = time.time()

        if not guild:
            return jsonify({
                "ready": False,
                "server_name": "호야 봇 대시보드",
                "server_icon": "",
                "updated_at": now_kst.strftime("%Y-%m-%d %H:%M:%S"),
                "stats": {
                    "total_members": 0,
                    "voice_active_count": 0,
                    "today_total_seconds": 0,
                    "today_total_text": "0분",
                    "dormant_count": 0,
                    "active_channels_count": 0,
                },
                "voice_channels": [],
                "today_top": [],
            })

        members_snapshot = [m for m in list(guild.members) if not m.bot]
        dormant_extra_role_id = ctx["DORMANT_EXTRA_ROLE_ID"]
        dormant_count = sum(1 for m in members_snapshot if any(r.id == dormant_extra_role_id for r in m.roles))

        is_excluded_fn = ctx["is_excluded_voice_channel"]
        active_sessions = ctx["active_sessions"]

        voice_channels_data = []
        voice_active_count = 0
        for vc in list(guild.voice_channels):
            vc_members = [m for m in list(vc.members) if not m.bot]
            if not vc_members:
                continue
            excluded = is_excluded_fn(vc)
            voice_active_count += len(vc_members)
            member_items = []
            for m in vc_members:
                join_ts = active_sessions.get(m.id)
                live_sec = int(now_ts - join_ts) if join_ts and not excluded else 0
                vs = m.voice
                member_items.append({
                    "user_id": str(m.id),
                    "display_name": m.display_name,
                    "avatar_url": str(m.display_avatar.url),
                    "self_mute": bool(vs and (vs.self_mute or vs.mute)),
                    "self_deaf": bool(vs and (vs.self_deaf or vs.deaf)),
                    "streaming": bool(vs and vs.self_stream),
                    "live_text": _format_duration_hm(live_sec) if not excluded and live_sec > 0 else ("집계 제외" if excluded else "방금 입장"),
                })
            voice_channels_data.append({
                "channel_id": str(vc.id),
                "channel_name": vc.name,
                "category_name": vc.category.name if vc.category else "일반",
                "is_excluded": excluded,
                "member_count": len(member_items),
                "members": member_items,
            })

        today_stats = ctx["get_realtime_today_stats"]()
        today_total_seconds = sum(secs for _, secs in today_stats)
        today_top = []
        for idx, (uid, secs) in enumerate(today_stats[:5], start=1):
            info = _resolve_member_info(guild, int(uid))
            today_top.append({
                "rank": idx,
                "user_id": info["user_id"],
                "display_name": info["display_name"],
                "avatar_url": info["avatar_url"],
                "seconds": int(secs),
                "time_text": _format_duration_hm(secs),
            })

        return jsonify({
            "ready": bool(bot and bot.is_ready()),
            "server_name": guild.name,
            "server_icon": str(guild.icon.url) if guild.icon else "",
            "updated_at": now_kst.strftime("%Y-%m-%d %H:%M:%S"),
            "stats": {
                "total_members": len(members_snapshot),
                "voice_active_count": voice_active_count,
                "today_total_seconds": today_total_seconds,
                "today_total_text": _format_duration_hm(today_total_seconds),
                "dormant_count": dormant_count,
                "active_channels_count": len(voice_channels_data),
            },
            "voice_channels": voice_channels_data,
            "today_top": today_top,
        })

    # =========================
    # 통합 유저 프로필 팝업 API
    # =========================
    @app.route("/api/user/<int:user_id>", methods=["GET"])
    def api_user_profile(user_id: int):
        guild = get_primary_guild()
        now_kst = ctx["get_kst_now"]()
        kst_tz = datetime.timezone(datetime.timedelta(hours=9))
        info = _resolve_member_info(guild, user_id)

        member = guild.get_member(user_id) if guild else None
        joined_str = "-"
        status_badges = []
        if member:
            if member.joined_at:
                joined_str = member.joined_at.astimezone(kst_tz).strftime("%Y-%m-%d")
            role_ids = {r.id for r in member.roles}
            if member.voice and member.voice.channel:
                status_badges.append({"label": f"🔊 {member.voice.channel.name}", "cls": "badge-green"})
            if ctx["DORMANT_EXTRA_ROLE_ID"] in role_ids:
                status_badges.append({"label": "💤 휴면 상태", "cls": "badge-orange"})
            if member.guild_permissions.administrator:
                status_badges.append({"label": "🛡️ 관리자", "cls": "badge-blue"})

        # 음성 활동 통계 (오늘 / 이번 달 / 최근 30일 / 누적)
        today_map = {int(u): int(s) for u, s in ctx["get_realtime_today_stats"]()}
        cum_map = {int(u): int(s) for u, s in ctx["get_realtime_cumulative_stats"]()}
        month_data = ctx["get_monthly_voice_stats"](now_kst.year, now_kst.month)
        month_map = {int(u): int(s) for u, s in month_data.get("rankings", [])}
        recent_30d_sec = ctx["get_user_recent_voice_seconds"](user_id, ctx["DORMANT_DAYS_THRESHOLD"])

        today_sec = today_map.get(user_id, 0)
        month_sec = month_map.get(user_id, 0)
        total_sec = cum_map.get(user_id, 0)

        # 등록된 게임 아이디 (오버워치 · 배그 · 롤 캐시 활용)
        game_ids = []
        roster_cache = ctx["WEB_ROSTER_CACHE"]
        for tid, tinfo in ctx["TARGET_ROSTER_THREADS"].items():
            entry = roster_cache.get(tid)
            if not entry:
                continue
            for r in entry.get("records", []):
                if int(r.get("member_id", 0)) == user_id:
                    game_ids.append({
                        "game": tinfo.get("name", ""),
                        "emoji": tinfo.get("emoji", "🎮"),
                        "ids": r.get("contents", []),
                    })
                    break

        # 함께 가장 많이 게임한 단짝 TOP 5 (최근 90일 파티 세션 기반)
        buddies = []
        target_names = set()
        if info["display_name"]:
            target_names.add(info["display_name"].strip().lower())
            stripped = _strip_nick_tags(info["display_name"])
            if len(stripped) >= 2:
                target_names.add(stripped)
        if member and member.name:
            target_names.add(member.name.strip().lower())

        try:
            cutoff_90 = (now_kst.date() - datetime.timedelta(days=90)).strftime("%Y-%m-%d")
            conn = ctx["get_db_connection"]()
            cursor = conn.cursor()
            p = db_placeholder()
            cursor.execute(
                f"SELECT participants, duration_min FROM voice_game_sessions WHERE session_date >= {p} AND (is_active = 1 OR duration_min > 5)",
                (cutoff_90,),
            )
            rows = cursor.fetchall()
            cursor.close()
            conn.close()

            buddy_stats = {}  # key -> {"name": str, "count": int, "minutes": int}
            target_uid_str = str(user_id)
            for p_raw, dur_min in rows:
                plist = _parse_session_participants(p_raw, guild)
                if not plist:
                    continue

                matched_self = False
                for p_item in plist:
                    p_low = p_item["name"].strip().lower()
                    p_strip = _strip_nick_tags(p_item["name"])
                    if p_item["user_id"] == target_uid_str or p_low in target_names or (p_strip and p_strip in target_names):
                        matched_self = True
                        break
                if not matched_self:
                    continue

                d_min = int(dur_min or 0)
                for p_item in plist:
                    p_str = p_item["name"]
                    p_low = p_str.strip().lower()
                    p_strip = _strip_nick_tags(p_str)
                    if p_item["user_id"] == target_uid_str or p_low in target_names or (p_strip and p_strip in target_names):
                        continue
                    key = p_item["key"]
                    if key not in buddy_stats:
                        buddy_stats[key] = {"name": p_str, "count": 0, "minutes": 0}
                    else:
                        buddy_stats[key]["name"] = p_str
                    buddy_stats[key]["count"] += 1
                    buddy_stats[key]["minutes"] += d_min

            sorted_buddies = sorted(buddy_stats.values(), key=lambda x: (-x["count"], -x["minutes"]))[:5]
            buddies = sorted_buddies
        except Exception as e:
            print(f"❌ 유저 프로필 단짝 분석 오류 ({user_id}): {e}")

        return jsonify({
            "user_id": info["user_id"],
            "display_name": info["display_name"],
            "username": info["username"],
            "avatar_url": info["avatar_url"],
            "in_server": info["in_server"],
            "joined_date": joined_str,
            "badges": status_badges,
            "voice": {
                "today_text": _format_duration_hm(today_sec),
                "month_text": _format_duration_hm(month_sec),
                "recent_30d_text": _format_duration_hm(recent_30d_sec),
                "total_text": _format_duration_hm(total_sec),
            },
            "game_ids": game_ids,
            "buddies": buddies,
        })

    # =========================
    # 음성 랭킹 API
    # =========================
    @app.route("/api/rankings", methods=["GET"])
    def api_rankings():
        guild = get_primary_guild()
        mode = request.args.get("mode", "today")
        month_param = request.args.get("month", "")
        query = (request.args.get("q") or "").strip().lower()

        now_kst = ctx["get_kst_now"]()
        available_months = ctx["get_available_months"]() or [now_kst.strftime("%Y-%m")]

        if mode == "month":
            target_y, target_m = now_kst.year, now_kst.month
            if month_param and "-" in month_param:
                try:
                    p_y, p_m = month_param.split("-", 1)
                    target_y, target_m = int(p_y), int(p_m)
                except Exception:
                    pass
            m_data = ctx["get_monthly_voice_stats"](target_y, target_m)
            raw_rankings = m_data.get("rankings", [])
            period_label = f"{target_y}년 {target_m}월"
            selected_month = f"{target_y:04d}-{target_m:02d}"
        elif mode == "all":
            raw_rankings = ctx["get_realtime_cumulative_stats"]()
            period_label = "전체 누적"
            selected_month = available_months[0]
        else:
            raw_rankings = ctx["get_realtime_today_stats"]()
            period_label = f"오늘 ({ctx['get_current_date']()})"
            selected_month = available_months[0]

        max_seconds = raw_rankings[0][1] if raw_rankings else 1
        total_seconds = sum(secs for _, secs in raw_rankings)
        items = []
        for idx, (uid, secs) in enumerate(raw_rankings, start=1):
            info = _resolve_member_info(guild, int(uid))
            if query:
                if query not in info["display_name"].lower() and query not in info["username"].lower():
                    continue
            pct = round((secs / max_seconds) * 100, 1) if max_seconds > 0 else 0
            items.append({
                "rank": idx,
                "user_id": info["user_id"],
                "display_name": info["display_name"],
                "avatar_url": info["avatar_url"],
                "in_server": info["in_server"],
                "seconds": int(secs),
                "time_text": _format_duration_hm(secs),
                "percent": pct,
            })

        return jsonify({
            "mode": mode,
            "period_label": period_label,
            "selected_month": selected_month,
            "available_months": available_months,
            "total_users": len(raw_rankings),
            "total_seconds": total_seconds,
            "total_time_text": _format_duration_hm(total_seconds),
            "items": items[:200],
        })

    # =========================
    # 게임별 닉네임 명단 API
    # =========================
    @app.route("/api/rosters", methods=["GET"])
    def api_rosters():
        bot = ctx["bot"]
        guild = get_primary_guild()
        game_filter = request.args.get("game", "all")
        query = (request.args.get("q") or "").strip().lower()
        force_refresh = request.args.get("refresh") == "1"

        target_threads = ctx["TARGET_ROSTER_THREADS"]
        roster_cache = ctx["WEB_ROSTER_CACHE"]
        fetch_fn = ctx["fetch_thread_members_data"]

        key_map = {
            "ow": 1498269657176473685,
            "pubg": 1498269758934618142,
            "lol": 1498269846436319273,
        }
        selected_ids = [key_map[game_filter]] if game_filter in key_map else list(target_threads.keys())

        games_output = []
        for tid in selected_ids:
            info = target_threads.get(tid, {"title": "닉네임", "name": "기타", "emoji": "📋"})
            cached_entry = roster_cache.get(tid)
            records = cached_entry["records"] if cached_entry else None
            cached_at = cached_entry["updated_at"] if cached_entry else 0

            need_fetch = (records is None) or (force_refresh and (time.time() - cached_at > 30))
            if need_fetch and guild and bot and bot.loop and bot.is_ready():
                try:
                    fut = asyncio.run_coroutine_threadsafe(fetch_fn(bot, guild, tid), bot.loop)
                    fetched, err = fut.result(timeout=12)
                    if fetched is not None:
                        records = fetched
                except Exception as e:
                    print(f"⚠️ 웹 대시보드 스레드({tid}) 명단 로드 오류: {e}")

            records = records or []
            filtered = []
            for r in records:
                disp = r.get("display_name", "")
                contents = r.get("contents", [])
                if query:
                    if query not in disp.lower() and not any(query in c.lower() for c in contents):
                        continue
                m_info = _resolve_member_info(guild, int(r["member_id"])) if guild else {"avatar_url": ""}
                filtered.append({
                    "member_id": str(r["member_id"]),
                    "display_name": disp,
                    "level": r.get("level", 9999),
                    "contents": contents,
                    "avatar_url": m_info.get("avatar_url", ""),
                })

            total_ids = sum(len(r.get("contents", [])) for r in records)
            games_output.append({
                "thread_id": str(tid),
                "name": info.get("name", ""),
                "title": info.get("title", ""),
                "emoji": info.get("emoji", "📋"),
                "total_users": len(records),
                "total_ids": total_ids,
                "matched_users": len(filtered),
                "items": filtered,
            })

        return jsonify({
            "game": game_filter,
            "query": query,
            "games": games_output,
        })

    # =========================
    # 파티 캘린더 API (+ 세션 상세 타임라인 조회)
    # =========================
    def _is_placeholder_title(txt: str) -> bool:
        alnum = re.sub(r'[^0-9a-zA-Z가-힣]', '', (txt or '').strip()).lower()
        if not alnum:
            return True
        if alnum in ("어떤게임하시나요", "파티하자", "게임하자", "상태메시지없음", "설정된상태메시지없음"):
            return True
        if alnum.endswith("님의파티") or alnum.endswith("의파티"):
            return True
        return False

    def _resolve_party_display(ch_name: str, cat_name: str, status_msg: str):
        clean_status = (status_msg or "").strip()
        if _is_placeholder_title(clean_status):
            clean_status = ""

        clean_ch = (ch_name or "").strip()
        if _is_placeholder_title(clean_ch):
            suffix = re.sub(r'^.*?(?:어떤\s*게임\s*하시나요|파티\s*하자|게임\s*하자)\??[\s\|·・:\-/]*', '', clean_ch).strip()
            clean_ch = suffix if (suffix and not _is_placeholder_title(suffix)) else ""

        clean_cat = (cat_name or "").strip()
        if _is_placeholder_title(clean_cat):
            clean_cat = ""

        if clean_status:
            display_title = clean_status
            display_status = ""
        elif clean_ch:
            display_title = clean_ch
            display_status = ""
        elif clean_cat:
            display_title = clean_cat
            display_status = ""
        else:
            display_title = ""
            display_status = ""

        display_cat = clean_cat if (clean_cat and clean_cat != display_title) else ""
        return display_title, display_cat, display_status

    @app.route("/api/calendar", methods=["GET"])
    def api_calendar():
        guild = get_primary_guild()
        now_kst = ctx["get_kst_now"]()
        try:
            year = int(request.args.get("year", now_kst.year))
            month = int(request.args.get("month", now_kst.month))
            if not (1 <= month <= 12):
                raise ValueError
        except Exception:
            year, month = now_kst.year, now_kst.month

        selected_date = request.args.get("date")
        if not selected_date:
            if year == now_kst.year and month == now_kst.month:
                selected_date = now_kst.strftime("%Y-%m-%d")
            else:
                selected_date = f"{year:04d}-{month:02d}-01"

        date_counts = ctx["get_monthly_active_session_dates"](year, month)
        raw_sessions = ctx["get_date_game_sessions"](selected_date)

        sessions_out = []
        for s in raw_sessions:
            if isinstance(s, dict):
                s_id = s.get("session_id")
                ch_name = s.get("channel_name", "")
                cat_name = s.get("category_name", "")
                creator_nick = s.get("creator_nick", "")
                status_msg = s.get("status_message") or ""
                start_t = s.get("start_time") or ""
                end_t = s.get("end_time")
                dur_min = int(s.get("duration_min") or 0)
                p_raw = s.get("participants", "[]")
                is_act = bool(s.get("is_active") == 1)
            else:
                s_id = s[0]
                ch_name = s[1] or ""
                cat_name = s[2] or ""
                creator_nick = s[3] or ""
                status_msg = s[4] or ""
                start_t = s[5] or ""
                end_t = s[6]
                dur_min = int(s[7] or 0)
                p_raw = s[8] or "[]"
                is_act = bool(s[9] == 1)

            participants = [item["name"] for item in _parse_session_participants(p_raw, guild)]
            display_title, display_cat, display_status = _resolve_party_display(ch_name, cat_name, status_msg)

            if is_act and dur_min == 0 and start_t:
                try:
                    st_dt = datetime.datetime.strptime(f"{selected_date} {start_t}", "%Y-%m-%d %H:%M:%S")
                    st_dt = st_dt.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=9)))
                    dur_min = max(0, int((now_kst - st_dt).total_seconds() // 60))
                except Exception:
                    pass

            sessions_out.append({
                "session_id": s_id,
                "channel_name": display_title,
                "raw_channel_name": ch_name,
                "category_name": display_cat,
                "creator_nick": creator_nick,
                "status_message": display_status,
                "start_time": str(start_t)[:5],
                "end_time": str(end_t)[:5] if end_t else "진행 중",
                "duration_min": dur_min,
                "is_active": is_act,
                "participants": participants,
            })

        first_weekday, days_in_month = calendar.monthrange(year, month)
        sunday_first_offset = (first_weekday + 1) % 7

        return jsonify({
            "year": year,
            "month": month,
            "days_in_month": days_in_month,
            "first_weekday_sun0": sunday_first_offset,
            "today_str": now_kst.strftime("%Y-%m-%d"),
            "selected_date": selected_date,
            "date_counts": date_counts,
            "sessions": sessions_out,
        })

    @app.route("/api/calendar/session/<int:session_id>", methods=["GET"])
    def api_calendar_session_detail(session_id: int):
        guild = get_primary_guild()
        now_kst = ctx["get_kst_now"]()
        try:
            conn = ctx["get_db_connection"]()
            cursor = conn.cursor()
            p = db_placeholder()
            cursor.execute(
                f"SELECT session_id, session_date, channel_id, channel_name, category_name, creator_id, creator_nick, status_message, start_time, end_time, duration_min, participants, is_active FROM voice_game_sessions WHERE session_id = {p}",
                (session_id,),
            )
            row = cursor.fetchone()
            if not row:
                cursor.close()
                conn.close()
                return jsonify({"error": "해당 파티 기록을 찾을 수 없습니다."}), 404

            sid, s_date, ch_id, ch_name, cat_name, cr_id, cr_nick, status_msg, start_t, end_t, dur_min, p_raw, is_act_int = row
            is_act = bool(is_act_int == 1)
            dur_min = int(dur_min or 0)
            if is_act and dur_min == 0 and start_t and s_date:
                try:
                    st_dt = datetime.datetime.strptime(f"{s_date} {start_t}", "%Y-%m-%d %H:%M:%S")
                    st_dt = st_dt.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=9)))
                    dur_min = max(0, int((now_kst - st_dt).total_seconds() // 60))
                except Exception:
                    pass

            events = []
            try:
                cursor.execute(
                    f"SELECT event_type, event_time, user_id, user_nick, detail FROM voice_session_events WHERE session_id = {p} ORDER BY id ASC",
                    (session_id,),
                )
                ev_rows = cursor.fetchall()
                for ev_type, ev_time, ev_uid, ev_nick, ev_detail in ev_rows:
                    resolved_nick = ev_nick or ""
                    uid_str = str(ev_uid) if ev_uid else ""
                    if guild and uid_str.isdigit() and int(uid_str) > 0:
                        m = guild.get_member(int(uid_str))
                        if m:
                            resolved_nick = m.display_name
                    events.append({
                        "event_type": ev_type or "",
                        "time": str(ev_time or "")[:8],
                        "user_id": uid_str if (uid_str.isdigit() and int(uid_str) > 0) else "",
                        "user_nick": resolved_nick,
                        "detail": ev_detail or "",
                    })
            except Exception:
                events = []

            cursor.close()
            conn.close()

            display_title, display_cat, display_status = _resolve_party_display(ch_name or "", cat_name or "", status_msg or "")
            participants_parsed = _parse_session_participants(p_raw, guild)
            cr_info = _resolve_member_info(guild, int(cr_id), fallback_nick=cr_nick or "") if (cr_id and str(cr_id).isdigit() and int(cr_id) > 0) else {
                "user_id": "",
                "display_name": cr_nick or "알수없음",
                "avatar_url": "https://cdn.discordapp.com/embed/avatars/0.png",
            }

            close_event = None
            for ev in reversed(events):
                if ev["event_type"] == "CLOSE":
                    close_event = ev
                    break

            close_time = close_event["time"] if close_event else ("" if is_act else str(end_t or ""))
            close_detail = close_event["detail"] if close_event else ("현재 진행 중 (LIVE)" if is_act else f"방 종료 ({dur_min}분 진행)")

            return jsonify({
                "session_id": sid,
                "session_date": s_date or "",
                "title": display_title,
                "raw_channel_name": ch_name or "",
                "category_name": display_cat,
                "status_message": display_status,
                "creator_id": cr_info["user_id"],
                "creator_nick": cr_info["display_name"],
                "creator_avatar": cr_info["avatar_url"],
                "start_time": str(start_t or "")[:8],
                "end_time": "진행 중" if is_act else str(end_t or "")[:8],
                "duration_min": dur_min,
                "is_active": is_act,
                "participants": [{"user_id": x["user_id"], "name": x["name"]} for x in participants_parsed],
                "close_time": close_time,
                "close_detail": close_detail,
                "timeline": events,
                "has_detailed_events": len(events) > 0,
            })
        except Exception as e:
            return jsonify({"error": f"세션 상세 조회 오류: {e}"}), 500

    # =========================
    # 서버 활동 통계 차트 API
    # =========================
    @app.route("/api/analytics", methods=["GET"])
    def api_analytics():
        now_kst = ctx["get_kst_now"]()
        today = now_kst.date()
        start_30 = today - datetime.timedelta(days=29)
        start_30_str = start_30.strftime("%Y-%m-%d")

        daily_hours = {}
        daily_users = {}
        weekday_totals = [0] * 7  # 월(0) ~ 일(6)
        weekday_counts = [0] * 7
        hourly_counts = [0] * 24  # 0~23시

        try:
            conn = ctx["get_db_connection"]()
            cursor = conn.cursor()
            p = db_placeholder()

            # 최근 30일 일별 총 음성 시간 & 참여 유저 수
            cursor.execute(
                f"SELECT use_date, COALESCE(SUM(seconds), 0), COUNT(DISTINCT user_id) FROM voice_usage WHERE use_date >= {p} GROUP BY use_date ORDER BY use_date ASC",
                (start_30_str,),
            )
            for u_date, secs, u_cnt in cursor.fetchall():
                secs_int = int(secs or 0)
                daily_hours[u_date] = round(secs_int / 3600.0, 2)
                daily_users[u_date] = int(u_cnt or 0)
                try:
                    dt = datetime.datetime.strptime(u_date, "%Y-%m-%d").date()
                    wd = dt.weekday()
                    weekday_totals[wd] += secs_int
                    weekday_counts[wd] += 1
                except Exception:
                    pass

            # 시간대별 활동 피크 (최근 30일 voice_activity_logs 입장 시각 + voice_game_sessions 시작 시각)
            cursor.execute(
                f"SELECT event_time FROM voice_activity_logs WHERE event_date >= {p}",
                (start_30_str,),
            )
            log_rows = cursor.fetchall()
            for (ev_t,) in log_rows:
                if ev_t and len(str(ev_t)) >= 2:
                    try:
                        h = int(str(ev_t)[:2])
                        if 0 <= h <= 23:
                            hourly_counts[h] += 1
                    except Exception:
                        pass

            if sum(hourly_counts) == 0:
                cursor.execute(
                    f"SELECT start_time FROM voice_game_sessions WHERE session_date >= {p}",
                    (start_30_str,),
                )
                for (st_t,) in cursor.fetchall():
                    if st_t and len(str(st_t)) >= 2:
                        try:
                            h = int(str(st_t)[:2])
                            if 0 <= h <= 23:
                                hourly_counts[h] += 1
                        except Exception:
                            pass

            cursor.close()
            conn.close()
        except Exception as e:
            print(f"❌ 활동 통계 집계 오류: {e}")

        daily_labels = []
        daily_values = []
        daily_user_values = []
        for i in range(30):
            d = start_30 + datetime.timedelta(days=i)
            ds = d.strftime("%Y-%m-%d")
            daily_labels.append(d.strftime("%m/%d"))
            daily_values.append(daily_hours.get(ds, 0))
            daily_user_values.append(daily_users.get(ds, 0))

        weekday_names = ["월", "화", "수", "목", "금", "토", "일"]
        weekday_avg_hours = [
            round((weekday_totals[i] / weekday_counts[i]) / 3600.0, 1) if weekday_counts[i] > 0 else 0
            for i in range(7)
        ]

        peak_wd_idx = max(range(7), key=lambda i: weekday_avg_hours[i]) if any(weekday_avg_hours) else 5
        peak_hour_idx = max(range(24), key=lambda h: hourly_counts[h]) if any(hourly_counts) else 21
        total_30d_hours = round(sum(daily_values), 1)
        active_days = sum(1 for v in daily_user_values if v > 0)
        avg_daily_users = round(sum(daily_user_values) / active_days, 1) if active_days > 0 else 0

        return jsonify({
            "summary": {
                "total_30d_hours": total_30d_hours,
                "avg_daily_users": avg_daily_users,
                "peak_weekday": f"{weekday_names[peak_wd_idx]}요일",
                "peak_hour": f"{peak_hour_idx:02d}시 ~ {(peak_hour_idx + 1) % 24:02d}시",
            },
            "daily": {
                "labels": daily_labels,
                "hours": daily_values,
                "users": daily_user_values,
            },
            "weekday": {
                "labels": weekday_names,
                "avg_hours": weekday_avg_hours,
            },
            "hourly": {
                "labels": [f"{h:02d}시" for h in range(24)],
                "counts": hourly_counts,
            },
        })

    # =========================
    # 관리자 인증 API
    # =========================
    @app.route("/api/admin/status", methods=["GET"])
    def api_admin_status():
        return jsonify({"authenticated": is_admin_authenticated()})

    @app.route("/api/admin/login", methods=["POST"])
    def api_admin_login():
        data = request.get_json(silent=True) or {}
        pw = str(data.get("password", ""))
        expected = get_admin_password()
        if hmac.compare_digest(pw, expected):
            session["is_admin"] = True
            return jsonify({"authenticated": True})
        return jsonify({"authenticated": False, "error": "비밀번호가 올바르지 않습니다."}), 401

    @app.route("/api/admin/logout", methods=["POST"])
    def api_admin_logout():
        session.pop("is_admin", None)
        return jsonify({"authenticated": False})

    # =========================
    # 관리자: 휴면/미접속 조회 + 원클릭 액션 API
    # =========================
    @app.route("/api/admin/dormant", methods=["GET"])
    def api_admin_dormant():
        if not is_admin_authenticated():
            return jsonify({"error": "관리자 로그인이 필요합니다."}), 401

        guild = get_primary_guild()
        if not guild:
            return jsonify({
                "pending_requests": [],
                "to_dormant": [],
                "current_dormant": [],
                "inactive_14d": [],
            })

        pending_requests = []
        recent_map = ctx["get_recent_voice_seconds_map"](ctx["DORMANT_DAYS_THRESHOLD"])
        try:
            conn = ctx["get_db_connection"]()
            cursor = conn.cursor()
            cursor.execute(
                "SELECT message_id, user_id, reason, created_at FROM dormant_restore_requests WHERE status = 'pending' ORDER BY created_at DESC"
            )
            rows = cursor.fetchall()
            cursor.close()
            conn.close()
            for msg_id, uid, reason, created_at in rows:
                info = _resolve_member_info(guild, int(uid))
                pending_requests.append({
                    "message_id": str(msg_id),
                    "user_id": info["user_id"],
                    "display_name": info["display_name"],
                    "avatar_url": info["avatar_url"],
                    "reason": reason or "",
                    "created_at": created_at or "",
                    "recent_minutes": recent_map.get(int(uid), 0) // 60,
                })
        except Exception as e:
            print(f"❌ 웹 대시보드 승인 대기 목록 조회 오류: {e}")

        grace_map = ctx["get_dormant_grace_map"]()
        saved_roles_map = ctx["get_all_dormant_saved_roles_map"]()
        exempt_ids = ctx["DORMANT_EXEMPT_ROLE_IDS"]
        dormant_extra_id = ctx["DORMANT_EXTRA_ROLE_ID"]
        days_threshold = ctx["DORMANT_DAYS_THRESHOLD"]
        min_seconds = ctx["DORMANT_MIN_SECONDS"]

        today_date = ctx["get_kst_now"]().date()
        kst_tz = datetime.timezone(datetime.timedelta(hours=9))

        to_dormant = []
        current_dormant = []

        for member in list(guild.members):
            if member.bot:
                continue
            recent_sec = recent_map.get(member.id, 0)
            role_ids = {r.id for r in member.roles}
            has_dormant_extra = dormant_extra_id in role_ids
            saved_rids = saved_roles_map.get(member.id, [])
            is_exempt = bool(role_ids & exempt_ids) or any(rid in exempt_ids for rid in saved_rids)

            if has_dormant_extra:
                if not is_exempt and not member.guild_permissions.administrator:
                    current_dormant.append({
                        "user_id": str(member.id),
                        "display_name": member.display_name,
                        "avatar_url": str(member.display_avatar.url),
                        "recent_minutes": recent_sec // 60,
                    })
                continue

            if member.guild_permissions.administrator or is_exempt:
                continue

            if not member.joined_at:
                continue
            join_date = member.joined_at.astimezone(kst_tz).date()
            if (today_date - join_date).days < days_threshold:
                continue

            grace_str = grace_map.get(member.id)
            if grace_str:
                try:
                    grace_date = datetime.datetime.strptime(grace_str, "%Y-%m-%d").date()
                    if (today_date - grace_date).days < days_threshold:
                        continue
                except Exception:
                    pass

            if recent_sec <= min_seconds:
                to_dormant.append({
                    "user_id": str(member.id),
                    "display_name": member.display_name,
                    "avatar_url": str(member.display_avatar.url),
                    "recent_minutes": recent_sec // 60,
                    "joined_date": join_date.strftime("%Y-%m-%d"),
                })

        to_dormant.sort(key=lambda x: (x["recent_minutes"], x["display_name"].lower()))
        current_dormant.sort(key=lambda x: x["display_name"].lower())

        raw_inactive = ctx["get_inactive_members"](guild, days_threshold=14)
        inactive_14d = []
        for item in raw_inactive:
            m = item.get("member")
            inactive_14d.append({
                "user_id": str(item["user_id"]),
                "display_name": item["display_name"],
                "avatar_url": str(m.display_avatar.url) if m else "",
                "inactive_days": item["inactive_days"],
                "last_date_str": item["last_date_str"],
                "has_record": item["has_record"],
            })

        return jsonify({
            "pending_requests": pending_requests,
            "to_dormant": to_dormant,
            "current_dormant": current_dormant,
            "inactive_14d": inactive_14d,
        })

    @app.route("/api/admin/dormant/approve", methods=["POST"])
    def api_admin_approve_dormant():
        if not is_admin_authenticated():
            return jsonify({"error": "관리자 로그인이 필요합니다."}), 401
        data = request.get_json(silent=True) or {}
        try:
            message_id = int(data.get("message_id", 0))
            user_id = int(data.get("user_id", 0))
        except Exception:
            return jsonify({"error": "잘못된 요청 값입니다."}), 400

        guild = get_primary_guild()
        if not guild:
            return jsonify({"error": "서버 정보를 찾을 수 없습니다."}), 503

        async def _do_approve():
            target_member = guild.get_member(user_id)
            if not target_member:
                try:
                    target_member = await guild.fetch_member(user_id)
                except Exception:
                    target_member = None
            if not target_member:
                return False, "해당 유저가 현재 서버에 존재하지 않습니다."

            ok, err = await ctx["restore_dormant_member_by_admin"](target_member, admin_name="웹 관리자")
            if not ok:
                return False, err

            # DB 상태 업데이트
            try:
                conn = ctx["get_db_connection"]()
                cursor = conn.cursor()
                p = db_placeholder()
                if message_id:
                    cursor.execute(f"UPDATE dormant_restore_requests SET status = 'approved' WHERE message_id = {p}", (message_id,))
                else:
                    cursor.execute(f"UPDATE dormant_restore_requests SET status = 'approved' WHERE user_id = {p} AND status = 'pending'", (user_id,))
                conn.commit()
                cursor.close()
                conn.close()
            except Exception as db_e:
                print(f"❌ 웹 승인 DB 업데이트 오류: {db_e}")

            # 2번 관리자 채널 원본 신청서 메시지 상태 업데이트
            if message_id:
                try:
                    ch = guild.get_channel(ctx["DORMANT_REVIEW_CHANNEL_ID"])
                    if ch:
                        msg = await ch.fetch_message(message_id)
                        embed = msg.embeds[0] if msg.embeds else discord.Embed(title="🔓 휴면 해제 신청")
                        embed.title = "✅ 휴면 해제 신청 — 승인 완료 (웹)"
                        embed.color = discord.Color.green()
                        embed.add_field(name="🛡️ 처리 결과", value="승인 완료 (처리: 웹 대시보드 관리자)\n기존 역할 복구 · 30일 유예 적용", inline=False)
                        await msg.edit(embed=embed, view=ctx["DormantReviewView"](disabled=True))
                except Exception as edit_e:
                    print(f"⚠️ 웹 승인 후 디스코드 메시지 수정 스킵: {edit_e}")

            # 유저 DM 알림
            try:
                await target_member.send(
                    f"🎉 **{guild.name}** 서버의 휴면 해제 신청이 승인되었습니다!\n"
                    f"일반 유저 역할로 복구되었습니다. 다시 반갑습니다!"
                )
            except Exception:
                pass
            return True, f"{target_member.display_name} 님의 휴면을 해제했습니다."

        try:
            ok, msg = run_bot_coro(_do_approve())
            if not ok:
                return jsonify({"error": msg}), 400
            return jsonify({"ok": True, "message": msg})
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    @app.route("/api/admin/dormant/reject", methods=["POST"])
    def api_admin_reject_dormant():
        if not is_admin_authenticated():
            return jsonify({"error": "관리자 로그인이 필요합니다."}), 401
        data = request.get_json(silent=True) or {}
        try:
            message_id = int(data.get("message_id", 0))
            user_id = int(data.get("user_id", 0))
        except Exception:
            return jsonify({"error": "잘못된 요청 값입니다."}), 400
        reason_str = (str(data.get("reason") or "").strip()) or "관리자 판단에 의해 거절되었습니다."

        guild = get_primary_guild()
        if not guild:
            return jsonify({"error": "서버 정보를 찾을 수 없습니다."}), 503

        async def _do_reject():
            try:
                conn = ctx["get_db_connection"]()
                cursor = conn.cursor()
                p = db_placeholder()
                if message_id:
                    cursor.execute(f"UPDATE dormant_restore_requests SET status = 'rejected' WHERE message_id = {p}", (message_id,))
                else:
                    cursor.execute(f"UPDATE dormant_restore_requests SET status = 'rejected' WHERE user_id = {p} AND status = 'pending'", (user_id,))
                conn.commit()
                cursor.close()
                conn.close()
            except Exception as db_e:
                print(f"❌ 웹 거절 DB 업데이트 오류: {db_e}")

            if message_id:
                try:
                    ch = guild.get_channel(ctx["DORMANT_REVIEW_CHANNEL_ID"])
                    if ch:
                        msg = await ch.fetch_message(message_id)
                        embed = msg.embeds[0] if msg.embeds else discord.Embed(title="🔓 휴면 해제 신청")
                        embed.title = "❌ 휴면 해제 신청 — 거절됨 (웹)"
                        embed.color = discord.Color.red()
                        embed.add_field(name="🛡️ 처리 결과", value=f"거절 (처리: 웹 대시보드 관리자)\n사유: {reason_str}", inline=False)
                        await msg.edit(embed=embed, view=ctx["DormantReviewView"](disabled=True))
                except Exception as edit_e:
                    print(f"⚠️ 웹 거절 후 디스코드 메시지 수정 스킵: {edit_e}")

            target_member = guild.get_member(user_id)
            if target_member:
                try:
                    await target_member.send(
                        f"❌ **{guild.name}** 서버의 휴면 해제 신청이 거절되었습니다.\n"
                        f"• 사유: {reason_str}\n필요 시 관리자에게 문의해 주세요."
                    )
                except Exception:
                    pass
            return True, "거절 처리되었습니다."

        try:
            ok, msg = run_bot_coro(_do_reject())
            return jsonify({"ok": ok, "message": msg})
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    @app.route("/api/admin/dormant/sync", methods=["POST"])
    def api_admin_sync_dormant():
        if not is_admin_authenticated():
            return jsonify({"error": "관리자 로그인이 필요합니다."}), 401
        guild = get_primary_guild()
        if not guild:
            return jsonify({"error": "서버 정보를 찾을 수 없습니다."}), 503

        async def _do_sync():
            lock = ctx["dormant_sync_lock"]
            if lock.locked():
                return None, "이미 휴면 동기화가 진행 중입니다."
            async with lock:
                res = await ctx["sync_dormant_roles_for_guild"](guild, dry_run=False)
                return res, None

        try:
            res, err = run_bot_coro(_do_sync(), timeout=60)
            if err:
                return jsonify({"error": err}), 409
            return jsonify({
                "ok": True,
                "to_dormant": len(res.get("to_dormant", [])),
                "to_restore": len(res.get("to_restore", [])),
                "errors": res.get("errors", 0),
                "message": f"동기화 완료! (휴면 전환 {len(res.get('to_dormant', []))}명 / 제외역할 해제 {len(res.get('to_restore', []))}명)",
            })
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    @app.route("/api/admin/dormant/restore_user", methods=["POST"])
    def api_admin_restore_single():
        if not is_admin_authenticated():
            return jsonify({"error": "관리자 로그인이 필요합니다."}), 401
        data = request.get_json(silent=True) or {}
        try:
            user_id = int(data.get("user_id", 0))
        except Exception:
            return jsonify({"error": "잘못된 유저 ID입니다."}), 400
        guild = get_primary_guild()
        if not guild:
            return jsonify({"error": "서버 정보를 찾을 수 없습니다."}), 503

        async def _do_one():
            member = guild.get_member(user_id)
            if not member:
                try:
                    member = await guild.fetch_member(user_id)
                except Exception:
                    member = None
            if not member:
                return False, "서버에서 해당 유저를 찾을 수 없습니다."
            ok, err = await ctx["restore_dormant_member_by_admin"](member, admin_name="웹 관리자")
            if not ok:
                return False, err
            try:
                conn = ctx["get_db_connection"]()
                cursor = conn.cursor()
                p = db_placeholder()
                cursor.execute(f"UPDATE dormant_restore_requests SET status = 'approved' WHERE user_id = {p} AND status = 'pending'", (user_id,))
                conn.commit()
                cursor.close()
                conn.close()
            except Exception:
                pass
            return True, f"{member.display_name} 님의 휴면을 해제했습니다. (30일 유예 적용)"

        try:
            ok, msg = run_bot_coro(_do_one())
            if not ok:
                return jsonify({"error": msg}), 400
            return jsonify({"ok": True, "message": msg})
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    # =========================
    # 관리자: 퇴장 유저 기록 조회 API
    # =========================
    @app.route("/api/admin/left_users", methods=["GET"])
    def api_admin_left_users():
        if not is_admin_authenticated():
            return jsonify({"error": "관리자 로그인이 필요합니다."}), 401
        query = (request.args.get("q") or "").strip().lower()
        items = []
        try:
            conn = ctx["get_db_connection"]()
            cursor = conn.cursor()
            cursor.execute("SELECT user_id, last_application, last_messages FROM left_users ORDER BY user_id DESC LIMIT 200")
            rows = cursor.fetchall()
            cursor.close()
            conn.close()
            for uid, app_text, msgs_raw in rows:
                msgs = []
                try:
                    msgs = json.loads(msgs_raw) if msgs_raw else []
                except Exception:
                    msgs = []
                uid_str = str(uid)
                app_str = app_text or ""
                if query:
                    haystack = (uid_str + " " + app_str + " " + " ".join(str(m.get("content", "")) for m in msgs if isinstance(m, dict))).lower()
                    if query not in haystack:
                        continue
                items.append({
                    "user_id": uid_str,
                    "last_application": app_str,
                    "last_messages": msgs,
                })
        except Exception as e:
            print(f"❌ 퇴장 유저 조회 오류: {e}")
        return jsonify({"items": items, "total": len(items)})

    # =========================
    # 관리자: 엑셀(CSV) 원클릭 다운로드 API
    # =========================
    @app.route("/api/admin/export/<kind>", methods=["GET"])
    def api_admin_export(kind: str):
        if not is_admin_authenticated():
            return jsonify({"error": "관리자 로그인이 필요합니다."}), 401
        guild = get_primary_guild()
        now_kst = ctx["get_kst_now"]()
        buf = io.StringIO()
        writer = csv.writer(buf)

        if kind == "monthly":
            m_param = request.args.get("month") or now_kst.strftime("%Y-%m")
            try:
                y, m = [int(x) for x in m_param.split("-", 1)]
            except Exception:
                y, m = now_kst.year, now_kst.month
            m_data = ctx["get_monthly_voice_stats"](y, m)
            writer.writerow(["순위", "유저 ID", "서버 닉네임", "디스코드 아이디", "서버 재직 여부", "이용 시간(분)", "이용 시간"])
            for idx, (uid, secs) in enumerate(m_data.get("rankings", []), start=1):
                info = _resolve_member_info(guild, int(uid))
                writer.writerow([idx, info["user_id"], info["display_name"], info["username"], "재직" if info["in_server"] else "퇴장", int(secs) // 60, _format_duration_hm(secs)])
            filename = f"월간_음성랭킹_{y:04d}-{m:02d}.csv"

        elif kind == "inactive":
            raw_inactive = ctx["get_inactive_members"](guild, days_threshold=14) if guild else []
            writer.writerow(["번호", "유저 ID", "서버 닉네임", "미접속 일수", "기준 구분", "기준 날짜"])
            for idx, item in enumerate(raw_inactive, start=1):
                writer.writerow([idx, str(item["user_id"]), item["display_name"], item["inactive_days"], "마지막 접속" if item["has_record"] else "서버 가입", item["last_date_str"]])
            filename = f"2주이상_미접속자_{now_kst.strftime('%Y-%m-%d')}.csv"

        elif kind == "rosters":
            writer.writerow(["게임", "유저 ID", "서버 닉네임", "등록된 게임 아이디"])
            roster_cache = ctx["WEB_ROSTER_CACHE"]
            for tid, tinfo in ctx["TARGET_ROSTER_THREADS"].items():
                entry = roster_cache.get(tid) or {}
                for r in entry.get("records", []):
                    writer.writerow([tinfo.get("name", ""), str(r.get("member_id", "")), r.get("display_name", ""), " / ".join(r.get("contents", []))])
            filename = f"게임별_닉네임명단_{now_kst.strftime('%Y-%m-%d')}.csv"
        else:
            return jsonify({"error": "지원하지 않는 다운로드 유형입니다."}), 400

        csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
        encoded_fn = quote(filename)
        return Response(
            csv_bytes,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded_fn}"},
        )

    # =========================
    # 명예의 전당 API (역대 TOP 3 · 이달의 MVP · 최강 콤비 TOP 5)
    # =========================
    @app.route("/api/hall_of_fame", methods=["GET"])
    def api_hall_of_fame():
        guild = get_primary_guild()
        now_kst = ctx["get_kst_now"]()

        # 1. 역대 전체 누적 TOP 3 & 2. 이번 달 최다 활동왕 MVP TOP 3
        cum_raw = ctx["get_realtime_cumulative_stats"]()
        m_data = ctx["get_monthly_voice_stats"](now_kst.year, now_kst.month)
        month_raw = m_data.get("rankings", [])[:3]

        missing_uids = []
        for uid, _ in list(cum_raw[:3]) + list(month_raw):
            uid_i = int(uid)
            if not (guild and guild.get_member(uid_i)):
                missing_uids.append(uid_i)
        fallback_nicks = lookup_fallback_nicknames(missing_uids)

        all_time_top = []
        for idx, (uid, secs) in enumerate(cum_raw[:3], start=1):
            uid_i = int(uid)
            info = _resolve_member_info(guild, uid_i, fallback_nick=fallback_nicks.get(uid_i, ""))
            all_time_top.append({
                "rank": idx,
                "user_id": info["user_id"],
                "display_name": info["display_name"],
                "avatar_url": info["avatar_url"],
                "time_text": _format_duration_hm(secs),
                "hours": round(secs / 3600.0, 1),
            })

        month_top = []
        for idx, (uid, secs) in enumerate(month_raw, start=1):
            uid_i = int(uid)
            info = _resolve_member_info(guild, uid_i, fallback_nick=fallback_nicks.get(uid_i, ""))
            month_top.append({
                "rank": idx,
                "user_id": info["user_id"],
                "display_name": info["display_name"],
                "avatar_url": info["avatar_url"],
                "time_text": _format_duration_hm(secs),
            })

        # 3. 최근 90일 최강 단짝 콤비 TOP 5 & 파티 참여왕 TOP 5
        duos = []
        party_kings = []
        try:
            cutoff_90 = (now_kst.date() - datetime.timedelta(days=90)).strftime("%Y-%m-%d")
            conn = ctx["get_db_connection"]()
            cursor = conn.cursor()
            p = db_placeholder()
            cursor.execute(
                f"SELECT participants, duration_min FROM voice_game_sessions WHERE session_date >= {p} AND (is_active = 1 OR duration_min > 5)",
                (cutoff_90,),
            )
            rows = cursor.fetchall()
            cursor.close()
            conn.close()

            pair_stats = {}   # (k1, k2) -> {"a": name1, "b": name2, "a_id": uid1, "b_id": uid2, "count": int, "minutes": int}
            solo_stats = {}   # k -> {"name": name, "user_id": uid, "count": int, "minutes": int}
            for p_raw, dur_min in rows:
                plist = _parse_session_participants(p_raw, guild)
                if not plist:
                    continue
                uniq = {item["key"]: item for item in plist}
                d_min = int(dur_min or 0)
                keys = sorted(uniq.keys())
                for k in keys:
                    item = uniq[k]
                    if k not in solo_stats:
                        solo_stats[k] = {"name": item["name"], "user_id": item["user_id"], "count": 0, "minutes": 0}
                    else:
                        solo_stats[k]["name"] = item["name"]
                        if item["user_id"]:
                            solo_stats[k]["user_id"] = item["user_id"]
                    solo_stats[k]["count"] += 1
                    solo_stats[k]["minutes"] += d_min

                for i in range(len(keys)):
                    for j in range(i + 1, len(keys)):
                        pk = (keys[i], keys[j])
                        item_a = uniq[keys[i]]
                        item_b = uniq[keys[j]]
                        if pk not in pair_stats:
                            pair_stats[pk] = {
                                "a": item_a["name"],
                                "b": item_b["name"],
                                "a_id": item_a["user_id"],
                                "b_id": item_b["user_id"],
                                "count": 0,
                                "minutes": 0,
                            }
                        else:
                            pair_stats[pk]["a"] = item_a["name"]
                            pair_stats[pk]["b"] = item_b["name"]
                        pair_stats[pk]["count"] += 1
                        pair_stats[pk]["minutes"] += d_min

            # 만약 순수 숫자 ID만 남은 참가자가 있다면 DB fallback 닉네임으로 보정
            digit_uids = []
            for v in list(solo_stats.values()):
                if v["name"].isdigit():
                    digit_uids.append(int(v["name"]))
            for v in list(pair_stats.values()):
                if v["a"].isdigit():
                    digit_uids.append(int(v["a"]))
                if v["b"].isdigit():
                    digit_uids.append(int(v["b"]))
            if digit_uids:
                fb_map = lookup_fallback_nicknames(digit_uids)
                for v in solo_stats.values():
                    if v["name"].isdigit() and int(v["name"]) in fb_map:
                        v["name"] = fb_map[int(v["name"])]
                for v in pair_stats.values():
                    if v["a"].isdigit() and int(v["a"]) in fb_map:
                        v["a"] = fb_map[int(v["a"])]
                    if v["b"].isdigit() and int(v["b"]) in fb_map:
                        v["b"] = fb_map[int(v["b"])]

            duos = sorted(pair_stats.values(), key=lambda x: (-x["count"], -x["minutes"]))[:5]
            party_kings = sorted(solo_stats.values(), key=lambda x: (-x["count"], -x["minutes"]))[:5]
        except Exception as e:
            print(f"❌ 명예의 전당 집계 오류: {e}")

        return jsonify({
            "month_label": f"{now_kst.year}년 {now_kst.month}월",
            "all_time_top": all_time_top,
            "month_top": month_top,
            "duos": duos,
            "party_kings": party_kings,
        })

    # =========================
    # 웹 익명 건의함 API (공개 제출 + 디스코드 관리자 알림 + 관리자 조회/처리)
    # =========================
    suggestion_cooldowns = {}

    @app.route("/api/suggestions", methods=["POST"])
    def api_submit_suggestion():
        client_ip = request.headers.get("X-Forwarded-For", request.remote_addr or "unknown").split(",")[0].strip()
        now_ts = time.time()
        last_ts = suggestion_cooldowns.get(client_ip, 0)
        if now_ts - last_ts < 30:
            remain = int(30 - (now_ts - last_ts))
            return jsonify({"error": f"연속 제출 방지를 위해 {remain}초 뒤에 다시 시도해 주세요."}), 429

        data = request.get_json(silent=True) or {}
        category = str(data.get("category") or "💡 건의사항").strip()[:25]
        title = str(data.get("title") or "").strip()[:100]
        content = str(data.get("content") or "").strip()[:1000]
        if not title or not content:
            return jsonify({"error": "제목과 내용을 모두 입력해 주세요."}), 400

        now_str = ctx["get_kst_now"]().strftime("%Y-%m-%d %H:%M")
        try:
            conn = ctx["get_db_connection"]()
            cursor = conn.cursor()
            p = db_placeholder()
            cursor.execute(
                f"INSERT INTO web_suggestions (category, title, content, status, created_at) VALUES ({p}, {p}, {p}, 'unread', {p})",
                (category, title, content, now_str),
            )
            conn.commit()
            cursor.close()
            conn.close()
            suggestion_cooldowns[client_ip] = now_ts
        except Exception as e:
            return jsonify({"error": f"저장 중 오류가 발생했습니다: {e}"}), 500

        # 디스코드 관리자 채널로 익명 알림 전송 (비동기, 실패해도 제출 성공 처리)
        guild = get_primary_guild()
        bot = ctx["bot"]
        if guild and bot and bot.loop and bot.is_ready():
            async def _notify_admin():
                try:
                    ch = guild.get_channel(ctx["DORMANT_REVIEW_CHANNEL_ID"])
                    if ch:
                        embed = discord.Embed(
                            title=f"📩 새 웹 익명 건의 접수 ({category})",
                            description=f"**제목:** {title}\n\n{content}",
                            color=discord.Color.blurple(),
                        )
                        embed.set_footer(text=f"접수 시각: {now_str} • 완전 익명 제출 (웹 관리자 페이지에서도 확인 가능)")
                        await ch.send(embed=embed)
                except Exception as notify_err:
                    print(f"⚠️ 익명 건의 디스코드 알림 오류: {notify_err}")

            asyncio.run_coroutine_threadsafe(_notify_admin(), bot.loop)

        return jsonify({"ok": True, "message": "익명 건의가 정상적으로 접수되었습니다!"})

    @app.route("/api/admin/suggestions", methods=["GET"])
    def api_admin_suggestions():
        if not is_admin_authenticated():
            return jsonify({"error": "관리자 로그인이 필요합니다."}), 401
        items = []
        unread_count = 0
        try:
            conn = ctx["get_db_connection"]()
            cursor = conn.cursor()
            cursor.execute("SELECT id, category, title, content, status, created_at FROM web_suggestions ORDER BY id DESC LIMIT 100")
            rows = cursor.fetchall()
            cursor.close()
            conn.close()
            for r in rows:
                st = r[4] or "unread"
                if st == "unread":
                    unread_count += 1
                items.append({
                    "id": r[0],
                    "category": r[1] or "💡 건의사항",
                    "title": r[2] or "",
                    "content": r[3] or "",
                    "status": st,
                    "created_at": r[5] or "",
                })
        except Exception as e:
            print(f"❌ 건의함 조회 오류: {e}")
        return jsonify({"items": items, "unread_count": unread_count})

    @app.route("/api/admin/suggestions/<int:sug_id>/read", methods=["POST"])
    def api_admin_suggestion_read(sug_id: int):
        if not is_admin_authenticated():
            return jsonify({"error": "관리자 로그인이 필요합니다."}), 401
        try:
            conn = ctx["get_db_connection"]()
            cursor = conn.cursor()
            p = db_placeholder()
            cursor.execute(f"UPDATE web_suggestions SET status = 'read' WHERE id = {p}", (sug_id,))
            conn.commit()
            cursor.close()
            conn.close()
            return jsonify({"ok": True})
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    @app.route("/api/admin/suggestions/<int:sug_id>", methods=["DELETE"])
    def api_admin_suggestion_delete(sug_id: int):
        if not is_admin_authenticated():
            return jsonify({"error": "관리자 로그인이 필요합니다."}), 401
        try:
            conn = ctx["get_db_connection"]()
            cursor = conn.cursor()
            p = db_placeholder()
            cursor.execute(f"DELETE FROM web_suggestions WHERE id = {p}", (sug_id,))
            conn.commit()
            cursor.close()
            conn.close()
            return jsonify({"ok": True})
        except Exception as e:
            return jsonify({"error": str(e)}), 500


DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>호야 봇 • 실시간 서버 대시보드</title>
<link rel="preconnect" href="https://cdn.jsdelivr.net">
<link href="https://cdn.jsdelivr.net/gh/orioncactus/pretendard/dist/web/static/pretendard.css" rel="stylesheet">
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.7/dist/chart.umd.min.js"></script>
<style>
  :root {
    --bg-main: #0b0f19;
    --bg-card: rgba(20, 26, 40, 0.86);
    --bg-card-solid: #141a28;
    --bg-elevated: #1c2438;
    --border: rgba(255, 255, 255, 0.08);
    --border-hover: rgba(124, 140, 255, 0.35);
    --text-main: #f3f6fc;
    --text-sub: #94a3b8;
    --text-muted: #64748b;
    --accent: #5865f2;
    --accent-soft: rgba(88, 101, 242, 0.16);
    --green: #22c55e;
    --orange: #f99e1a;
    --gold: #f2a900;
    --teal: #0ac8b9;
    --red: #ef4444;
    --radius: 16px;
  }

  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: 'Pretendard', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
    background: radial-gradient(circle at 15% 10%, rgba(88, 101, 242, 0.16), transparent 40%),
                radial-gradient(circle at 85% 20%, rgba(10, 200, 185, 0.10), transparent 35%),
                var(--bg-main);
    color: var(--text-main);
    min-height: 100vh;
    line-height: 1.5;
  }

  .container { max-width: 1220px; margin: 0 auto; padding: 20px 18px 70px; }

  /* Header */
  header {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 16px;
    padding: 18px 22px; background: var(--bg-card); border: 1px solid var(--border);
    border-radius: 20px; backdrop-filter: blur(16px); margin-bottom: 16px;
  }
  .brand { display: flex; align-items: center; gap: 14px; }
  .server-icon {
    width: 48px; height: 48px; border-radius: 14px; object-fit: cover;
    background: var(--accent-soft); display: flex; align-items: center; justify-content: center;
    font-size: 22px; border: 1px solid var(--border);
  }
  .brand h1 { font-size: 1.25rem; font-weight: 700; letter-spacing: -0.02em; }
  .brand-sub { display: flex; align-items: center; gap: 8px; font-size: 0.82rem; color: var(--text-sub); margin-top: 2px; }
  .live-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--green); animation: pulse 2s infinite; }
  @keyframes pulse {
    0% { box-shadow: 0 0 0 0 rgba(34, 197, 94, 0.6); }
    70% { box-shadow: 0 0 0 8px rgba(34, 197, 94, 0); }
    100% { box-shadow: 0 0 0 0 rgba(34, 197, 94, 0); }
  }
  .header-actions { display: flex; align-items: center; gap: 10px; }

  /* Notice Banner */
  .notice-stack { display: flex; flex-direction: column; gap: 10px; margin-bottom: 18px; }
  .notice-banner {
    background: linear-gradient(135deg, rgba(88, 101, 242, 0.22), rgba(10, 200, 185, 0.14));
    border: 1px solid rgba(124, 140, 255, 0.32);
    border-radius: 14px;
    padding: 13px 18px;
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px;
  }
  .notice-left { display: flex; flex-direction: column; gap: 3px; }
  .notice-top { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .notice-title { font-weight: 700; font-size: 0.96rem; }
  .notice-content { font-size: 0.85rem; color: #dbeafe; white-space: pre-wrap; }

  /* Buttons */
  .btn {
    border: 1px solid var(--border); background: var(--bg-elevated); color: var(--text-main);
    padding: 8px 14px; border-radius: 10px; font-size: 0.85rem; font-weight: 600;
    cursor: pointer; transition: all 0.16s ease; font-family: inherit; text-decoration: none;
    display: inline-flex; align-items: center; gap: 6px;
  }
  .btn:hover { border-color: var(--border-hover); transform: translateY(-1px); }
  .btn:disabled { opacity: 0.5; cursor: not-allowed; transform: none; }
  .btn-sm { padding: 5px 10px; font-size: 0.78rem; border-radius: 8px; }
  .btn-primary { background: var(--accent); border-color: transparent; color: #fff; }
  .btn-primary:hover { background: #4752c4; }
  .btn-success { background: rgba(34, 197, 94, 0.2); color: #86efac; border-color: rgba(34, 197, 94, 0.4); }
  .btn-danger { background: rgba(239, 68, 68, 0.18); color: #fca5a5; border-color: rgba(239, 68, 68, 0.38); }

  /* Tabs */
  .tabs { display: flex; gap: 8px; overflow-x: auto; padding-bottom: 6px; margin-bottom: 20px; scrollbar-width: none; }
  .tabs::-webkit-scrollbar { display: none; }
  .tab-btn {
    flex: 0 0 auto; padding: 10px 17px; border-radius: 12px; border: 1px solid var(--border);
    background: var(--bg-card); color: var(--text-sub); font-size: 0.9rem; font-weight: 600;
    cursor: pointer; transition: all 0.18s; font-family: inherit;
  }
  .tab-btn:hover { color: var(--text-main); border-color: var(--border-hover); }
  .tab-btn.active { background: var(--accent); color: #fff; border-color: transparent; box-shadow: 0 6px 20px rgba(88, 101, 242, 0.32); }

  .tab-panel { display: none; animation: fadeIn 0.2s ease; }
  .tab-panel.active { display: block; }
  @keyframes fadeIn { from { opacity: 0; transform: translateY(4px); } to { opacity: 1; transform: translateY(0); } }

  /* KPI Grid */
  .kpi-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(215px, 1fr)); gap: 14px; margin-bottom: 20px; }
  .kpi-card { background: var(--bg-card); border: 1px solid var(--border); border-radius: var(--radius); padding: 18px 20px; backdrop-filter: blur(12px); }
  .kpi-label { font-size: 0.84rem; color: var(--text-sub); margin-bottom: 8px; display: flex; align-items: center; gap: 6px; }
  .kpi-value { font-size: 1.7rem; font-weight: 800; letter-spacing: -0.02em; }
  .kpi-sub { font-size: 0.78rem; color: var(--text-muted); margin-top: 4px; }

  .grid-2 { display: grid; grid-template-columns: 1.45fr 1fr; gap: 18px; }
  .grid-2-eq { display: grid; grid-template-columns: 1fr 1fr; gap: 18px; }
  @media (max-width: 860px) { .grid-2, .grid-2-eq { grid-template-columns: 1fr; } }

  .card { background: var(--bg-card); border: 1px solid var(--border); border-radius: var(--radius); padding: 20px; backdrop-filter: blur(12px); }
  .card-header { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 10px; margin-bottom: 16px; }
  .card-title { font-size: 1.04rem; font-weight: 700; display: flex; align-items: center; gap: 8px; }

  .vc-list { display: flex; flex-direction: column; gap: 12px; }
  .vc-item { background: var(--bg-elevated); border: 1px solid var(--border); border-radius: 13px; padding: 14px 16px; }
  .vc-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 10px; }
  .vc-name { font-weight: 700; font-size: 0.96rem; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }

  .badge {
    display: inline-flex; align-items: center; gap: 4px; padding: 2px 9px; border-radius: 999px;
    font-size: 0.74rem; font-weight: 700; background: rgba(255, 255, 255, 0.08); color: var(--text-sub);
  }
  .badge-green { background: rgba(34, 197, 94, 0.16); color: #86efac; }
  .badge-orange { background: rgba(249, 158, 26, 0.16); color: #fdba74; }
  .badge-red { background: rgba(239, 68, 68, 0.16); color: #fca5a5; }
  .badge-blue { background: rgba(88, 101, 242, 0.22); color: #a5b4fc; }
  .badge-teal { background: rgba(10, 200, 185, 0.18); color: #5eead4; }

  .vc-members { display: flex; flex-wrap: wrap; gap: 8px; }
  .member-pill {
    display: inline-flex; align-items: center; gap: 8px; background: rgba(11, 15, 25, 0.65);
    border: 1px solid var(--border); padding: 5px 10px 5px 6px; border-radius: 999px;
    font-size: 0.84rem; cursor: pointer; transition: border-color 0.15s;
  }
  .member-pill:hover { border-color: var(--accent); }
  .clickable-user { cursor: pointer; transition: color 0.15s; }
  .clickable-user:hover { color: #a5b4fc; }

  .avatar { width: 24px; height: 24px; border-radius: 50%; object-fit: cover; background: #222; }
  .avatar-md { width: 32px; height: 32px; border-radius: 50%; object-fit: cover; }
  .avatar-lg { width: 58px; height: 58px; border-radius: 16px; object-fit: cover; border: 2px solid var(--accent); }

  .controls { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-bottom: 16px; }
  .input, .select, .textarea {
    background: var(--bg-elevated); border: 1px solid var(--border); color: var(--text-main);
    padding: 9px 13px; border-radius: 10px; font-size: 0.88rem; font-family: inherit; outline: none;
  }
  .input:focus, .select:focus, .textarea:focus { border-color: var(--accent); }
  .input-search { min-width: 220px; flex: 1; max-width: 360px; }

  .chip-group { display: flex; flex-wrap: wrap; gap: 6px; }
  .chip {
    padding: 7px 13px; border-radius: 999px; border: 1px solid var(--border);
    background: var(--bg-elevated); color: var(--text-sub); font-size: 0.83rem; font-weight: 600;
    cursor: pointer; font-family: inherit; transition: all 0.15s;
  }
  .chip.active { background: var(--accent); color: #fff; border-color: transparent; }

  .rank-list { display: flex; flex-direction: column; gap: 8px; }
  .rank-row {
    display: grid; grid-template-columns: 44px 1fr auto; align-items: center; gap: 12px;
    padding: 11px 14px; background: var(--bg-elevated); border: 1px solid var(--border);
    border-radius: 12px; transition: border-color 0.15s;
  }
  .rank-row:hover { border-color: var(--border-hover); }
  .rank-num { font-weight: 800; font-size: 0.95rem; text-align: center; color: var(--text-sub); }
  .rank-user { display: flex; align-items: center; gap: 10px; min-width: 0; cursor: pointer; }
  .rank-name { font-weight: 600; font-size: 0.93rem; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .bar-wrap { width: 100%; height: 6px; background: rgba(255,255,255,0.06); border-radius: 999px; margin-top: 5px; overflow: hidden; }
  .bar-fill { height: 100%; border-radius: 999px; background: linear-gradient(90deg, #5865f2, #0ac8b9); }
  .rank-time { font-weight: 700; font-size: 0.9rem; color: #c7d2fe; white-space: nowrap; }

  .roster-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(290px, 1fr)); gap: 12px; }
  .roster-card { background: var(--bg-elevated); border: 1px solid var(--border); border-radius: 13px; padding: 14px; transition: border-color 0.15s; }
  .roster-card:hover { border-color: var(--border-hover); }
  .roster-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 10px; }
  .roster-user { display: flex; align-items: center; gap: 9px; font-weight: 700; font-size: 0.93rem; cursor: pointer; }
  .id-chips { display: flex; flex-wrap: wrap; gap: 6px; }
  .id-chip {
    background: rgba(11, 15, 25, 0.75); border: 1px solid rgba(255, 255, 255, 0.1);
    color: #e2e8f0; padding: 4px 10px; border-radius: 8px; font-size: 0.82rem;
    font-family: ui-monospace, SFMono-Regular, Consolas, monospace; cursor: pointer; transition: all 0.15s;
  }
  .id-chip:hover { border-color: var(--teal); color: #5eead4; }

  /* Calendar */
  .cal-layout { display: grid; grid-template-columns: 1.05fr 1fr; gap: 18px; }
  @media (max-width: 860px) { .cal-layout { grid-template-columns: 1fr; } }
  .cal-grid { display: grid; grid-template-columns: repeat(7, 1fr); gap: 6px; }
  .cal-dow { text-align: center; font-size: 0.78rem; color: var(--text-muted); padding-bottom: 6px; font-weight: 700; }
  .cal-cell {
    aspect-ratio: 1 / 0.88; background: var(--bg-elevated); border: 1px solid var(--border);
    border-radius: 10px; padding: 6px; display: flex; flex-direction: column; justify-content: space-between;
    cursor: pointer; transition: all 0.15s;
  }
  .cal-cell:hover { border-color: var(--border-hover); }
  .cal-cell.empty { background: transparent; border-color: transparent; cursor: default; }
  .cal-cell.selected { border-color: var(--accent); background: rgba(88, 101, 242, 0.22); }
  .cal-cell.today .cal-day { color: #93c5fd; font-weight: 800; }
  .cal-day { font-size: 0.84rem; font-weight: 600; }
  .cal-count { align-self: flex-end; font-size: 0.7rem; padding: 1px 6px; border-radius: 999px; background: rgba(10, 200, 185, 0.22); color: #5eead4; font-weight: 700; }

  .session-card { background: var(--bg-elevated); border: 1px solid var(--border); border-radius: 12px; padding: 14px; margin-bottom: 10px; }

  /* Chart containers */
  .chart-box { position: relative; height: 280px; width: 100%; }

  /* Admin */
  .login-box {
    max-width: 400px; margin: 40px auto; text-align: center; padding: 32px 26px;
    background: var(--bg-card); border: 1px solid var(--border); border-radius: 20px;
  }
  .login-box h2 { font-size: 1.25rem; margin-bottom: 8px; }
  .login-box p { font-size: 0.88rem; color: var(--text-sub); margin-bottom: 20px; }
  .login-form { display: flex; flex-direction: column; gap: 10px; }
  .error-text { color: #fca5a5; font-size: 0.84rem; min-height: 20px; }

  .admin-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(350px, 1fr)); gap: 16px; margin-bottom: 18px; }
  .mini-row {
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    padding: 10px 12px; background: var(--bg-elevated); border: 1px solid var(--border);
    border-radius: 10px; margin-bottom: 8px;
  }
  .empty-state { text-align: center; padding: 28px 12px; color: var(--text-muted); font-size: 0.9rem; }

  /* Profile Modal */
  .modal-backdrop {
    position: fixed; inset: 0; background: rgba(4, 7, 15, 0.74); backdrop-filter: blur(6px);
    display: none; align-items: center; justify-content: center; padding: 18px; z-index: 1000;
  }
  .modal-backdrop.open { display: flex; }
  .modal-card {
    width: 100%; max-width: 520px; max-height: 86vh; overflow-y: auto;
    background: #141b2d; border: 1px solid rgba(124, 140, 255, 0.35);
    border-radius: 20px; padding: 24px; box-shadow: 0 24px 60px rgba(0, 0, 0, 0.55);
  }
  .modal-top { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 18px; }
  .profile-stat-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 10px; margin-bottom: 16px; }
  .profile-stat { background: var(--bg-elevated); border: 1px solid var(--border); border-radius: 12px; padding: 12px; }
  .profile-stat .lbl { font-size: 0.76rem; color: var(--text-sub); }
  .profile-stat .val { font-size: 1.05rem; font-weight: 800; margin-top: 3px; }

  /* Hall of Fame Podium & Guide */
  .podium {
    display: grid; grid-template-columns: 1fr 1.12fr 1fr; gap: 14px; align-items: end; margin-bottom: 22px;
  }
  @media (max-width: 720px) { .podium { grid-template-columns: 1fr; align-items: stretch; } }
  .podium-card {
    background: var(--bg-card); border: 1px solid var(--border); border-radius: 18px;
    padding: 22px 16px; text-align: center; cursor: pointer; transition: transform 0.18s, border-color 0.18s;
  }
  .podium-card:hover { transform: translateY(-4px); border-color: var(--border-hover); }
  .podium-1 {
    background: linear-gradient(180deg, rgba(242, 169, 0, 0.20), rgba(20, 26, 40, 0.92));
    border-color: rgba(242, 169, 0, 0.45); padding-top: 28px; padding-bottom: 28px;
  }
  .podium-2 { background: linear-gradient(180deg, rgba(148, 163, 184, 0.16), rgba(20, 26, 40, 0.90)); border-color: rgba(148, 163, 184, 0.35); }
  .podium-3 { background: linear-gradient(180deg, rgba(217, 119, 6, 0.16), rgba(20, 26, 40, 0.90)); border-color: rgba(217, 119, 6, 0.35); }
  .podium-avatar { width: 64px; height: 64px; border-radius: 50%; object-fit: cover; margin: 8px auto 10px; display: block; border: 2px solid rgba(255,255,255,0.2); }
  .podium-1 .podium-avatar { width: 78px; height: 78px; border-color: #f2a900; box-shadow: 0 0 24px rgba(242, 169, 0, 0.35); }

  .guide-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 14px; margin-bottom: 20px; }
  .guide-item { background: var(--bg-elevated); border: 1px solid var(--border); border-radius: 14px; padding: 16px; }
  .guide-item h4 { font-size: 0.96rem; margin-bottom: 8px; display: flex; align-items: center; gap: 6px; }
  .guide-item ul { list-style: none; font-size: 0.85rem; color: var(--text-sub); display: flex; flex-direction: column; gap: 6px; }
  .guide-item li strong { color: var(--text-main); }
  code.cmd { background: rgba(88, 101, 242, 0.2); color: #c7d2fe; padding: 2px 6px; border-radius: 6px; font-size: 0.8rem; }

  /* Clickable Session Card & Detail Timeline */
  .session-card.clickable { cursor: pointer; transition: transform 0.16s, border-color 0.16s, background 0.16s; }
  .session-card.clickable:hover { border-color: rgba(124, 140, 255, 0.55); background: rgba(88, 101, 242, 0.08); transform: translateY(-2px); }
  .timeline-list { display: flex; flex-direction: column; gap: 0; position: relative; padding-left: 20px; margin-top: 6px; }
  .timeline-list::before { content: ''; position: absolute; left: 7px; top: 8px; bottom: 8px; width: 2px; background: rgba(255,255,255,0.12); }
  .timeline-item { position: relative; padding: 8px 0 10px 10px; display: flex; align-items: flex-start; gap: 10px; font-size: 0.85rem; }
  .timeline-dot { position: absolute; left: -17px; top: 13px; width: 10px; height: 10px; border-radius: 50%; border: 2px solid #141b2d; }
  .timeline-dot.ev-create { background: #f2a900; }
  .timeline-dot.ev-join { background: #23a559; }
  .timeline-dot.ev-leave { background: #da373c; }
  .timeline-dot.ev-title { background: #5865f2; }
  .timeline-dot.ev-close { background: #94a3b8; }
  .timeline-time { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.78rem; color: #94a3b8; min-width: 62px; padding-top: 1px; }
  .timeline-body { flex: 1; line-height: 1.45; }

  .toast {
    position: fixed; bottom: 24px; right: 24px; background: #1e293b; color: #fff;
    border: 1px solid rgba(10, 200, 185, 0.45); padding: 10px 16px; border-radius: 12px;
    font-size: 0.86rem; font-weight: 600; box-shadow: 0 10px 30px rgba(0, 0, 0, 0.45);
    opacity: 0; transform: translateY(10px); transition: all 0.2s; pointer-events: none; z-index: 1100;
  }
  .toast.show { opacity: 1; transform: translateY(0); }
</style>
</head>
<body>
<div class="container">
  <header>
    <div class="brand">
      <div id="serverIconWrap" class="server-icon">🎮</div>
      <div>
        <h1 id="serverName">호야 봇 대시보드</h1>
        <div class="brand-sub">
          <span class="live-dot"></span>
          <span>실시간 동기화</span>
          <span>•</span>
          <span id="updatedAt">불러오는 중...</span>
        </div>
      </div>
    </div>
    <div class="header-actions">
      <button class="btn" onclick="refreshCurrentTab()">🔄 새로고침</button>
    </div>
  </header>

  <!-- 상단 공지 / 내전 일정 배너 -->
  <div id="noticeStack" class="notice-stack"></div>

  <nav class="tabs">
    <button class="tab-btn active" data-tab="overview">🏠 실시간 현황</button>
    <button class="tab-btn" data-tab="rankings">🏆 음성 랭킹</button>
    <button class="tab-btn" data-tab="hof">👑 명예의 전당</button>
    <button class="tab-btn" data-tab="rosters">🎮 게임 닉네임</button>
    <button class="tab-btn" data-tab="calendar">📅 파티 캘린더</button>
    <button class="tab-btn" data-tab="analytics">📈 활동 통계</button>
    <button class="tab-btn" data-tab="guide">📖 가이드 · 건의함</button>
    <button class="tab-btn" data-tab="admin" id="adminTabBtn">🔒 관리자 페이지</button>
  </nav>

  <!-- 1. 실시간 현황 -->
  <section id="tab-overview" class="tab-panel active">
    <div class="kpi-grid">
      <div class="kpi-card">
        <div class="kpi-label">👥 전체 멤버</div>
        <div class="kpi-value" id="kpiTotalMembers">-</div>
        <div class="kpi-sub">봇 제외 서버 멤버</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">🎙️ 현재 음성방 접속</div>
        <div class="kpi-value" id="kpiVoiceActive" style="color:#86efac;">-</div>
        <div class="kpi-sub" id="kpiActiveChannels">활성 채널 -개</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">⏱️ 오늘 총 음성 활동</div>
        <div class="kpi-value" id="kpiTodayTime" style="color:#a5b4fc;">-</div>
        <div class="kpi-sub">오전 6시 기준 일일 누적</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">💤 현재 휴면 인원</div>
        <div class="kpi-value" id="kpiDormantCount" style="color:#fdba74;">-</div>
        <div class="kpi-sub">휴면 전용 역할 보유</div>
      </div>
    </div>

    <div class="grid-2">
      <div class="card">
        <div class="card-header">
          <div class="card-title">🔊 실시간 음성 채널 현황</div>
          <span class="badge badge-green">유저 클릭 시 프로필 보기</span>
        </div>
        <div id="voiceChannelList" class="vc-list"><div class="empty-state">불러오는 중...</div></div>
      </div>

      <div class="card">
        <div class="card-header"><div class="card-title">🔥 오늘의 음성 TOP 5</div></div>
        <div id="todayTopList" class="rank-list"><div class="empty-state">불러오는 중...</div></div>
      </div>
    </div>
  </section>

  <!-- 2. 음성 랭킹 -->
  <section id="tab-rankings" class="tab-panel">
    <div class="card">
      <div class="card-header">
        <div class="card-title">🏆 음성 채널 이용 시간 랭킹</div>
        <span id="rankingSummary" class="badge badge-blue">-</span>
      </div>
      <div class="controls">
        <div class="chip-group">
          <button class="chip active" data-rank-mode="today">오늘</button>
          <button class="chip" data-rank-mode="month">월간</button>
          <button class="chip" data-rank-mode="all">전체 누적</button>
        </div>
        <select id="monthSelect" class="select" style="display:none;"></select>
        <input id="rankSearch" class="input input-search" type="text" placeholder="🔍 닉네임 검색 (클릭 시 프로필)">
      </div>
      <div id="rankingList" class="rank-list"><div class="empty-state">불러오는 중...</div></div>
    </div>
  </section>

  <!-- 2-2. 명예의 전당 -->
  <section id="tab-hof" class="tab-panel">
    <div style="margin-bottom:14px; display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:8px;">
      <h2 style="font-size:1.15rem;">👑 역대 전체 누적 음성 TOP 3</h2>
      <span class="badge badge-orange">유저 클릭 시 통합 프로필 확인</span>
    </div>
    <div id="hofPodium" class="podium">
      <div class="empty-state" style="grid-column:1/-1;">불러오는 중...</div>
    </div>

    <div class="grid-2-eq" style="margin-bottom:18px;">
      <div class="card">
        <div class="card-header">
          <div class="card-title">🔥 이달의 활동왕 MVP</div>
          <span id="hofMonthLabel" class="badge badge-blue">-</span>
        </div>
        <div id="hofMonthList" class="rank-list"><div class="empty-state">불러오는 중...</div></div>
      </div>

      <div class="card">
        <div class="card-header">
          <div class="card-title">🤝 서버 최강 단짝 콤비 TOP 5</div>
          <span class="badge badge-teal">최근 90일 파티 기준</span>
        </div>
        <div id="hofDuoList" class="rank-list"><div class="empty-state">불러오는 중...</div></div>
      </div>
    </div>

    <div class="card">
      <div class="card-header">
        <div class="card-title">🎮 최근 90일 최다 파티 참여왕 TOP 5</div>
      </div>
      <div id="hofPartyKings" class="rank-list"><div class="empty-state">불러오는 중...</div></div>
    </div>
  </section>

  <!-- 3. 게임 닉네임 -->
  <section id="tab-rosters" class="tab-panel">
    <div class="card">
      <div class="card-header">
        <div class="card-title">🎮 게임별 닉네임 명단</div>
        <button class="btn" onclick="loadRosters(true)">⚡ 스레드 최신 동기화</button>
      </div>
      <div class="controls">
        <div class="chip-group">
          <button class="chip active" data-game="all">전체</button>
          <button class="chip" data-game="ow">🎯 오버워치</button>
          <button class="chip" data-game="pubg">🍳 배그</button>
          <button class="chip" data-game="lol">⚔️ 롤</button>
        </div>
        <input id="rosterSearch" class="input input-search" type="text" placeholder="🔍 서버 닉네임 또는 게임 아이디 검색 (아이디 클릭 시 복사)">
      </div>
      <div id="rosterContainer"><div class="empty-state">불러오는 중...</div></div>
    </div>
  </section>

  <!-- 4. 파티 캘린더 -->
  <section id="tab-calendar" class="tab-panel">
    <div class="cal-layout">
      <div class="card">
        <div class="card-header">
          <button class="btn" onclick="changeCalMonth(-1)">◀ 이전 달</button>
          <div class="card-title" id="calTitle">2026년 12월</div>
          <button class="btn" onclick="changeCalMonth(1)">다음 달 ▶</button>
        </div>
        <div class="cal-grid" style="margin-bottom:6px;">
          <div class="cal-dow" style="color:#f87171;">일</div>
          <div class="cal-dow">월</div>
          <div class="cal-dow">화</div>
          <div class="cal-dow">수</div>
          <div class="cal-dow">목</div>
          <div class="cal-dow">금</div>
          <div class="cal-dow" style="color:#60a5fa;">토</div>
        </div>
        <div id="calGrid" class="cal-grid"></div>
      </div>

      <div class="card">
        <div class="card-header"><div class="card-title" id="calSelectedTitle">📅 선택 날짜 파티 기록</div></div>
        <div id="calSessions"><div class="empty-state">날짜를 선택하세요.</div></div>
      </div>
    </div>
  </section>

  <!-- 5. 활동 통계 차트 -->
  <section id="tab-analytics" class="tab-panel">
    <div class="kpi-grid">
      <div class="kpi-card">
        <div class="kpi-label">🕒 최근 30일 총 활동</div>
        <div class="kpi-value" id="anTotal30d" style="color:#a5b4fc;">-</div>
        <div class="kpi-sub">서버 전체 누적 음성 시간</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">👥 일평균 참여 유저</div>
        <div class="kpi-value" id="anAvgUsers" style="color:#86efac;">-</div>
        <div class="kpi-sub">활동 기록일 기준 평균</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">📅 최고 피크 요일</div>
        <div class="kpi-value" id="anPeakDay" style="color:#fdba74;">-</div>
        <div class="kpi-sub">요일별 평균 음성 시간 1위</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">🔥 황금 시간대</div>
        <div class="kpi-value" id="anPeakHour" style="color:#5eead4;">-</div>
        <div class="kpi-sub">입장·파티 활동 최다 시간대</div>
      </div>
    </div>

    <div class="card" style="margin-bottom:18px;">
      <div class="card-header"><div class="card-title">📈 최근 30일 일별 총 음성 활동 추이 (시간)</div></div>
      <div class="chart-box"><canvas id="chartDaily"></canvas></div>
    </div>

    <div class="grid-2-eq">
      <div class="card">
        <div class="card-header"><div class="card-title">📊 요일별 평균 음성 활동 (시간)</div></div>
        <div class="chart-box"><canvas id="chartWeekday"></canvas></div>
      </div>
      <div class="card">
        <div class="card-header"><div class="card-title">⏰ 시간대별 서버 활동 분포 (0~23시)</div></div>
        <div class="chart-box"><canvas id="chartHourly"></canvas></div>
      </div>
    </div>
  </section>

  <!-- 5-2. 서버 가이드 · 익명 건의함 -->
  <section id="tab-guide" class="tab-panel">
    <div class="card" style="margin-bottom:18px;">
      <div class="card-header">
        <div class="card-title">📖 서버 이용 가이드 & 규칙</div>
        <span class="badge badge-blue">신규·기존 멤버 필독</span>
      </div>
      <div class="guide-grid">
        <div class="guide-item">
          <h4>📝 1. 서버 가입 & 자기소개</h4>
          <ul>
            <li>• 자기소개 채널의 <strong>[📝 자기소개 작성하기]</strong> 버튼을 눌러 양식을 제출해 주세요.</li>
            <li>• 작성 항목: <strong>닉네임/나이 · 주로하는 게임 · 플레이 시간대 · 소개글</strong></li>
            <li>• 제출 완료 시 서버 닉네임이 자동 변경되고 일반 멤버 역할이 부여됩니다.</li>
            <li>• <strong>오픈채팅과 디스코드는 필수 참여</strong>입니다!</li>
          </ul>
        </div>
        <div class="guide-item">
          <h4>💤 2. 음성 활동 & 휴면 기준</h4>
          <ul>
            <li>• <strong>휴면 전환 조건:</strong> 가입 30일 이상 & 최근 30일 누적 음성 <strong>1시간 이하</strong></li>
            <li>• 5분만 들어갔다 나가는 짧은 접속은 활동으로 인정되지 않습니다.</li>
            <li>• 채널 이름에 <strong>「각할모」</strong>가 포함된 음성방은 활동 집계에서 제외됩니다.</li>
            <li>• 휴면 전환 시 휴면 전용 채널에서 <strong>[🔓 휴면 해제 신청하기]</strong>로 관리자에게 복귀 신청할 수 있습니다.</li>
          </ul>
        </div>
        <div class="guide-item">
          <h4>🤖 3. 호야 봇 주요 기능 · 명령어</h4>
          <ul>
            <li>• <strong>관전/대기 버튼:</strong> 닉네임 앞 <code class="cmd">[관전]</code> / <code class="cmd">[대기]</code> 전환 (관전 역할 자동 연동)</li>
            <li>• <strong>게임 닉네임 조회:</strong> <code class="cmd">/스레드명단</code> <code class="cmd">!옵치명단</code> <code class="cmd">!배그명단</code> <code class="cmd">!롤명단</code></li>
            <li>• <strong>내전 팀 나누기:</strong> <code class="cmd">/팀나누기</code> (대기방 인원 자동 팀 배정)</li>
            <li>• <strong>활동 기록 조회:</strong> <code class="cmd">/음성캘린더</code> <code class="cmd">/월간기록</code></li>
          </ul>
        </div>
        <div class="guide-item">
          <h4>⚖️ 4. 서버 매너 규칙</h4>
          <ul>
            <li>• 서로 예의를 지키며 즐겁게 게임하는 친목 공간입니다.</li>
            <li>• 과도한 욕설, 비하, 분쟁 유발, 타인 배려 없는 행동은 제재 대상입니다.</li>
            <li>• 내전 및 파티 참가 약속 후 무단 노쇼/트롤링은 삼가 주세요.</li>
            <li>• 불편사항이나 건의는 아래 <strong>익명 건의함</strong>으로 편하게 남겨주세요.</li>
          </ul>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-header">
        <div class="card-title">📩 익명 건의함 · 불편 신고</div>
        <span class="badge badge-green">🔒 완전 익명 보장</span>
      </div>
      <p style="font-size:0.86rem; color:var(--text-sub); margin-bottom:14px;">
        서버 개선 아이디어, 이벤트 제안, 불편사항이나 신고를 익명으로 남기실 수 있습니다. 제출된 내용은 운영진에게만 안전하게 전달됩니다.
      </p>
      <form onsubmit="submitSuggestion(event)" style="display:flex; flex-direction:column; gap:10px;">
        <div style="display:flex; flex-wrap:wrap; gap:10px;">
          <select id="sugCategory" class="select" style="min-width:170px;">
            <option value="💡 기능/이벤트 건의">💡 기능/이벤트 건의</option>
            <option value="⚠️ 불편/버그 신고">⚠️ 불편/버그 신고</option>
            <option value="💬 익명 한마디">💬 익명 한마디</option>
          </select>
          <input id="sugTitle" class="input" style="flex:1; min-width:220px;" type="text" placeholder="제목을 입력해 주세요" maxlength="100" required>
        </div>
        <textarea id="sugContent" class="textarea" rows="4" placeholder="건의하실 내용이나 신고 내용을 자유롭게 작성해 주세요 (최대 1000자)" maxlength="1000" required></textarea>
        <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px;">
          <span style="font-size:0.78rem; color:var(--text-muted);">작성자 계정 정보는 일절 저장되지 않습니다.</span>
          <button id="btnSubmitSug" class="btn btn-primary" type="submit">📨 익명으로 제출하기</button>
        </div>
      </form>
    </div>
  </section>

  <!-- 6. 관리자 페이지 (비밀번호 잠금) -->
  <section id="tab-admin" class="tab-panel">
    <div id="adminLoginBox" class="login-box">
      <div style="font-size:2.2rem; margin-bottom:10px;">🔐</div>
      <h2>관리자 전용 구역</h2>
      <p>휴면 승인·동기화, 퇴장 기록, 엑셀 다운로드 및 공지 관리는 관리자 로그인 후 이용할 수 있습니다.</p>
      <form class="login-form" onsubmit="submitAdminLogin(event)">
        <input id="adminPasswordInput" class="input" type="password" placeholder="관리자 비밀번호 입력" required>
        <button class="btn btn-primary" type="submit">로그인</button>
        <div id="adminLoginError" class="error-text"></div>
      </form>
    </div>

    <div id="adminContent" style="display:none;">
      <!-- 관리자 컨트롤 바 -->
      <div class="card" style="margin-bottom:16px;">
        <div class="card-header" style="margin-bottom:12px;">
          <div class="card-title">🛡️ 관리자 통합 컨트롤</div>
          <div style="display:flex; gap:8px; flex-wrap:wrap; align-items:center;">
            <button id="btnSyncDormant" class="btn btn-primary" onclick="triggerDormantSync()">🔄 지금 휴면 동기화</button>
            <button class="btn btn-danger" onclick="logoutAdmin()">🔒 로그아웃</button>
          </div>
        </div>
        <div style="display:flex; flex-wrap:wrap; gap:8px; align-items:center;">
          <span style="font-size:0.83rem; color:var(--text-sub); font-weight:600;">📥 엑셀(CSV) 다운로드:</span>
          <a class="btn btn-sm" href="/api/admin/export/monthly">월간 음성 랭킹</a>
          <a class="btn btn-sm" href="/api/admin/export/inactive">2주+ 미접속자 명단</a>
          <a class="btn btn-sm" href="/api/admin/export/rosters">게임별 닉네임 전체</a>
        </div>
      </div>

      <!-- 공지 / 내전 일정 등록 -->
      <div class="card" style="margin-bottom:18px;">
        <div class="card-header"><div class="card-title">📢 홈페이지 상단 공지 · 내전 일정 관리</div></div>
        <form onsubmit="createNotice(event)" style="display:grid; grid-template-columns:130px 1fr 200px; gap:10px; margin-bottom:10px;">
          <select id="noticeTag" class="select">
            <option value="📢 공지">📢 공지</option>
            <option value="⚔️ 내전">⚔️ 내전</option>
            <option value="🎉 이벤트">🎉 이벤트</option>
            <option value="📌 안내">📌 안내</option>
          </select>
          <input id="noticeTitle" class="input" type="text" placeholder="공지 또는 내전 제목 (예: 토요일 롤 10인 내전 모집!)" required>
          <input id="noticeTime" class="input" type="text" placeholder="일시 (선택: 토요일 밤 9시)">
        </form>
        <div style="display:flex; gap:10px; margin-bottom:14px;">
          <input id="noticeContent" class="input" style="flex:1;" type="text" placeholder="상세 내용 (선택)">
          <button class="btn btn-primary" onclick="createNotice(event)">➕ 공지 등록</button>
        </div>
        <div id="adminNoticeList"></div>
      </div>

      <div class="kpi-grid">
        <div class="kpi-card"><div class="kpi-label">📩 휴면 해제 신청 대기</div><div class="kpi-value" id="admPendingCnt" style="color:#93c5fd;">-</div></div>
        <div class="kpi-card"><div class="kpi-label">⬇️ 휴면 전환 예정</div><div class="kpi-value" id="admToDormantCnt" style="color:#fdba74;">-</div></div>
        <div class="kpi-card"><div class="kpi-label">💤 현재 휴면 인원</div><div class="kpi-value" id="admCurDormantCnt" style="color:#cbd5e1;">-</div></div>
        <div class="kpi-card"><div class="kpi-label">🚨 2주(14일)+ 미접속</div><div class="kpi-value" id="admInactiveCnt" style="color:#fca5a5;">-</div></div>
      </div>

      <div class="admin-grid">
        <div class="card">
          <div class="card-header"><div class="card-title">📩 휴면 해제 신청 대기 (웹 즉시 승인/거절)</div></div>
          <div id="admPendingList"><div class="empty-state">불러오는 중...</div></div>
        </div>
        <div class="card">
          <div class="card-header"><div class="card-title">⬇️ 휴면 전환 예정 (30일 1시간 이하)</div></div>
          <div id="admToDormantList"><div class="empty-state">불러오는 중...</div></div>
        </div>
        <div class="card">
          <div class="card-header"><div class="card-title">💤 현재 휴면 상태 유저</div></div>
          <div id="admCurDormantList"><div class="empty-state">불러오는 중...</div></div>
        </div>
        <div class="card">
          <div class="card-header">
            <div class="card-title">🚨 2주(14일)+ 미접속자</div>
            <input id="inactiveSearch" class="input" style="padding:6px 10px; font-size:0.8rem;" placeholder="🔍 닉네임 필터">
          </div>
          <div id="admInactiveList"><div class="empty-state">불러오는 중...</div></div>
        </div>
      </div>

      <!-- 익명 건의함 접수 목록 -->
      <div class="card" style="margin-bottom:18px;">
        <div class="card-header">
          <div class="card-title">📩 접수된 익명 건의함</div>
          <span id="admSugBadge" class="badge badge-blue">미확인 0건</span>
        </div>
        <div id="admSugList"><div class="empty-state">불러오는 중...</div></div>
      </div>

      <!-- 퇴장 유저 기록 조회 -->
      <div class="card">
        <div class="card-header">
          <div class="card-title">🚪 퇴장 유저 기록 조회 (가입 신청서 · 마지막 대화)</div>
          <input id="leftSearch" class="input" style="padding:6px 12px; font-size:0.84rem; min-width:220px;" placeholder="🔍 유저 ID / 신청서 / 대화 검색">
        </div>
        <div id="admLeftList"><div class="empty-state">불러오는 중...</div></div>
      </div>
    </div>
  </section>
</div>

<!-- 유저 통합 프로필 모달 -->
<div id="profileModal" class="modal-backdrop" onclick="if(event.target===this) closeProfileModal()">
  <div class="modal-card">
    <div class="modal-top">
      <div style="display:flex; align-items:center; gap:14px;">
        <img id="pfAvatar" class="avatar-lg" src="" alt="">
        <div>
          <h2 id="pfName" style="font-size:1.18rem;">-</h2>
          <div id="pfSub" style="font-size:0.8rem; color:var(--text-sub);">-</div>
          <div id="pfBadges" style="display:flex; flex-wrap:wrap; gap:6px; margin-top:6px;"></div>
        </div>
      </div>
      <button class="btn btn-sm" onclick="closeProfileModal()">✕</button>
    </div>

    <div class="profile-stat-grid">
      <div class="profile-stat"><div class="lbl">⏱️ 오늘 음성</div><div class="val" id="pfToday">-</div></div>
      <div class="profile-stat"><div class="lbl">📅 이번 달 음성</div><div class="val" id="pfMonth">-</div></div>
      <div class="profile-stat"><div class="lbl">📆 최근 30일 음성</div><div class="val" id="pf30d">-</div></div>
      <div class="profile-stat"><div class="lbl">🏆 전체 누적 음성</div><div class="val" id="pfTotal">-</div></div>
    </div>

    <div style="margin-bottom:16px;">
      <div style="font-size:0.88rem; font-weight:700; margin-bottom:8px;">🎮 등록된 게임 아이디</div>
      <div id="pfGameIds" style="display:flex; flex-direction:column; gap:8px;"></div>
    </div>

    <div>
      <div style="font-size:0.88rem; font-weight:700; margin-bottom:8px;">🤝 최근 자주 함께한 단짝 TOP 5</div>
      <div id="pfBuddies" style="display:flex; flex-direction:column; gap:6px;"></div>
    </div>
  </div>
</div>

<!-- 파티 세션 상세 기록 모달 -->
<div id="sessionDetailModal" class="modal-backdrop" onclick="if(event.target===this) closeSessionModal()">
  <div class="modal-card" style="max-width:580px;">
    <div class="modal-top">
      <div>
        <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
          <h2 id="sdTitle" style="font-size:1.15rem;">🎮 파티 상세 기록</h2>
          <span id="sdStatusBadge" class="badge badge-blue">-</span>
        </div>
        <div id="sdDateSub" style="font-size:0.8rem; color:var(--text-sub); margin-top:4px;">-</div>
      </div>
      <button class="btn btn-sm" onclick="closeSessionModal()">✕</button>
    </div>

    <div class="profile-stat-grid" style="grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));">
      <div class="profile-stat">
        <div class="lbl">👑 방장 (HOST)</div>
        <div id="sdHost" class="val" style="display:flex; align-items:center; gap:8px; margin-top:6px; font-size:0.95rem;">-</div>
      </div>
      <div class="profile-stat">
        <div class="lbl">🕒 진행 시간</div>
        <div id="sdTimeRange" class="val" style="font-size:0.94rem;">-</div>
        <div id="sdDuration" style="font-size:0.75rem; color:var(--text-sub); margin-top:2px;">-</div>
      </div>
      <div class="profile-stat">
        <div class="lbl">🚪 방 사라진 시각</div>
        <div id="sdCloseTime" class="val" style="font-size:0.94rem;">-</div>
        <div id="sdCloseDetail" style="font-size:0.74rem; color:var(--text-sub); margin-top:2px;">-</div>
      </div>
    </div>

    <div style="margin-bottom:16px;">
      <div style="font-size:0.86rem; font-weight:700; margin-bottom:8px;">👥 참여 멤버 (<span id="sdPartCount">0</span>명)</div>
      <div id="sdParticipants" style="display:flex; flex-wrap:wrap; gap:6px;"></div>
    </div>

    <div>
      <div style="font-size:0.86rem; font-weight:700; margin-bottom:6px;">📜 입·퇴장 및 방 타임라인</div>
      <div id="sdTimeline"></div>
    </div>
  </div>
</div>

<div id="toast" class="toast">완료!</div>

<script>
  let currentTab = 'overview';
  let rankMode = 'today';
  let selectedMonth = '';
  let rosterGame = 'all';
  let calYear = new Date().getFullYear();
  let calMonth = new Date().getMonth() + 1;
  let calSelectedDate = '';
  let isAdmin = false;
  let cachedInactive = [];
  let chartDailyInst = null, chartWeekdayInst = null, chartHourlyInst = null;

  function esc(str) {
    return String(str ?? '').replace(/[&<>"']/g, s => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[s]));
  }
  function showToast(msg) {
    const t = document.getElementById('toast');
    t.textContent = msg;
    t.classList.add('show');
    setTimeout(() => t.classList.remove('show'), 2200);
  }
  function copyText(text) {
    if (navigator.clipboard) navigator.clipboard.writeText(text).then(() => showToast(`📋 "${text}" 복사 완료!`));
  }

  // Tabs
  document.querySelectorAll('.tab-btn').forEach(btn => {
    btn.addEventListener('click', () => {
      const tab = btn.dataset.tab;
      currentTab = tab;
      document.querySelectorAll('.tab-btn').forEach(b => b.classList.toggle('active', b.dataset.tab === tab));
      document.querySelectorAll('.tab-panel').forEach(p => p.classList.toggle('active', p.id === 'tab-' + tab));
      refreshCurrentTab();
    });
  });

  function refreshCurrentTab() {
    loadNotices();
    if (currentTab === 'overview') loadOverview();
    else if (currentTab === 'rankings') loadRankings();
    else if (currentTab === 'hof') loadHallOfFame();
    else if (currentTab === 'rosters') loadRosters(false);
    else if (currentTab === 'calendar') loadCalendar();
    else if (currentTab === 'analytics') loadAnalytics();
    else if (currentTab === 'admin') checkAdminAndLoad();
  }

  // Notices
  async function loadNotices() {
    try {
      const res = await fetch('/api/notices');
      const data = await res.json();
      const stack = document.getElementById('noticeStack');
      if (!data.notices || !data.notices.length) {
        stack.innerHTML = '';
      } else {
        stack.innerHTML = data.notices.map(n => `
          <div class="notice-banner">
            <div class="notice-left">
              <div class="notice-top">
                <span class="badge badge-blue">${esc(n.tag)}</span>
                <span class="notice-title">${esc(n.title)}</span>
                ${n.event_time ? `<span class="badge badge-teal">🕒 ${esc(n.event_time)}</span>` : ''}
              </div>
              ${n.content ? `<div class="notice-content">${esc(n.content)}</div>` : ''}
            </div>
            <span style="font-size:0.74rem; color:var(--text-sub);">${esc(n.created_at)}</span>
          </div>
        `).join('');
      }
      const admList = document.getElementById('adminNoticeList');
      if (admList && isAdmin) {
        admList.innerHTML = !data.notices.length
          ? '<div class="empty-state" style="padding:12px;">등록된 공지가 없습니다.</div>'
          : data.notices.map(n => `
            <div class="mini-row">
              <div>
                <span class="badge badge-blue">${esc(n.tag)}</span>
                <strong style="margin-left:6px; font-size:0.88rem;">${esc(n.title)}</strong>
                ${n.event_time ? `<span style="font-size:0.78rem; color:#5eead4; margin-left:6px;">(${esc(n.event_time)})</span>` : ''}
              </div>
              <button class="btn btn-sm btn-danger" onclick="deleteNotice(${n.id})">🗑️ 삭제</button>
            </div>
          `).join('');
      }
    } catch (e) {}
  }

  async function createNotice(e) {
    e.preventDefault();
    const tag = document.getElementById('noticeTag').value;
    const title = document.getElementById('noticeTitle').value.trim();
    const event_time = document.getElementById('noticeTime').value.trim();
    const content = document.getElementById('noticeContent').value.trim();
    if (!title) { showToast('제목을 입력해 주세요.'); return; }
    const res = await fetch('/api/admin/notices', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ tag, title, event_time, content })
    });
    if (res.ok) {
      document.getElementById('noticeTitle').value = '';
      document.getElementById('noticeTime').value = '';
      document.getElementById('noticeContent').value = '';
      showToast('📢 공지가 등록되었습니다!');
      loadNotices();
    } else {
      const d = await res.json();
      showToast('❌ ' + (d.error || '등록 실패'));
    }
  }

  async function deleteNotice(id) {
    const res = await fetch('/api/admin/notices/' + id, { method: 'DELETE' });
    if (res.ok) { showToast('🗑️ 공지를 삭제했습니다.'); loadNotices(); }
  }

  // User Profile Modal
  async function openProfileModal(userId) {
    if (!userId) return;
    document.getElementById('profileModal').classList.add('open');
    document.getElementById('pfName').textContent = '불러오는 중...';
    document.getElementById('pfSub').textContent = '';
    document.getElementById('pfBadges').innerHTML = '';
    document.getElementById('pfGameIds').innerHTML = '<div style="color:var(--text-muted); font-size:0.84rem;">조회 중...</div>';
    document.getElementById('pfBuddies').innerHTML = '<div style="color:var(--text-muted); font-size:0.84rem;">분석 중...</div>';

    try {
      const res = await fetch('/api/user/' + encodeURIComponent(userId));
      const d = await res.json();
      document.getElementById('pfAvatar').src = d.avatar_url;
      document.getElementById('pfName').textContent = d.display_name;
      document.getElementById('pfSub').textContent = `@${d.username} · 가입일: ${d.joined_date}`;
      document.getElementById('pfBadges').innerHTML = (d.badges || []).map(b => `<span class="badge ${esc(b.cls)}">${esc(b.label)}</span>`).join('');
      document.getElementById('pfToday').textContent = d.voice.today_text;
      document.getElementById('pfMonth').textContent = d.voice.month_text;
      document.getElementById('pf30d').textContent = d.voice.recent_30d_text;
      document.getElementById('pfTotal').textContent = d.voice.total_text;

      const gEl = document.getElementById('pfGameIds');
      gEl.innerHTML = !d.game_ids.length
        ? '<div style="color:var(--text-muted); font-size:0.84rem;">등록된 게임 아이디가 없습니다.</div>'
        : d.game_ids.map(g => `
          <div style="background:var(--bg-elevated); padding:9px 12px; border-radius:10px; border:1px solid var(--border);">
            <div style="font-size:0.8rem; color:var(--text-sub); margin-bottom:5px;">${esc(g.emoji)} ${esc(g.game)}</div>
            <div class="id-chips">${g.ids.map(cid => `<button class="id-chip" onclick="copyText('${esc(cid).replace(/'/g, "\\'")}')">${esc(cid)}</button>`).join('')}</div>
          </div>
        `).join('');

      const bEl = document.getElementById('pfBuddies');
      bEl.innerHTML = !d.buddies.length
        ? '<div style="color:var(--text-muted); font-size:0.84rem;">최근 90일 내 함께한 파티 기록이 없습니다.</div>'
        : d.buddies.map((b, idx) => `
          <div class="mini-row" style="margin-bottom:0;">
            <span style="font-size:0.86rem; font-weight:600;">${idx + 1}. ${esc(b.name)}</span>
            <span class="badge badge-teal">${b.count}회 · ${b.minutes}분</span>
          </div>
        `).join('');
    } catch (e) {
      document.getElementById('pfName').textContent = '조회 오류';
    }
  }
  function closeProfileModal() { document.getElementById('profileModal').classList.remove('open'); }
  document.addEventListener('keydown', e => { if (e.key === 'Escape') closeProfileModal(); });

  // 1. Overview
  async function loadOverview() {
    try {
      const res = await fetch('/api/overview');
      const data = await res.json();
      document.getElementById('serverName').textContent = data.server_name || '호야 봇 대시보드';
      document.getElementById('updatedAt').textContent = `업데이트 ${data.updated_at}`;
      if (data.server_icon) document.getElementById('serverIconWrap').innerHTML = `<img src="${esc(data.server_icon)}" class="server-icon" alt="icon">`;
      document.getElementById('kpiTotalMembers').textContent = `${data.stats.total_members}명`;
      document.getElementById('kpiVoiceActive').textContent = `${data.stats.voice_active_count}명`;
      document.getElementById('kpiActiveChannels').textContent = `활성 음성방 ${data.stats.active_channels_count}개`;
      document.getElementById('kpiTodayTime').textContent = data.stats.today_total_text;
      document.getElementById('kpiDormantCount').textContent = `${data.stats.dormant_count}명`;

      const vcList = document.getElementById('voiceChannelList');
      vcList.innerHTML = !data.voice_channels.length
        ? '<div class="empty-state">현재 음성 채널에 접속 중인 멤버가 없습니다.</div>'
        : data.voice_channels.map(vc => `
          <div class="vc-item">
            <div class="vc-head">
              <div class="vc-name">
                <span>🔊 ${esc(vc.channel_name)}</span>
                <span class="badge">${esc(vc.category_name)}</span>
                ${vc.is_excluded ? '<span class="badge badge-orange">활동 제외</span>' : ''}
              </div>
              <span class="badge badge-green">${vc.member_count}명</span>
            </div>
            <div class="vc-members">
              ${vc.members.map(m => `
                <div class="member-pill" onclick="openProfileModal('${esc(m.user_id)}')">
                  <img class="avatar" src="${esc(m.avatar_url)}" alt="">
                  <span>${esc(m.display_name)}</span>
                  ${m.streaming ? '<span title="화면 공유 중">🖥️</span>' : ''}
                  ${m.self_deaf ? '<span title="헤드셋 음소거">🔇</span>' : (m.self_mute ? '<span title="마이크 음소거">🎙️❌</span>' : '')}
                  <span style="color:var(--text-muted); font-size:0.75rem;">${esc(m.live_text)}</span>
                </div>
              `).join('')}
            </div>
          </div>
        `).join('');

      const topList = document.getElementById('todayTopList');
      const medals = ['🥇', '🥈', '🥉', '4', '5'];
      topList.innerHTML = !data.today_top.length
        ? '<div class="empty-state">오늘 기록된 음성 활동이 아직 없습니다.</div>'
        : data.today_top.map((item, i) => `
          <div class="rank-row">
            <div class="rank-num">${medals[i] || item.rank}</div>
            <div class="rank-user" onclick="openProfileModal('${esc(item.user_id)}')">
              <img class="avatar-md" src="${esc(item.avatar_url)}" alt="">
              <div class="rank-name clickable-user">${esc(item.display_name)}</div>
            </div>
            <div class="rank-time">${esc(item.time_text)}</div>
          </div>
        `).join('');
    } catch (e) {}
  }

  // 2. Rankings
  document.querySelectorAll('[data-rank-mode]').forEach(btn => {
    btn.addEventListener('click', () => {
      rankMode = btn.dataset.rankMode;
      document.querySelectorAll('[data-rank-mode]').forEach(b => b.classList.toggle('active', b.dataset.rankMode === rankMode));
      document.getElementById('monthSelect').style.display = rankMode === 'month' ? 'inline-block' : 'none';
      loadRankings();
    });
  });
  document.getElementById('monthSelect').addEventListener('change', e => { selectedMonth = e.target.value; loadRankings(); });
  let rankTimer;
  document.getElementById('rankSearch').addEventListener('input', () => { clearTimeout(rankTimer); rankTimer = setTimeout(loadRankings, 200); });

  async function loadRankings() {
    const q = document.getElementById('rankSearch').value.trim();
    const params = new URLSearchParams({ mode: rankMode, q });
    if (rankMode === 'month' && selectedMonth) params.set('month', selectedMonth);
    const res = await fetch('/api/rankings?' + params.toString());
    const data = await res.json();

    const sel = document.getElementById('monthSelect');
    if (data.available_months && sel.options.length !== data.available_months.length) {
      sel.innerHTML = data.available_months.map(m => `<option value="${esc(m)}">${esc(m)}</option>`).join('');
    }
    if (data.selected_month) { sel.value = data.selected_month; selectedMonth = data.selected_month; }
    document.getElementById('rankingSummary').textContent = `${data.period_label} · ${data.total_users}명 · 총 ${data.total_time_text}`;
    const list = document.getElementById('rankingList');
    if (!data.items.length) { list.innerHTML = '<div class="empty-state">표시할 음성 랭킹 기록이 없습니다.</div>'; return; }
    list.innerHTML = data.items.map(item => {
      const medal = item.rank === 1 ? '🥇' : item.rank === 2 ? '🥈' : item.rank === 3 ? '🥉' : `${item.rank}`;
      return `
        <div class="rank-row">
          <div class="rank-num">${medal}</div>
          <div class="rank-user" onclick="openProfileModal('${esc(item.user_id)}')">
            <img class="avatar-md" src="${esc(item.avatar_url)}" alt="">
            <div style="flex:1; min-width:0;">
              <div class="rank-name clickable-user">${esc(item.display_name)} ${!item.in_server ? '<span class="badge">퇴장</span>' : ''}</div>
              <div class="bar-wrap"><div class="bar-fill" style="width:${item.percent}%"></div></div>
            </div>
          </div>
          <div class="rank-time">${esc(item.time_text)}</div>
        </div>
      `;
    }).join('');
  }

  // 3. Rosters
  document.querySelectorAll('[data-game]').forEach(btn => {
    btn.addEventListener('click', () => {
      rosterGame = btn.dataset.game;
      document.querySelectorAll('[data-game]').forEach(b => b.classList.toggle('active', b.dataset.game === rosterGame));
      loadRosters(false);
    });
  });
  let rosterTimer;
  document.getElementById('rosterSearch').addEventListener('input', () => { clearTimeout(rosterTimer); rosterTimer = setTimeout(() => loadRosters(false), 200); });

  async function loadRosters(forceRefresh) {
    const q = document.getElementById('rosterSearch').value.trim();
    const params = new URLSearchParams({ game: rosterGame, q });
    if (forceRefresh) params.set('refresh', '1');
    const container = document.getElementById('rosterContainer');
    if (forceRefresh) container.innerHTML = '<div class="empty-state">스레드 최신 명단을 불러오는 중...</div>';
    const res = await fetch('/api/rosters?' + params.toString());
    const data = await res.json();
    container.innerHTML = data.games.map(g => `
      <div style="margin-bottom:24px;">
        <div style="display:flex; align-items:center; justify-content:space-between; margin-bottom:12px;">
          <h3 style="font-size:1.02rem; display:flex; align-items:center; gap:8px;">
            <span>${esc(g.emoji)} ${esc(g.title)}</span>
            <span class="badge badge-teal">${g.matched_users}명 / 총 ${g.total_ids}개 아이디</span>
          </h3>
        </div>
        ${!g.items.length ? '<div class="empty-state">일치하는 닉네임이 없습니다.</div>' : `
          <div class="roster-grid">
            ${g.items.map(u => `
              <div class="roster-card">
                <div class="roster-top">
                  <div class="roster-user clickable-user" onclick="openProfileModal('${esc(u.member_id)}')">
                    <img class="avatar" src="${esc(u.avatar_url)}" alt="">
                    <span>${esc(u.display_name)}</span>
                  </div>
                  ${u.contents.length > 1 ? `<span class="badge badge-blue">${u.contents.length}개</span>` : ''}
                </div>
                <div class="id-chips">
                  ${u.contents.map(cid => `<button class="id-chip" onclick="copyText('${esc(cid).replace(/'/g, "\\'")}')">${esc(cid)}</button>`).join('')}
                </div>
              </div>
            `).join('')}
          </div>
        `}
      </div>
    `).join('');
  }

  // 4. Calendar
  function changeCalMonth(delta) {
    calMonth += delta;
    if (calMonth < 1) { calMonth = 12; calYear -= 1; }
    if (calMonth > 12) { calMonth = 1; calYear += 1; }
    calSelectedDate = `${calYear}-${String(calMonth).padStart(2, '0')}-01`;
    loadCalendar();
  }
  function selectCalDate(dateStr) { calSelectedDate = dateStr; loadCalendar(); }

  async function loadCalendar() {
    const sessDiv = document.getElementById('calSessions');
    if (sessDiv) sessDiv.innerHTML = '<div class="empty-state">파티 기록을 불러오는 중...</div>';
    try {
      const params = new URLSearchParams({ year: calYear, month: calMonth });
      if (calSelectedDate) params.set('date', calSelectedDate);
      const res = await fetch('/api/calendar?' + params.toString());
      if (!res.ok) throw new Error('HTTP ' + res.status);
      const data = await res.json();
      calYear = data.year; calMonth = data.month; calSelectedDate = data.selected_date;
      document.getElementById('calTitle').textContent = `${data.year}년 ${data.month}월`;
      const sessions = Array.isArray(data.sessions) ? data.sessions : [];
      document.getElementById('calSelectedTitle').textContent = `📅 ${data.selected_date} 파티 기록 (${sessions.length}건)`;

      let cells = '';
      for (let i = 0; i < data.first_weekday_sun0; i++) cells += '<div class="cal-cell empty"></div>';
      for (let d = 1; d <= data.days_in_month; d++) {
        const ds = `${data.year}-${String(data.month).padStart(2, '0')}-${String(d).padStart(2, '0')}`;
        const cnt = (data.date_counts && data.date_counts[ds]) || 0;
        const cls = ['cal-cell', ds === data.selected_date ? 'selected' : '', ds === data.today_str ? 'today' : ''].join(' ');
        cells += `<div class="${cls}" onclick="selectCalDate('${ds}')"><span class="cal-day">${d}</span>${cnt > 0 ? `<span class="cal-count">${cnt}건</span>` : ''}</div>`;
      }
      document.getElementById('calGrid').innerHTML = cells;

      sessDiv.innerHTML = !sessions.length
        ? '<div class="empty-state">이 날짜에는 기록된 게임 파티(5분 초과)가 없습니다.</div>'
        : sessions.map(s => {
            const plist = Array.isArray(s.participants)
              ? s.participants
              : (s.participants && typeof s.participants === 'object' ? Object.values(s.participants) : []);
            const gameTitle = (s.channel_name || '').trim();
            const metaParts = [];
            if (s.category_name) metaParts.push(esc(s.category_name));
            metaParts.push(`방장: <strong>${esc(s.creator_nick)}</strong>`);
            if (gameTitle) metaParts.push(`${esc(s.start_time)} ~ ${esc(s.end_time)}`);
            return `
              <div class="session-card clickable" onclick="openSessionModal(${Number(s.session_id)})">
                <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; margin-bottom:6px;">
                  ${gameTitle ? `<strong>🎮 ${esc(gameTitle)}</strong>` : `<span style="font-size:0.85rem; color:var(--text-sub);">🕒 ${esc(s.start_time)} ~ ${esc(s.end_time)}</span>`}
                  ${s.is_active ? `<span class="badge badge-green">LIVE 진행 중 (${s.duration_min}분)</span>` : `<span class="badge badge-blue">${s.duration_min}분</span>`}
                </div>
                <div style="font-size:0.82rem; color:var(--text-sub); margin-bottom:8px; display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap;">
                  <span>
                    ${metaParts.join(' · ')}
                    ${s.status_message && s.status_message !== '설정된 상태메시지 없음' ? `<br>💬 ${esc(s.status_message)}` : ''}
                  </span>
                  <span style="font-size:0.75rem; color:#93c5fd;">상세 기록 보기 ›</span>
                </div>
                <div style="display:flex; flex-wrap:wrap; gap:6px;">${plist.map(p => `<span class="badge">${esc(p)}</span>`).join('')}</div>
              </div>
            `;
          }).join('');
    } catch (err) {
      console.error('loadCalendar error:', err);
      if (sessDiv) sessDiv.innerHTML = '<div class="empty-state">파티 기록을 불러오는 중 오류가 발생했습니다. 잠시 후 다시 시도해 주세요.</div>';
    }
  }

  function closeSessionModal() {
    document.getElementById('sessionDetailModal').classList.remove('open');
  }

  async function openSessionModal(sessionId) {
    const modal = document.getElementById('sessionDetailModal');
    modal.classList.add('open');
    document.getElementById('sdTitle').textContent = '불러오는 중...';
    document.getElementById('sdStatusBadge').textContent = '...';
    document.getElementById('sdDateSub').textContent = '';
    document.getElementById('sdHost').textContent = '-';
    document.getElementById('sdTimeRange').textContent = '-';
    document.getElementById('sdDuration').textContent = '-';
    document.getElementById('sdCloseTime').textContent = '-';
    document.getElementById('sdCloseDetail').textContent = '-';
    document.getElementById('sdParticipants').innerHTML = '';
    document.getElementById('sdTimeline').innerHTML = '<div class="empty-state" style="padding:14px;">기록을 불러오는 중...</div>';

    try {
      const res = await fetch('/api/calendar/session/' + encodeURIComponent(sessionId));
      const d = await res.json();
      if (!res.ok) {
        document.getElementById('sdTitle').textContent = '기록 조회 실패';
        document.getElementById('sdTimeline').innerHTML = `<div class="empty-state">${esc(d.error || '오류가 발생했습니다.')}</div>`;
        return;
      }

      document.getElementById('sdTitle').textContent = d.title ? `🎮 ${d.title}` : `📅 ${d.session_date} 파티 기록`;
      const badge = document.getElementById('sdStatusBadge');
      badge.className = d.is_active ? 'badge badge-green' : 'badge badge-blue';
      badge.textContent = d.is_active ? `LIVE 진행 중 (${d.duration_min}분)` : `종료 · ${d.duration_min}분`;
      document.getElementById('sdDateSub').textContent = `${d.session_date}${d.category_name ? ' · ' + d.category_name : ''}`;

      const hostEl = document.getElementById('sdHost');
      const hostClick = d.creator_id ? `onclick="closeSessionModal(); openProfileModal('${esc(d.creator_id)}')" style="cursor:pointer;"` : '';
      hostEl.innerHTML = `<img class="avatar-sm" src="${esc(d.creator_avatar)}" alt=""><span class="${d.creator_id ? 'clickable-user' : ''}" ${hostClick}>${esc(d.creator_nick)}</span>`;

      document.getElementById('sdTimeRange').textContent = `${d.start_time || '-'} ~ ${d.end_time || '-'}`;
      document.getElementById('sdDuration').textContent = `총 ${d.duration_min}분 진행`;
      document.getElementById('sdCloseTime').textContent = d.is_active ? '진행 중 (LIVE)' : (d.close_time || d.end_time || '-');
      document.getElementById('sdCloseDetail').textContent = d.close_detail || '-';

      const parts = Array.isArray(d.participants) ? d.participants : [];
      document.getElementById('sdPartCount').textContent = parts.length;
      document.getElementById('sdParticipants').innerHTML = parts.length
        ? parts.map(p => p.user_id
            ? `<span class="badge clickable-user" style="cursor:pointer;" onclick="closeSessionModal(); openProfileModal('${esc(p.user_id)}')">${esc(p.name)}</span>`
            : `<span class="badge">${esc(p.name)}</span>`
          ).join('')
        : '<span style="font-size:0.82rem; color:var(--text-sub);">참여자 정보 없음</span>';

      const tlEl = document.getElementById('sdTimeline');
      const tl = Array.isArray(d.timeline) ? d.timeline : [];
      if (!tl.length) {
        tlEl.innerHTML = `
          <div class="timeline-list">
            <div class="timeline-item">
              <span class="timeline-dot ev-create"></span>
              <span class="timeline-time">${esc(d.start_time || '-')}</span>
              <div class="timeline-body">👑 <strong>${esc(d.creator_nick)}</strong>님이 방을 개설했습니다.</div>
            </div>
            ${!d.is_active ? `
              <div class="timeline-item">
                <span class="timeline-dot ev-close"></span>
                <span class="timeline-time">${esc(d.end_time || '-')}</span>
                <div class="timeline-body">🚪 방이 종료되었습니다. (${d.duration_min}분 진행)</div>
              </div>
            ` : ''}
          </div>
          <div style="font-size:0.76rem; color:var(--text-sub); margin-top:8px;">
            ※ 상세 입·퇴장 타임라인은 이번 업데이트 이후 생성된 파티부터 기록됩니다.
          </div>
        `;
      } else {
        const iconMap = { CREATE: '👑', JOIN: '🟢', LEAVE: '🔴', TITLE: '🎮', CLOSE: '🚪' };
        const clsMap = { CREATE: 'ev-create', JOIN: 'ev-join', LEAVE: 'ev-leave', TITLE: 'ev-title', CLOSE: 'ev-close' };
        tlEl.innerHTML = `<div class="timeline-list">` + tl.map(ev => {
          const ic = iconMap[ev.event_type] || '•';
          const cls = clsMap[ev.event_type] || 'ev-title';
          let body = '';
          if (ev.event_type === 'JOIN') {
            body = `${ic} <strong>${esc(ev.user_nick)}</strong>님이 입장했습니다.`;
          } else if (ev.event_type === 'LEAVE') {
            body = `${ic} <strong>${esc(ev.user_nick)}</strong>님이 퇴장했습니다. <span style="color:var(--text-sub); font-size:0.78rem;">${esc(ev.detail.replace('게임방 퇴장', '').trim())}</span>`;
          } else if (ev.event_type === 'CREATE') {
            body = `${ic} <strong>${esc(ev.user_nick)}</strong>님이 방을 열었습니다. <span class="badge badge-amber" style="font-size:0.7rem; padding:1px 6px;">방장</span>`;
          } else if (ev.event_type === 'CLOSE') {
            body = `${ic} <strong>방이 사라졌습니다</strong> <span style="color:var(--text-sub); font-size:0.8rem;">(${esc(ev.detail)})</span>`;
          } else {
            body = `${ic} ${esc(ev.detail)}`;
          }
          return `
            <div class="timeline-item">
              <span class="timeline-dot ${cls}"></span>
              <span class="timeline-time">${esc(ev.time)}</span>
              <div class="timeline-body">${body}</div>
            </div>
          `;
        }).join('') + `</div>`;
      }
    } catch (err) {
      document.getElementById('sdTitle').textContent = '오류 발생';
      document.getElementById('sdTimeline').innerHTML = '<div class="empty-state">상세 기록을 불러오는 중 오류가 발생했습니다.</div>';
    }
  }

  // 5. Analytics Charts
  async function loadAnalytics() {
    const res = await fetch('/api/analytics');
    const data = await res.json();
    document.getElementById('anTotal30d').textContent = `${data.summary.total_30d_hours}시간`;
    document.getElementById('anAvgUsers').textContent = `${data.summary.avg_daily_users}명`;
    document.getElementById('anPeakDay').textContent = data.summary.peak_weekday;
    document.getElementById('anPeakHour').textContent = data.summary.peak_hour;

    const commonOpt = {
      responsive: true, maintainAspectRatio: false,
      plugins: { legend: { display: false } },
      scales: {
        x: { ticks: { color: '#94a3b8' }, grid: { color: 'rgba(255,255,255,0.04)' } },
        y: { ticks: { color: '#94a3b8' }, grid: { color: 'rgba(255,255,255,0.06)' }, beginAtZero: true }
      }
    };

    if (chartDailyInst) chartDailyInst.destroy();
    chartDailyInst = new Chart(document.getElementById('chartDaily'), {
      type: 'line',
      data: {
        labels: data.daily.labels,
        datasets: [{
          label: '음성 시간(시간)', data: data.daily.hours,
          borderColor: '#5865f2', backgroundColor: 'rgba(88,101,242,0.18)',
          fill: true, tension: 0.32, pointRadius: 3
        }]
      },
      options: commonOpt
    });

    if (chartWeekdayInst) chartWeekdayInst.destroy();
    chartWeekdayInst = new Chart(document.getElementById('chartWeekday'), {
      type: 'bar',
      data: {
        labels: data.weekday.labels,
        datasets: [{ label: '평균 시간', data: data.weekday.avg_hours, backgroundColor: 'rgba(249,158,26,0.72)', borderRadius: 8 }]
      },
      options: commonOpt
    });

    if (chartHourlyInst) chartHourlyInst.destroy();
    chartHourlyInst = new Chart(document.getElementById('chartHourly'), {
      type: 'bar',
      data: {
        labels: data.hourly.labels,
        datasets: [{ label: '활동 건수', data: data.hourly.counts, backgroundColor: 'rgba(10,200,185,0.72)', borderRadius: 6 }]
      },
      options: commonOpt
    });
  }

  // 6. Admin Tab
  async function checkAdminAndLoad() {
    const res = await fetch('/api/admin/status');
    const data = await res.json();
    isAdmin = !!data.authenticated;
    document.getElementById('adminTabBtn').textContent = isAdmin ? '🔓 관리자 페이지' : '🔒 관리자 페이지';
    document.getElementById('adminLoginBox').style.display = isAdmin ? 'none' : 'block';
    document.getElementById('adminContent').style.display = isAdmin ? 'block' : 'none';
    if (isAdmin) {
      loadNotices();
      loadAdminDormant();
      loadAdminSuggestions();
      loadLeftUsers();
    }
  }

  async function submitAdminLogin(e) {
    e.preventDefault();
    const pw = document.getElementById('adminPasswordInput').value;
    const errEl = document.getElementById('adminLoginError');
    errEl.textContent = '';
    const res = await fetch('/api/admin/login', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ password: pw })
    });
    if (res.ok) {
      document.getElementById('adminPasswordInput').value = '';
      showToast('🔓 관리자 로그인 완료!');
      checkAdminAndLoad();
    } else {
      const data = await res.json();
      errEl.textContent = data.error || '로그인 실패';
    }
  }

  async function logoutAdmin() {
    await fetch('/api/admin/logout', { method: 'POST' });
    showToast('🔒 로그아웃 되었습니다.');
    checkAdminAndLoad();
  }

  async function approveDormant(messageId, userId, name) {
    if (!confirm(`${name} 님의 휴면 해제 신청을 승인할까요?`)) return;
    const res = await fetch('/api/admin/dormant/approve', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ message_id: messageId, user_id: userId })
    });
    const d = await res.json();
    if (res.ok) { showToast('✅ ' + d.message); loadAdminDormant(); }
    else showToast('❌ ' + (d.error || '승인 실패'));
  }

  async function rejectDormant(messageId, userId, name) {
    const reason = prompt(`${name} 님의 거절 사유를 입력하세요 (비워두면 기본 사유):`, '');
    if (reason === null) return;
    const res = await fetch('/api/admin/dormant/reject', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ message_id: messageId, user_id: userId, reason })
    });
    const d = await res.json();
    if (res.ok) { showToast('❌ ' + d.message); loadAdminDormant(); }
    else showToast('❌ ' + (d.error || '거절 실패'));
  }

  async function restoreSingleDormant(userId, name) {
    if (!confirm(`${name} 님의 휴면 상태를 즉시 해제하고 기존 역할을 복구할까요?`)) return;
    const res = await fetch('/api/admin/dormant/restore_user', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ user_id: userId })
    });
    const d = await res.json();
    if (res.ok) { showToast('🌟 ' + d.message); loadAdminDormant(); }
    else showToast('❌ ' + (d.error || '해제 실패'));
  }

  async function triggerDormantSync() {
    if (!confirm('지금 즉시 전체 서버 휴면 전환 및 제외 역할 동기화를 실행할까요?')) return;
    const btn = document.getElementById('btnSyncDormant');
    btn.disabled = true; btn.textContent = '⏳ 동기화 중...';
    try {
      const res = await fetch('/api/admin/dormant/sync', { method: 'POST' });
      const d = await res.json();
      if (res.ok) { showToast('✅ ' + d.message); loadAdminDormant(); }
      else showToast('❌ ' + (d.error || '동기화 실패'));
    } finally {
      btn.disabled = false; btn.textContent = '🔄 지금 휴면 동기화';
    }
  }

  document.getElementById('inactiveSearch').addEventListener('input', renderInactiveList);
  function renderInactiveList() {
    const q = document.getElementById('inactiveSearch').value.trim().toLowerCase();
    const filtered = cachedInactive.filter(u => !q || u.display_name.toLowerCase().includes(q));
    const el = document.getElementById('admInactiveList');
    if (!filtered.length) { el.innerHTML = '<div class="empty-state">해당하는 2주 이상 미접속자가 없습니다.</div>'; return; }
    el.innerHTML = filtered.slice(0, 80).map(u => `
      <div class="mini-row">
        <div style="display:flex; align-items:center; gap:8px; cursor:pointer;" onclick="openProfileModal('${esc(u.user_id)}')">
          <img class="avatar" src="${esc(u.avatar_url)}" alt="">
          <div>
            <div style="font-weight:600; font-size:0.88rem;">${esc(u.display_name)}</div>
            <div style="font-size:0.75rem; color:var(--text-muted);">${u.has_record ? '마지막 접속' : '서버 가입'}: ${esc(u.last_date_str)}</div>
          </div>
        </div>
        <span class="badge badge-red">${u.inactive_days}일 미접속</span>
      </div>
    `).join('');
  }

  async function loadAdminDormant() {
    const res = await fetch('/api/admin/dormant');
    if (res.status === 401) { checkAdminAndLoad(); return; }
    const data = await res.json();

    document.getElementById('admPendingCnt').textContent = `${data.pending_requests.length}건`;
    document.getElementById('admToDormantCnt').textContent = `${data.to_dormant.length}명`;
    document.getElementById('admCurDormantCnt').textContent = `${data.current_dormant.length}명`;
    document.getElementById('admInactiveCnt').textContent = `${data.inactive_14d.length}명`;

    document.getElementById('admPendingList').innerHTML = !data.pending_requests.length
      ? '<div class="empty-state">승인 대기 중인 신청이 없습니다.</div>'
      : data.pending_requests.map(r => `
        <div class="session-card">
          <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px; gap:8px;">
            <div style="display:flex; align-items:center; gap:8px; cursor:pointer;" onclick="openProfileModal('${esc(r.user_id)}')">
              <img class="avatar" src="${esc(r.avatar_url)}" alt="">
              <strong>${esc(r.display_name)}</strong>
            </div>
            <span class="badge badge-blue">최근 30일 ${r.recent_minutes}분</span>
          </div>
          <div style="font-size:0.84rem; color:#e2e8f0; margin-bottom:8px;">📝 ${esc(r.reason)}</div>
          <div style="display:flex; justify-content:space-between; align-items:center; gap:8px;">
            <span style="font-size:0.74rem; color:var(--text-muted);">${esc(r.created_at)}</span>
            <div style="display:flex; gap:6px;">
              <button class="btn btn-sm btn-success" onclick="approveDormant('${esc(r.message_id)}','${esc(r.user_id)}','${esc(r.display_name).replace(/'/g, "\\'")}')">✅ 승인</button>
              <button class="btn btn-sm btn-danger" onclick="rejectDormant('${esc(r.message_id)}','${esc(r.user_id)}','${esc(r.display_name).replace(/'/g, "\\'")}')">❌ 거절</button>
            </div>
          </div>
        </div>
      `).join('');

    document.getElementById('admToDormantList').innerHTML = !data.to_dormant.length
      ? '<div class="empty-state">새로 휴면 전환될 예정 유저가 없습니다.</div>'
      : data.to_dormant.slice(0, 60).map(u => `
        <div class="mini-row">
          <div style="display:flex; align-items:center; gap:8px; cursor:pointer;" onclick="openProfileModal('${esc(u.user_id)}')">
            <img class="avatar" src="${esc(u.avatar_url)}" alt="">
            <div>
              <div style="font-weight:600; font-size:0.88rem;">${esc(u.display_name)}</div>
              <div style="font-size:0.75rem; color:var(--text-muted);">가입일: ${esc(u.joined_date)}</div>
            </div>
          </div>
          <span class="badge badge-orange">30일 ${u.recent_minutes}분</span>
        </div>
      `).join('');

    document.getElementById('admCurDormantList').innerHTML = !data.current_dormant.length
      ? '<div class="empty-state">현재 휴면 상태인 유저가 없습니다.</div>'
      : data.current_dormant.slice(0, 80).map(u => `
        <div class="mini-row">
          <div style="display:flex; align-items:center; gap:8px; cursor:pointer;" onclick="openProfileModal('${esc(u.user_id)}')">
            <img class="avatar" src="${esc(u.avatar_url)}" alt="">
            <span style="font-weight:600; font-size:0.88rem;">${esc(u.display_name)}</span>
          </div>
          <div style="display:flex; align-items:center; gap:6px;">
            <span class="badge">30일 ${u.recent_minutes}분</span>
            <button class="btn btn-sm btn-success" onclick="restoreSingleDormant('${esc(u.user_id)}','${esc(u.display_name).replace(/'/g, "\\'")}')">🔓 해제</button>
          </div>
        </div>
      `).join('');

    cachedInactive = data.inactive_14d;
    renderInactiveList();
  }

  let leftTimer;
  document.getElementById('leftSearch').addEventListener('input', () => { clearTimeout(leftTimer); leftTimer = setTimeout(loadLeftUsers, 220); });

  async function loadLeftUsers() {
    const q = document.getElementById('leftSearch').value.trim();
    const res = await fetch('/api/admin/left_users?q=' + encodeURIComponent(q));
    if (!res.ok) return;
    const data = await res.json();
    const el = document.getElementById('admLeftList');
    if (!data.items.length) { el.innerHTML = '<div class="empty-state">저장된 퇴장 유저 기록이 없습니다.</div>'; return; }
    el.innerHTML = data.items.slice(0, 40).map(u => `
      <div class="session-card">
        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;">
          <strong>🚪 유저 ID: ${esc(u.user_id)}</strong>
          <span class="badge">최근 대화 ${u.last_messages.length}건</span>
        </div>
        ${u.last_application ? `<div style="font-size:0.82rem; background:rgba(11,15,25,0.6); padding:9px 11px; border-radius:8px; margin-bottom:8px; white-space:pre-wrap; color:#dbeafe;"><strong>📋 가입 신청서</strong>\n${esc(u.last_application)}</div>` : ''}
        ${u.last_messages.length ? `<div style="font-size:0.8rem; color:var(--text-sub);">${u.last_messages.map(m => `• [#${esc(m.channel)}] ${esc(m.content)}`).join('<br>')}</div>` : '<div style="font-size:0.78rem; color:var(--text-muted);">저장된 최근 대화 없음</div>'}
      </div>
    `).join('');
  }

  // Hall of Fame & Suggestions
  async function loadHallOfFame() {
    const res = await fetch('/api/hall_of_fame');
    const data = await res.json();
    document.getElementById('hofMonthLabel').textContent = data.month_label || '-';

    const podium = document.getElementById('hofPodium');
    if (!data.all_time_top.length) {
      podium.innerHTML = '<div class="empty-state" style="grid-column:1/-1;">아직 누적 음성 기록이 없습니다.</div>';
    } else {
      const order = [];
      if (data.all_time_top[1]) order.push({ ...data.all_time_top[1], cls: 'podium-2', crown: '🥈 2위' });
      if (data.all_time_top[0]) order.push({ ...data.all_time_top[0], cls: 'podium-1', crown: '👑 1위' });
      if (data.all_time_top[2]) order.push({ ...data.all_time_top[2], cls: 'podium-3', crown: '🥉 3위' });
      podium.innerHTML = order.map(u => `
        <div class="podium-card ${u.cls}" onclick="openProfileModal('${esc(u.user_id)}')">
          <div style="font-size:1.05rem; font-weight:800; margin-bottom:4px;">${u.crown}</div>
          <img class="podium-avatar" src="${esc(u.avatar_url)}" alt="">
          <div style="font-size:1.05rem; font-weight:700; margin-bottom:4px;">${esc(u.display_name)}</div>
          <div style="font-size:0.9rem; color:#fde68a; font-weight:700;">${esc(u.time_text)}</div>
        </div>
      `).join('');
    }

    const mEl = document.getElementById('hofMonthList');
    const medals = ['🥇', '🥈', '🥉'];
    mEl.innerHTML = !data.month_top.length
      ? '<div class="empty-state">이번 달 활동 기록이 없습니다.</div>'
      : data.month_top.map((u, i) => `
        <div class="rank-row">
          <div class="rank-num">${medals[i] || u.rank}</div>
          <div class="rank-user" onclick="openProfileModal('${esc(u.user_id)}')">
            <img class="avatar-md" src="${esc(u.avatar_url)}" alt="">
            <div class="rank-name clickable-user">${esc(u.display_name)}</div>
          </div>
          <div class="rank-time">${esc(u.time_text)}</div>
        </div>
      `).join('');

    const dEl = document.getElementById('hofDuoList');
    dEl.innerHTML = !data.duos.length
      ? '<div class="empty-state">최근 90일 내 2인 이상 파티 기록이 없습니다.</div>'
      : data.duos.map((d, i) => `
        <div class="rank-row">
          <div class="rank-num">${medals[i] || (i + 1)}</div>
          <div style="font-weight:700; font-size:0.9rem;">${esc(d.a)} <span style="color:#f472b6;">♥</span> ${esc(d.b)}</div>
          <span class="badge badge-teal">${d.count}회 · ${d.minutes}분</span>
        </div>
      `).join('');

    const kEl = document.getElementById('hofPartyKings');
    kEl.innerHTML = !data.party_kings.length
      ? '<div class="empty-state">최근 90일 파티 참여 기록이 없습니다.</div>'
      : data.party_kings.map((k, i) => `
        <div class="rank-row">
          <div class="rank-num">${medals[i] || (i + 1)}</div>
          <div style="font-weight:700; font-size:0.92rem;">${esc(k.name)}</div>
          <span class="badge badge-blue">${k.count}회 참여 · ${k.minutes}분</span>
        </div>
      `).join('');
  }

  async function submitSuggestion(e) {
    e.preventDefault();
    const category = document.getElementById('sugCategory').value;
    const title = document.getElementById('sugTitle').value.trim();
    const content = document.getElementById('sugContent').value.trim();
    const btn = document.getElementById('btnSubmitSug');
    btn.disabled = true; btn.textContent = '⏳ 전송 중...';
    try {
      const res = await fetch('/api/suggestions', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ category, title, content })
      });
      const d = await res.json();
      if (res.ok) {
        document.getElementById('sugTitle').value = '';
        document.getElementById('sugContent').value = '';
        showToast('✅ ' + d.message);
      } else {
        showToast('❌ ' + (d.error || '제출 실패'));
      }
    } finally {
      btn.disabled = false; btn.textContent = '📨 익명으로 제출하기';
    }
  }

  async function loadAdminSuggestions() {
    const res = await fetch('/api/admin/suggestions');
    if (!res.ok) return;
    const data = await res.json();
    document.getElementById('admSugBadge').textContent = `미확인 ${data.unread_count}건 / 전체 ${data.items.length}건`;
    const el = document.getElementById('admSugList');
    if (!data.items.length) { el.innerHTML = '<div class="empty-state">접수된 익명 건의가 없습니다.</div>'; return; }
    el.innerHTML = data.items.map(s => `
      <div class="session-card" style="${s.status === 'unread' ? 'border-color:rgba(88,101,242,0.5);' : 'opacity:0.78;'}">
        <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; margin-bottom:6px; flex-wrap:wrap;">
          <div>
            <span class="badge ${s.status === 'unread' ? 'badge-blue' : ''}">${esc(s.category)}</span>
            <strong style="margin-left:6px;">${esc(s.title)}</strong>
            ${s.status === 'unread' ? '<span class="badge badge-orange" style="margin-left:4px;">NEW</span>' : '<span class="badge badge-green" style="margin-left:4px;">확인됨</span>'}
          </div>
          <span style="font-size:0.75rem; color:var(--text-muted);">${esc(s.created_at)}</span>
        </div>
        <div style="font-size:0.85rem; color:#e2e8f0; white-space:pre-wrap; margin-bottom:10px;">${esc(s.content)}</div>
        <div style="display:flex; gap:6px; justify-content:flex-end;">
          ${s.status === 'unread' ? `<button class="btn btn-sm btn-success" onclick="markSugRead(${s.id})">✅ 확인 처리</button>` : ''}
          <button class="btn btn-sm btn-danger" onclick="deleteSug(${s.id})">🗑️ 삭제</button>
        </div>
      </div>
    `).join('');
  }

  async function markSugRead(id) {
    const res = await fetch(`/api/admin/suggestions/${id}/read`, { method: 'POST' });
    if (res.ok) { showToast('✅ 확인 처리되었습니다.'); loadAdminSuggestions(); }
  }
  async function deleteSug(id) {
    if (!confirm('이 건의 내역을 삭제할까요?')) return;
    const res = await fetch(`/api/admin/suggestions/${id}`, { method: 'DELETE' });
    if (res.ok) { showToast('🗑️ 삭제되었습니다.'); loadAdminSuggestions(); }
  }

  // Init
  loadNotices();
  loadOverview();
  fetch('/api/admin/status').then(r => r.json()).then(d => {
    isAdmin = !!d.authenticated;
    document.getElementById('adminTabBtn').textContent = isAdmin ? '🔓 관리자 페이지' : '🔒 관리자 페이지';
  }).catch(() => {});

  setInterval(() => {
    if (currentTab === 'overview') { loadOverview(); loadNotices(); }
  }, 30000);
</script>
</body>
</html>
"""
