import asyncio
import calendar
import datetime
import hmac
import json
import os
import time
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


def _resolve_member_info(guild, user_id: int) -> dict:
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
    return {
        "user_id": str(user_id),
        "display_name": f"알수없음 ({user_id})",
        "username": str(user_id),
        "avatar_url": "https://cdn.discordapp.com/embed/avatars/0.png",
        "in_server": False,
    }


def register_dashboard_routes(app, ctx: dict):
    """
    호야 봇 Flask 앱에 실시간 웹 대시보드 페이지 및 API 라우트를 등록합니다.
    """
    app.secret_key = os.getenv("DASHBOARD_SECRET_KEY") or os.urandom(32)
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

    def get_primary_guild():
        bot = ctx["bot"]
        guilds = list(bot.guilds) if bot else []
        if not guilds:
            return None
        # 가장 멤버가 많은 서버를 대표 서버로 선택
        guilds.sort(key=lambda g: g.member_count or len(g.members), reverse=True)
        return guilds[0]

    def get_admin_password() -> str:
        return os.getenv("DASHBOARD_PASSWORD", "hoya1234")

    def is_admin_authenticated() -> bool:
        return bool(session.get("is_admin") is True)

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
        if game_filter in key_map:
            selected_ids = [key_map[game_filter]]
        else:
            selected_ids = list(target_threads.keys())

        games_output = []
        for tid in selected_ids:
            info = target_threads.get(tid, {"title": "닉네임", "name": "기타", "emoji": "📋"})
            cached_entry = roster_cache.get(tid)
            records = cached_entry["records"] if cached_entry else None
            cached_at = cached_entry["updated_at"] if cached_entry else 0

            # 캐시가 없거나 강제 새로고침 요청(최소 30초 쿨다운) 시 봇 이벤트 루프에서 안전 조회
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

    @app.route("/api/calendar", methods=["GET"])
    def api_calendar():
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
            participants = []
            try:
                p_raw = s.get("participants", "[]")
                participants = json.loads(p_raw) if isinstance(p_raw, str) else list(p_raw)
            except Exception:
                participants = []
            sessions_out.append({
                "session_id": s.get("session_id"),
                "channel_name": s.get("channel_name", ""),
                "category_name": s.get("category_name", ""),
                "creator_nick": s.get("creator_nick", ""),
                "status_message": s.get("status_message") or "",
                "start_time": (s.get("start_time") or "")[:5],
                "end_time": (s.get("end_time") or "")[:5] if s.get("end_time") else "진행 중",
                "duration_min": int(s.get("duration_min") or 0),
                "is_active": bool(s.get("is_active") == 1),
                "participants": participants,
            })

        first_weekday, days_in_month = calendar.monthrange(year, month)
        # calendar.monthrange는 월요일=0, 일요일=6 -> 일요일 시작(0)으로 변환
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

        # 1. 승인 대기 중인 휴면 해제 신청 목록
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

        # 2. 휴면 현황 (dry_run 분석 — 동기 함수로 직접 계산하여 이벤트 루프 블로킹 방지)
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
            joined_days = (today_date - join_date).days
            if joined_days < days_threshold:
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

        # 3. 2주(14일) 이상 미접속자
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


DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>호야 봇 • 실시간 서버 대시보드</title>
<link rel="preconnect" href="https://cdn.jsdelivr.net">
<link href="https://cdn.jsdelivr.net/gh/orioncactus/pretendard/dist/web/static/pretendard.css" rel="stylesheet">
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

  .container {
    max-width: 1200px;
    margin: 0 auto;
    padding: 20px 18px 60px;
  }

  /* Header */
  header {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    padding: 18px 22px;
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-radius: 20px;
    backdrop-filter: blur(16px);
    margin-bottom: 20px;
  }
  .brand {
    display: flex;
    align-items: center;
    gap: 14px;
  }
  .server-icon {
    width: 48px;
    height: 48px;
    border-radius: 14px;
    object-fit: cover;
    background: var(--accent-soft);
    display: flex;
    align-items: center;
    justify-content: center;
    font-size: 22px;
    border: 1px solid var(--border);
  }
  .brand h1 {
    font-size: 1.25rem;
    font-weight: 700;
    letter-spacing: -0.02em;
  }
  .brand-sub {
    display: flex;
    align-items: center;
    gap: 8px;
    font-size: 0.82rem;
    color: var(--text-sub);
    margin-top: 2px;
  }
  .live-dot {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: var(--green);
    box-shadow: 0 0 0 0 rgba(34, 197, 94, 0.6);
    animation: pulse 2s infinite;
  }
  @keyframes pulse {
    0% { box-shadow: 0 0 0 0 rgba(34, 197, 94, 0.6); }
    70% { box-shadow: 0 0 0 8px rgba(34, 197, 94, 0); }
    100% { box-shadow: 0 0 0 0 rgba(34, 197, 94, 0); }
  }
  .header-actions {
    display: flex;
    align-items: center;
    gap: 10px;
  }
  .btn {
    border: 1px solid var(--border);
    background: var(--bg-elevated);
    color: var(--text-main);
    padding: 8px 14px;
    border-radius: 10px;
    font-size: 0.86rem;
    font-weight: 600;
    cursor: pointer;
    transition: all 0.18s ease;
    font-family: inherit;
  }
  .btn:hover { border-color: var(--border-hover); transform: translateY(-1px); }
  .btn-primary { background: var(--accent); border-color: transparent; }
  .btn-primary:hover { background: #4752c4; }
  .btn-danger { background: rgba(239, 68, 68, 0.16); color: #fca5a5; border-color: rgba(239, 68, 68, 0.35); }

  /* Tabs */
  .tabs {
    display: flex;
    gap: 8px;
    overflow-x: auto;
    padding-bottom: 6px;
    margin-bottom: 22px;
    scrollbar-width: none;
  }
  .tabs::-webkit-scrollbar { display: none; }
  .tab-btn {
    flex: 0 0 auto;
    padding: 10px 18px;
    border-radius: 12px;
    border: 1px solid var(--border);
    background: var(--bg-card);
    color: var(--text-sub);
    font-size: 0.92rem;
    font-weight: 600;
    cursor: pointer;
    transition: all 0.2s ease;
    font-family: inherit;
  }
  .tab-btn:hover { color: var(--text-main); border-color: var(--border-hover); }
  .tab-btn.active {
    background: var(--accent);
    color: #fff;
    border-color: transparent;
    box-shadow: 0 6px 20px rgba(88, 101, 242, 0.32);
  }

  .tab-panel { display: none; animation: fadeIn 0.22s ease; }
  .tab-panel.active { display: block; }
  @keyframes fadeIn { from { opacity: 0; transform: translateY(4px); } to { opacity: 1; transform: translateY(0); } }

  /* KPI Grid */
  .kpi-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
    gap: 14px;
    margin-bottom: 22px;
  }
  .kpi-card {
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 18px 20px;
    backdrop-filter: blur(12px);
  }
  .kpi-label { font-size: 0.84rem; color: var(--text-sub); margin-bottom: 8px; display: flex; align-items: center; gap: 6px; }
  .kpi-value { font-size: 1.75rem; font-weight: 800; letter-spacing: -0.02em; }
  .kpi-sub { font-size: 0.78rem; color: var(--text-muted); margin-top: 4px; }

  /* Two column grid */
  .grid-2 {
    display: grid;
    grid-template-columns: 1.45fr 1fr;
    gap: 18px;
  }
  @media (max-width: 860px) { .grid-2 { grid-template-columns: 1fr; } }

  .card {
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 20px;
    backdrop-filter: blur(12px);
  }
  .card-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 10px;
    margin-bottom: 16px;
  }
  .card-title { font-size: 1.05rem; font-weight: 700; display: flex; align-items: center; gap: 8px; }

  /* Voice Channels */
  .vc-list { display: flex; flex-direction: column; gap: 12px; }
  .vc-item {
    background: var(--bg-elevated);
    border: 1px solid var(--border);
    border-radius: 13px;
    padding: 14px 16px;
  }
  .vc-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    margin-bottom: 10px;
  }
  .vc-name { font-weight: 700; font-size: 0.96rem; display: flex; align-items: center; gap: 8px; }
  .badge {
    display: inline-flex;
    align-items: center;
    gap: 4px;
    padding: 2px 9px;
    border-radius: 999px;
    font-size: 0.74rem;
    font-weight: 700;
    background: rgba(255, 255, 255, 0.08);
    color: var(--text-sub);
  }
  .badge-green { background: rgba(34, 197, 94, 0.16); color: #86efac; }
  .badge-orange { background: rgba(249, 158, 26, 0.16); color: #fdba74; }
  .badge-red { background: rgba(239, 68, 68, 0.16); color: #fca5a5; }
  .badge-blue { background: rgba(88, 101, 242, 0.22); color: #a5b4fc; }
  .badge-teal { background: rgba(10, 200, 185, 0.18); color: #5eead4; }

  .vc-members { display: flex; flex-wrap: wrap; gap: 8px; }
  .member-pill {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    background: rgba(11, 15, 25, 0.65);
    border: 1px solid var(--border);
    padding: 5px 10px 5px 6px;
    border-radius: 999px;
    font-size: 0.84rem;
  }
  .avatar {
    width: 24px;
    height: 24px;
    border-radius: 50%;
    object-fit: cover;
    background: #222;
  }
  .avatar-md { width: 32px; height: 32px; border-radius: 50%; object-fit: cover; }

  /* Controls */
  .controls {
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
    align-items: center;
    margin-bottom: 16px;
  }
  .input, .select {
    background: var(--bg-elevated);
    border: 1px solid var(--border);
    color: var(--text-main);
    padding: 9px 13px;
    border-radius: 10px;
    font-size: 0.88rem;
    font-family: inherit;
    outline: none;
  }
  .input:focus, .select:focus { border-color: var(--accent); }
  .input-search { min-width: 230px; flex: 1; max-width: 360px; }

  .chip-group { display: flex; flex-wrap: wrap; gap: 6px; }
  .chip {
    padding: 7px 13px;
    border-radius: 999px;
    border: 1px solid var(--border);
    background: var(--bg-elevated);
    color: var(--text-sub);
    font-size: 0.83rem;
    font-weight: 600;
    cursor: pointer;
    font-family: inherit;
    transition: all 0.15s;
  }
  .chip.active { background: var(--accent); color: #fff; border-color: transparent; }

  /* Ranking list */
  .rank-list { display: flex; flex-direction: column; gap: 8px; }
  .rank-row {
    display: grid;
    grid-template-columns: 44px 1fr auto;
    align-items: center;
    gap: 12px;
    padding: 11px 14px;
    background: var(--bg-elevated);
    border: 1px solid var(--border);
    border-radius: 12px;
  }
  .rank-num { font-weight: 800; font-size: 0.95rem; text-align: center; color: var(--text-sub); }
  .rank-user { display: flex; align-items: center; gap: 10px; min-width: 0; }
  .rank-name { font-weight: 600; font-size: 0.93rem; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .bar-wrap { width: 100%; height: 6px; background: rgba(255,255,255,0.06); border-radius: 999px; margin-top: 5px; overflow: hidden; }
  .bar-fill { height: 100%; border-radius: 999px; background: linear-gradient(90deg, #5865f2, #0ac8b9); }
  .rank-time { font-weight: 700; font-size: 0.9rem; color: #c7d2fe; white-space: nowrap; }

  /* Roster Grid */
  .roster-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(290px, 1fr));
    gap: 12px;
  }
  .roster-card {
    background: var(--bg-elevated);
    border: 1px solid var(--border);
    border-radius: 13px;
    padding: 14px;
    transition: border-color 0.15s;
  }
  .roster-card:hover { border-color: var(--border-hover); }
  .roster-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 10px; }
  .roster-user { display: flex; align-items: center; gap: 9px; font-weight: 700; font-size: 0.93rem; }
  .id-chips { display: flex; flex-wrap: wrap; gap: 6px; }
  .id-chip {
    background: rgba(11, 15, 25, 0.75);
    border: 1px solid rgba(255, 255, 255, 0.1);
    color: #e2e8f0;
    padding: 4px 10px;
    border-radius: 8px;
    font-size: 0.82rem;
    font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
    cursor: pointer;
    transition: all 0.15s;
  }
  .id-chip:hover { border-color: var(--teal); color: #5eead4; }

  /* Calendar */
  .cal-layout { display: grid; grid-template-columns: 1.05fr 1fr; gap: 18px; }
  @media (max-width: 860px) { .cal-layout { grid-template-columns: 1fr; } }
  .cal-grid { display: grid; grid-template-columns: repeat(7, 1fr); gap: 6px; }
  .cal-dow { text-align: center; font-size: 0.78rem; color: var(--text-muted); padding-bottom: 6px; font-weight: 700; }
  .cal-cell {
    aspect-ratio: 1 / 0.88;
    background: var(--bg-elevated);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 6px;
    display: flex;
    flex-direction: column;
    justify-content: space-between;
    cursor: pointer;
    transition: all 0.15s;
  }
  .cal-cell:hover { border-color: var(--border-hover); }
  .cal-cell.empty { background: transparent; border-color: transparent; cursor: default; }
  .cal-cell.selected { border-color: var(--accent); background: rgba(88, 101, 242, 0.22); }
  .cal-cell.today .cal-day { color: #93c5fd; font-weight: 800; }
  .cal-day { font-size: 0.84rem; font-weight: 600; }
  .cal-count { align-self: flex-end; font-size: 0.7rem; padding: 1px 6px; border-radius: 999px; background: rgba(10, 200, 185, 0.22); color: #5eead4; font-weight: 700; }

  .session-card {
    background: var(--bg-elevated);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 14px;
    margin-bottom: 10px;
  }

  /* Admin Login & Lists */
  .login-box {
    max-width: 400px;
    margin: 40px auto;
    text-align: center;
    padding: 32px 26px;
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-radius: 20px;
  }
  .login-box h2 { font-size: 1.25rem; margin-bottom: 8px; }
  .login-box p { font-size: 0.88rem; color: var(--text-sub); margin-bottom: 20px; }
  .login-form { display: flex; flex-direction: column; gap: 10px; }
  .error-text { color: #fca5a5; font-size: 0.84rem; min-height: 20px; }

  .admin-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 16px; }
  .mini-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    padding: 10px 12px;
    background: var(--bg-elevated);
    border: 1px solid var(--border);
    border-radius: 10px;
    margin-bottom: 8px;
  }
  .empty-state { text-align: center; padding: 28px 12px; color: var(--text-muted); font-size: 0.9rem; }

  /* Toast */
  .toast {
    position: fixed;
    bottom: 24px;
    right: 24px;
    background: #1e293b;
    color: #fff;
    border: 1px solid rgba(10, 200, 185, 0.45);
    padding: 10px 16px;
    border-radius: 12px;
    font-size: 0.86rem;
    font-weight: 600;
    box-shadow: 0 10px 30px rgba(0, 0, 0, 0.45);
    opacity: 0;
    transform: translateY(10px);
    transition: all 0.2s;
    pointer-events: none;
    z-index: 999;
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

  <nav class="tabs">
    <button class="tab-btn active" data-tab="overview">🏠 실시간 현황</button>
    <button class="tab-btn" data-tab="rankings">🏆 음성 랭킹</button>
    <button class="tab-btn" data-tab="rosters">🎮 게임 닉네임</button>
    <button class="tab-btn" data-tab="calendar">📅 파티 캘린더</button>
    <button class="tab-btn" data-tab="admin" id="adminTabBtn">🔒 휴면·미접속 관리</button>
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
          <span class="badge badge-green">30초마다 자동 갱신</span>
        </div>
        <div id="voiceChannelList" class="vc-list">
          <div class="empty-state">불러오는 중...</div>
        </div>
      </div>

      <div class="card">
        <div class="card-header">
          <div class="card-title">🔥 오늘의 음성 TOP 5</div>
        </div>
        <div id="todayTopList" class="rank-list">
          <div class="empty-state">불러오는 중...</div>
        </div>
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
        <input id="rankSearch" class="input input-search" type="text" placeholder="🔍 닉네임 검색...">
      </div>
      <div id="rankingList" class="rank-list">
        <div class="empty-state">불러오는 중...</div>
      </div>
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
        <input id="rosterSearch" class="input input-search" type="text" placeholder="🔍 서버 닉네임 또는 게임 아이디 검색 (클릭 시 복사)">
      </div>
      <div id="rosterContainer">
        <div class="empty-state">불러오는 중...</div>
      </div>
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
        <div class="card-header">
          <div class="card-title" id="calSelectedTitle">📅 선택 날짜 파티 기록</div>
        </div>
        <div id="calSessions">
          <div class="empty-state">날짜를 선택하세요.</div>
        </div>
      </div>
    </div>
  </section>

  <!-- 5. 휴면·미접속 관리 (관리자 전용) -->
  <section id="tab-admin" class="tab-panel">
    <div id="adminLoginBox" class="login-box">
      <div style="font-size:2.2rem; margin-bottom:10px;">🔐</div>
      <h2>관리자 전용 구역</h2>
      <p>휴면 현황 및 2주 이상 미접속자 명단은 관리자 비밀번호 인증 후 열람할 수 있습니다.</p>
      <form class="login-form" onsubmit="submitAdminLogin(event)">
        <input id="adminPasswordInput" class="input" type="password" placeholder="관리자 비밀번호 입력" required>
        <button class="btn btn-primary" type="submit">로그인</button>
        <div id="adminLoginError" class="error-text"></div>
      </form>
    </div>

    <div id="adminContent" style="display:none;">
      <div class="card" style="margin-bottom:16px;">
        <div class="card-header" style="margin-bottom:0;">
          <div class="card-title">🛡️ 휴면 · 미접속 통합 관리</div>
          <div style="display:flex; gap:8px; align-items:center;">
            <span class="badge badge-green">관리자 인증됨</span>
            <button class="btn btn-danger" onclick="logoutAdmin()">로그아웃</button>
          </div>
        </div>
      </div>

      <div class="kpi-grid">
        <div class="kpi-card">
          <div class="kpi-label">📩 휴면 해제 신청 대기</div>
          <div class="kpi-value" id="admPendingCnt" style="color:#93c5fd;">-</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">⬇️ 휴면 전환 예정</div>
          <div class="kpi-value" id="admToDormantCnt" style="color:#fdba74;">-</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">💤 현재 휴면 인원</div>
          <div class="kpi-value" id="admCurDormantCnt" style="color:#cbd5e1;">-</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">🚨 2주(14일)+ 미접속</div>
          <div class="kpi-value" id="admInactiveCnt" style="color:#fca5a5;">-</div>
        </div>
      </div>

      <div class="admin-grid">
        <div class="card">
          <div class="card-header"><div class="card-title">📩 휴면 해제 신청 대기</div></div>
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
    </div>
  </section>
</div>

<div id="toast" class="toast">복사되었습니다!</div>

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

  function esc(str) {
    return String(str ?? '').replace(/[&<>"']/g, s => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[s]));
  }

  function showToast(msg) {
    const t = document.getElementById('toast');
    t.textContent = msg;
    t.classList.add('show');
    setTimeout(() => t.classList.remove('show'), 1800);
  }

  function copyText(text) {
    if (navigator.clipboard) {
      navigator.clipboard.writeText(text).then(() => showToast(`📋 "${text}" 복사 완료!`));
    }
  }

  // Tab switching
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
    if (currentTab === 'overview') loadOverview();
    else if (currentTab === 'rankings') loadRankings();
    else if (currentTab === 'rosters') loadRosters(false);
    else if (currentTab === 'calendar') loadCalendar();
    else if (currentTab === 'admin') checkAdminAndLoad();
  }

  // 1. Overview
  async function loadOverview() {
    try {
      const res = await fetch('/api/overview');
      const data = await res.json();
      document.getElementById('serverName').textContent = data.server_name || '호야 봇 대시보드';
      document.getElementById('updatedAt').textContent = `업데이트 ${data.updated_at}`;
      if (data.server_icon) {
        document.getElementById('serverIconWrap').innerHTML = `<img src="${esc(data.server_icon)}" class="server-icon" alt="icon">`;
      }
      document.getElementById('kpiTotalMembers').textContent = `${data.stats.total_members}명`;
      document.getElementById('kpiVoiceActive').textContent = `${data.stats.voice_active_count}명`;
      document.getElementById('kpiActiveChannels').textContent = `활성 음성방 ${data.stats.active_channels_count}개`;
      document.getElementById('kpiTodayTime').textContent = data.stats.today_total_text;
      document.getElementById('kpiDormantCount').textContent = `${data.stats.dormant_count}명`;

      const vcList = document.getElementById('voiceChannelList');
      if (!data.voice_channels.length) {
        vcList.innerHTML = '<div class="empty-state">현재 음성 채널에 접속 중인 멤버가 없습니다.</div>';
      } else {
        vcList.innerHTML = data.voice_channels.map(vc => `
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
                <div class="member-pill">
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
      }

      const topList = document.getElementById('todayTopList');
      if (!data.today_top.length) {
        topList.innerHTML = '<div class="empty-state">오늘 기록된 음성 활동이 아직 없습니다.</div>';
      } else {
        const medals = ['🥇', '🥈', '🥉', '4', '5'];
        topList.innerHTML = data.today_top.map((item, i) => `
          <div class="rank-row">
            <div class="rank-num">${medals[i] || item.rank}</div>
            <div class="rank-user">
              <img class="avatar-md" src="${esc(item.avatar_url)}" alt="">
              <div class="rank-name">${esc(item.display_name)}</div>
            </div>
            <div class="rank-time">${esc(item.time_text)}</div>
          </div>
        `).join('');
      }
    } catch (e) {
      console.error(e);
    }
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
  document.getElementById('monthSelect').addEventListener('change', e => {
    selectedMonth = e.target.value;
    loadRankings();
  });
  let rankTimer;
  document.getElementById('rankSearch').addEventListener('input', () => {
    clearTimeout(rankTimer);
    rankTimer = setTimeout(loadRankings, 200);
  });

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
    if (data.selected_month) {
      sel.value = data.selected_month;
      selectedMonth = data.selected_month;
    }

    document.getElementById('rankingSummary').textContent = `${data.period_label} · ${data.total_users}명 · 총 ${data.total_time_text}`;
    const list = document.getElementById('rankingList');
    if (!data.items.length) {
      list.innerHTML = '<div class="empty-state">표시할 음성 랭킹 기록이 없습니다.</div>';
      return;
    }
    list.innerHTML = data.items.map(item => {
      const medal = item.rank === 1 ? '🥇' : item.rank === 2 ? '🥈' : item.rank === 3 ? '🥉' : `${item.rank}`;
      return `
        <div class="rank-row">
          <div class="rank-num">${medal}</div>
          <div class="rank-user">
            <img class="avatar-md" src="${esc(item.avatar_url)}" alt="">
            <div style="flex:1; min-width:0;">
              <div class="rank-name">${esc(item.display_name)} ${!item.in_server ? '<span class="badge">퇴장</span>' : ''}</div>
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
  document.getElementById('rosterSearch').addEventListener('input', () => {
    clearTimeout(rosterTimer);
    rosterTimer = setTimeout(() => loadRosters(false), 200);
  });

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
                  <div class="roster-user">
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

  function selectCalDate(dateStr) {
    calSelectedDate = dateStr;
    loadCalendar();
  }

  async function loadCalendar() {
    const params = new URLSearchParams({ year: calYear, month: calMonth });
    if (calSelectedDate) params.set('date', calSelectedDate);
    const res = await fetch('/api/calendar?' + params.toString());
    const data = await res.json();

    calYear = data.year;
    calMonth = data.month;
    calSelectedDate = data.selected_date;
    document.getElementById('calTitle').textContent = `${data.year}년 ${data.month}월`;
    document.getElementById('calSelectedTitle').textContent = `📅 ${data.selected_date} 파티 기록 (${data.sessions.length}건)`;

    let cells = '';
    for (let i = 0; i < data.first_weekday_sun0; i++) {
      cells += '<div class="cal-cell empty"></div>';
    }
    for (let d = 1; d <= data.days_in_month; d++) {
      const ds = `${data.year}-${String(data.month).padStart(2, '0')}-${String(d).padStart(2, '0')}`;
      const cnt = data.date_counts[ds] || 0;
      const cls = [
        'cal-cell',
        ds === data.selected_date ? 'selected' : '',
        ds === data.today_str ? 'today' : ''
      ].join(' ');
      cells += `
        <div class="${cls}" onclick="selectCalDate('${ds}')">
          <span class="cal-day">${d}</span>
          ${cnt > 0 ? `<span class="cal-count">${cnt}건</span>` : ''}
        </div>
      `;
    }
    document.getElementById('calGrid').innerHTML = cells;

    const sessDiv = document.getElementById('calSessions');
    if (!data.sessions.length) {
      sessDiv.innerHTML = '<div class="empty-state">이 날짜에는 기록된 게임 파티(5분 초과)가 없습니다.</div>';
    } else {
      sessDiv.innerHTML = data.sessions.map(s => `
        <div class="session-card">
          <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; margin-bottom:6px;">
            <strong>🔊 ${esc(s.channel_name)}</strong>
            ${s.is_active ? '<span class="badge badge-green">LIVE 진행 중</span>' : `<span class="badge badge-blue">${s.duration_min}분</span>`}
          </div>
          <div style="font-size:0.82rem; color:var(--text-sub); margin-bottom:8px;">
            ${esc(s.category_name)} · 방장: <strong>${esc(s.creator_nick)}</strong> · ${esc(s.start_time)} ~ ${esc(s.end_time)}
            ${s.status_message ? `<br>💬 ${esc(s.status_message)}` : ''}
          </div>
          <div style="display:flex; flex-wrap:wrap; gap:6px;">
            ${s.participants.map(p => `<span class="badge">${esc(p)}</span>`).join('')}
          </div>
        </div>
      `).join('');
    }
  }

  // 5. Admin Tab
  async function checkAdminAndLoad() {
    const res = await fetch('/api/admin/status');
    const data = await res.json();
    isAdmin = !!data.authenticated;
    document.getElementById('adminTabBtn').textContent = isAdmin ? '🔓 휴면·미접속 관리' : '🔒 휴면·미접속 관리';
    document.getElementById('adminLoginBox').style.display = isAdmin ? 'none' : 'block';
    document.getElementById('adminContent').style.display = isAdmin ? 'block' : 'none';
    if (isAdmin) loadAdminDormant();
  }

  async function submitAdminLogin(e) {
    e.preventDefault();
    const pw = document.getElementById('adminPasswordInput').value;
    const errEl = document.getElementById('adminLoginError');
    errEl.textContent = '';
    const res = await fetch('/api/admin/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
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

  document.getElementById('inactiveSearch').addEventListener('input', renderInactiveList);

  function renderInactiveList() {
    const q = document.getElementById('inactiveSearch').value.trim().toLowerCase();
    const filtered = cachedInactive.filter(u => !q || u.display_name.toLowerCase().includes(q));
    const el = document.getElementById('admInactiveList');
    if (!filtered.length) {
      el.innerHTML = '<div class="empty-state">해당하는 2주 이상 미접속자가 없습니다.</div>';
      return;
    }
    el.innerHTML = filtered.slice(0, 80).map(u => `
      <div class="mini-row">
        <div style="display:flex; align-items:center; gap:8px;">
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

    const pEl = document.getElementById('admPendingList');
    pEl.innerHTML = !data.pending_requests.length
      ? '<div class="empty-state">승인 대기 중인 신청이 없습니다.</div>'
      : data.pending_requests.map(r => `
        <div class="session-card">
          <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;">
            <div style="display:flex; align-items:center; gap:8px;">
              <img class="avatar" src="${esc(r.avatar_url)}" alt="">
              <strong>${esc(r.display_name)}</strong>
            </div>
            <span class="badge badge-blue">최근 30일 ${r.recent_minutes}분</span>
          </div>
          <div style="font-size:0.84rem; color:#e2e8f0; margin-bottom:4px;">📝 ${esc(r.reason)}</div>
          <div style="font-size:0.74rem; color:var(--text-muted);">신청 시각: ${esc(r.created_at)} · 디스코드 관리자 채널에서 승인/거절</div>
        </div>
      `).join('');

    const tdEl = document.getElementById('admToDormantList');
    tdEl.innerHTML = !data.to_dormant.length
      ? '<div class="empty-state">새로 휴면 전환될 예정 유저가 없습니다.</div>'
      : data.to_dormant.slice(0, 60).map(u => `
        <div class="mini-row">
          <div style="display:flex; align-items:center; gap:8px;">
            <img class="avatar" src="${esc(u.avatar_url)}" alt="">
            <div>
              <div style="font-weight:600; font-size:0.88rem;">${esc(u.display_name)}</div>
              <div style="font-size:0.75rem; color:var(--text-muted);">가입일: ${esc(u.joined_date)}</div>
            </div>
          </div>
          <span class="badge badge-orange">30일 ${u.recent_minutes}분</span>
        </div>
      `).join('');

    const cdEl = document.getElementById('admCurDormantList');
    cdEl.innerHTML = !data.current_dormant.length
      ? '<div class="empty-state">현재 휴면 상태인 유저가 없습니다.</div>'
      : data.current_dormant.slice(0, 80).map(u => `
        <div class="mini-row">
          <div style="display:flex; align-items:center; gap:8px;">
            <img class="avatar" src="${esc(u.avatar_url)}" alt="">
            <span style="font-weight:600; font-size:0.88rem;">${esc(u.display_name)}</span>
          </div>
          <span class="badge">30일 ${u.recent_minutes}분</span>
        </div>
      `).join('');

    cachedInactive = data.inactive_14d;
    renderInactiveList();
  }

  // Initial load & 30s live auto-refresh on overview
  loadOverview();
  fetch('/api/admin/status').then(r => r.json()).then(d => {
    isAdmin = !!d.authenticated;
    document.getElementById('adminTabBtn').textContent = isAdmin ? '🔓 휴면·미접속 관리' : '🔒 휴면·미접속 관리';
  }).catch(() => {});

  setInterval(() => {
    if (currentTab === 'overview') loadOverview();
  }, 30000);
</script>
</body>
</html>
"""
