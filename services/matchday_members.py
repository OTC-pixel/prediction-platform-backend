"""
Other members' predictions for a matchday -- visible to every member, but
ONLY once predictions have closed for that matchday.

"Closed" uses the same rule as editing (the whole matchday locks 1 hour
before its FIRST kickoff), so this list can never open earlier than the
point at which nobody can change their picks any more. Hiding is enforced
here, on the server: until then the response contains no predictions at all,
so nothing can be copied by reading the network traffic.

One deliberate difference from the edit lock: the edit lock fails CLOSED for
editing (a matchday with no readable kickoff counts as locked). For revealing
other people's picks that same behaviour would be the unsafe direction, so
here an unreadable or missing kickoff time means "not closed, show nothing".
"""
from datetime import datetime, timedelta, timezone

from db import get_db
from services.predictions import safe_val

CLOSE_BEFORE_FIRST_KICKOFF = timedelta(hours=1)   # keep in step with _is_matchday_locked


def _parse_kickoff(value):
    """A timezone-aware datetime, or None if it can't be read."""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        s = value.strip()
        if s.endswith(" UTC"):
            s = s[:-4] + "+00:00"
        elif s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
    else:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def predictions_closed(fixtures, now=None):
    """True only when there are fixtures, EVERY kickoff time is readable,
    and the matchday deadline (first kickoff minus 1 hour) has passed."""
    if not fixtures:
        return False
    kickoffs = [_parse_kickoff(safe_val(f, 3, "kickoff_time")) for f in fixtures]
    if any(k is None for k in kickoffs):
        return False
    now = now or datetime.now(timezone.utc)
    return now > min(kickoffs) - CLOSE_BEFORE_FIRST_KICKOFF


def get_matchday_members_predictions(matchday, viewer_user_id):
    """Everyone else's picks for a closed matchday, best rank first.

    Returns {"matchday", "closed", "members": [...]}. While the matchday is
    still open, `members` is always empty. Only approved members who made at
    least one prediction are listed, and never the viewer (they already have
    their own card). A fixture a member did not predict shows no prediction;
    its final score still comes from the fixture so the row reads properly.
    """
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT fixture_id, home_team, away_team, kickoff_time, result
            FROM fixtures WHERE matchday = %s
            ORDER BY kickoff_time, fixture_id
            """,
            (matchday,),
        )
        fixtures = cur.fetchall()

        if not predictions_closed(fixtures):
            return {"matchday": matchday, "closed": False, "members": []}

        cur.execute(
            """
            SELECT p.user_id, p.fixture_id, p.predicted_result, p.final_result, p.points_awarded,
                   COALESCE(NULLIF(u.full_name, ''), u.username) AS name
            FROM predictions p
            JOIN fixtures f ON f.fixture_id = p.fixture_id
            JOIN users u ON u.id = p.user_id
            WHERE f.matchday = %s AND p.user_id <> %s AND u.is_approved::int = 1
            """,
            (matchday, viewer_user_id),
        )
        rows = cur.fetchall()

    by_user = {}
    for r in rows:
        entry = by_user.setdefault(r["user_id"], {"name": r["name"], "picks": {}})
        entry["picks"][r["fixture_id"]] = r

    members = []
    for user_id, entry in by_user.items():
        out_fixtures = []
        total = 0
        for f in fixtures:
            p = entry["picks"].get(f["fixture_id"])
            points = int((p["points_awarded"] if p else 0) or 0)
            total += points
            out_fixtures.append({
                "fixture_id": f["fixture_id"],
                "home_team": f["home_team"],
                "away_team": f["away_team"],
                "kickoff_time": f["kickoff_time"],
                "predicted_result": p["predicted_result"] if p else None,
                "final_result": (p["final_result"] if p else None) or f["result"],
                "points": points,
            })
        members.append({"user_id": user_id, "name": entry["name"],
                        "total_points": total, "fixtures": out_fixtures})

    # Same ranking rule as the matchday leaderboard: ties share a rank.
    for m in members:
        m["rank"] = 1 + sum(1 for o in members if o["total_points"] > m["total_points"])
    members.sort(key=lambda m: (m["rank"], (m["name"] or "").lower()))

    return {"matchday": matchday, "closed": True, "members": members}
