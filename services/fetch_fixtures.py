import os
import logging
from db import get_db

import requests
from datetime import datetime, timedelta, timezone
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

BBC_API_BASE = "https://web-cdn.api.bbci.co.uk/wc-poll-data/container/sport-data-scores-fixtures"

# Ordered preference for Big 8 teams
BIG_EIGHT_ORDER = [
    "Manchester United", "Arsenal", "Liverpool", "Chelsea",
    "Manchester City", "Tottenham Hotspur", "Aston Villa", "Newcastle United"
]

# Status / label values that mean the fixture must not be saved
VOID_STATUSES = {"Postponed", "Suspended", "Cancelled", "Canceled", "Abandoned"}
VOID_LABEL_MARKERS = ("postponed", "suspended", "cancelled", "canceled", "abandoned")


def is_postponed_or_void_event(event) -> bool:
    """
    Return True if the BBC event is postponed / suspended / cancelled
    and must never be saved into a matchday.
    """
    status = (event.get("status") or "").strip()
    if status in VOID_STATUSES:
        return True

    for field in ("periodLabel", "statusComment"):
        val = event.get(field) or {}
        if isinstance(val, dict):
            val = val.get("value") or ""
        val = str(val).lower()
        if any(m in val for m in VOID_LABEL_MARKERS):
            return True

    return False


def get_last_kickoff_time():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT MAX(kickoff_time) AS max_kickoff FROM fixtures")
    row = cursor.fetchone()

    last_time = row['max_kickoff'] if row and row['max_kickoff'] else None
    return datetime.fromisoformat(last_time) if last_time else None


def fetch_bbc_fixtures_for_day(date_str):
    url = (
        f"{BBC_API_BASE}?selectedStartDate={date_str}"
        f"&selectedEndDate={date_str}"
        f"&todayDate={datetime.today().strftime('%Y-%m-%d')}"
        "&urn=urn%3Abbc%3Asportsdata%3Afootball%3Atournament-collection%3Acollated"
    )

    res = requests.get(url, timeout=12)
    if res.status_code != 200:
        return []

    try:
        data = res.json()
        events = []
        for group in data.get("eventGroups", []):
            if group.get("displayLabel") == "Premier League":
                for sec in group.get("secondaryGroups", []):
                    events.extend(sec.get("events", []))
        return events
    except Exception as e:
        logger.warning("JSON parse error: %s", e)
        return []


def fetch_upcoming_pl_fixtures(days_ahead=21):
    """
    Fetch all Premier League fixtures for the next `days_ahead` days.
    Skips postponed / suspended / cancelled events and anything already kicked off.
    Returns a list of normalised fixture dicts sorted by kickoff.
    """
    now = datetime.now(timezone.utc)
    collected = []
    seen_ids = set()

    for offset in range(0, days_ahead + 1):
        target = now + timedelta(days=offset)
        date_str = target.strftime("%Y-%m-%d")
        events = fetch_bbc_fixtures_for_day(date_str)

        for ev in events:
            try:
                # Never save a postponed / void fixture
                if is_postponed_or_void_event(ev):
                    logger.info(
                        "Skipping postponed/void event: %s vs %s (status=%s)",
                        ev.get("home", {}).get("fullName"),
                        ev.get("away", {}).get("fullName"),
                        ev.get("status"),
                    )
                    continue

                # Only accept properly scheduled upcoming games
                if (ev.get("status") or "").strip() != "PreEvent":
                    continue

                eid = ev.get("id")
                if not eid or eid in seen_ids:
                    continue
                seen_ids.add(eid)

                home = ev["home"]["fullName"]
                away = ev["away"]["fullName"]
                kickoff = ev["startDateTime"]

                kickoff_dt = datetime.fromisoformat(kickoff.replace("Z", "+00:00"))
                if kickoff_dt <= now:
                    continue

                collected.append({
                    "id": eid,
                    "home": home,
                    "away": away,
                    "kickoff": kickoff,
                    "kickoff_dt": kickoff_dt,
                })
            except (KeyError, ValueError, TypeError):
                continue

    collected.sort(key=lambda f: f["kickoff_dt"])
    return collected


def group_into_clusters(fixtures, max_gap_days=1):
    """
    Split fixtures into temporal clusters.
    A new cluster starts when the gap between consecutive fixtures
    is greater than max_gap_days calendar days.
    """
    if not fixtures:
        return []

    clusters = []
    current = [fixtures[0]]

    for fix in fixtures[1:]:
        prev_date = current[-1]["kickoff_dt"].date()
        curr_date = fix["kickoff_dt"].date()
        gap = (curr_date - prev_date).days

        if gap > max_gap_days:
            clusters.append(current)
            current = [fix]
        else:
            current.append(fix)

    clusters.append(current)
    return clusters


def filter_priority_fixtures(fixtures):
    """
    Apply Big 8 preference order and return up to 6 fixtures.
    """
    def preference_score(fix):
        teams = [fix["home"], fix["away"]]
        for idx, team in enumerate(BIG_EIGHT_ORDER):
            if team in teams:
                return idx
        return len(BIG_EIGHT_ORDER) + 1  # non Big-8 go last

    sorted_fixtures = sorted(fixtures, key=preference_score)
    return sorted_fixtures[:6]


def teams_are_unique(fixtures):
    """Return True if no team appears more than once."""
    teams = []
    for f in fixtures:
        teams.append(f["home"])
        teams.append(f["away"])
    return len(teams) == len(set(teams))


def collect_flexible_matchday_fixtures():
    """
    Main entry point for selecting the next matchday.

    Strategy:
    1. Fetch a wide window of upcoming PL fixtures (postponed already filtered out).
    2. Discard anything on or before the last stored kickoff.
    3. Group into temporal clusters (max_gap_days=1).
    4. Take the first cluster that has ≥ 8 fixtures and unique teams.
    5. Apply Big-8 priority and return the top 6.
    """
    last_kickoff = get_last_kickoff_time()
    all_upcoming = fetch_upcoming_pl_fixtures(days_ahead=21)

    if last_kickoff:
        all_upcoming = [
            f for f in all_upcoming
            if f["kickoff_dt"] > last_kickoff
        ]

    if not all_upcoming:
        logger.info("No upcoming Premier League fixtures found.")
        return []

    clusters = group_into_clusters(all_upcoming, max_gap_days=1)

    for cluster in clusters:
        if len(cluster) < 8:
            logger.debug(
                "Skipping small cluster of %d fixtures (%s → %s)",
                len(cluster),
                cluster[0]["kickoff_dt"].strftime("%Y-%m-%d"),
                cluster[-1]["kickoff_dt"].strftime("%Y-%m-%d"),
            )
            continue

        if not teams_are_unique(cluster):
            logger.warning(
                "Cluster has duplicate teams – skipping (%s → %s)",
                cluster[0]["kickoff_dt"].strftime("%Y-%m-%d"),
                cluster[-1]["kickoff_dt"].strftime("%Y-%m-%d"),
            )
            continue

        selected = filter_priority_fixtures(cluster)
        # Strict rule: we only save a full matchday of exactly 6 fixtures
        if len(selected) < 6:
            logger.info(
                "Cluster of %d produced only %d after priority filter – skipping",
                len(cluster), len(selected),
            )
            continue

        logger.info(
            "Selected cluster of %d fixtures (%s → %s) → returning top %d",
            len(cluster),
            cluster[0]["kickoff_dt"].strftime("%Y-%m-%d"),
            cluster[-1]["kickoff_dt"].strftime("%Y-%m-%d"),
            len(selected),
        )
        return selected

    logger.info("No suitable cluster (≥ 8 unique-team fixtures → top 6) found.")
    return []


def initialize_matchday_tracker():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) AS count FROM matchday_tracker WHERE id = 1")
    count = cursor.fetchone()["count"]

    if count == 0:
        now_str = datetime.now(timezone.utc).isoformat()
        cursor.execute(
            "INSERT INTO matchday_tracker (id, current_matchday, last_updated) VALUES (1, 0, %s)",
            (now_str,)
        )
        conn.commit()


def get_next_matchday():
    initialize_matchday_tracker()
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("SELECT current_matchday FROM matchday_tracker WHERE id = 1")
    row = cursor.fetchone()
    current = row['current_matchday'] if row else 0
    next_matchday = current + 1
    if next_matchday > 38:
        next_matchday = 1

    cursor.execute(
        "UPDATE matchday_tracker SET current_matchday = %s WHERE id = 1",
        (next_matchday,)
    )
    conn.commit()
    logger.info("Matchday set to: %s", next_matchday)
    return next_matchday


def save_to_db(fixtures, matchday):
    if not fixtures:
        logger.info("No fixtures to save.")
        return

    # Final safety: never save fewer than 6
    if len(fixtures) < 6:
        logger.warning("Refusing to save matchday with only %d fixtures.", len(fixtures))
        return

    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("DELETE FROM fixtures WHERE matchday = %s", (matchday,))
    for idx, fixture in enumerate(fixtures, start=1):
        fixture_id = matchday * 10 + idx
        cursor.execute('''
            INSERT INTO fixtures (fixture_id, matchday, home_team, away_team, kickoff_time)
            VALUES (%s, %s, %s, %s, %s)
        ''', (fixture_id, matchday, fixture["home"], fixture["away"], fixture["kickoff"]))
    conn.commit()
    logger.info("Saved %d fixtures to matchday %s.", len(fixtures), matchday)


def is_matchday_fully_processed(matchday):
    """
    True only once EVERY fixture in this matchday has a stored result AND
    the resulting points/leaderboard have actually been calculated from
    them. A postponed fixture marked 'P-P' counts as scored (everyone got 0).
    """
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute(
        "SELECT COUNT(*) AS total, COUNT(result) AS scored FROM fixtures WHERE matchday = %s",
        (matchday,),
    )
    row = cursor.fetchone()
    total = row["total"] if row else 0
    scored = row["scored"] if row else 0
    if total == 0 or scored < total:
        return False

    cursor.execute("""
        SELECT COUNT(DISTINCT p.user_id) AS predictors
        FROM predictions p
        JOIN fixtures f ON p.fixture_id = f.fixture_id
        WHERE f.matchday = %s
    """, (matchday,))
    predictors = cursor.fetchone()["predictors"] or 0

    cursor.execute("SELECT COUNT(*) AS done FROM matchday_results WHERE matchday = %s", (matchday,))
    done = cursor.fetchone()["done"] or 0

    return done >= predictors


def auto_update_if_due():
    initialize_matchday_tracker()

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT current_matchday FROM matchday_tracker WHERE id = 1")
    row = cursor.fetchone()
    current_matchday = row["current_matchday"] if row else 0

    if current_matchday and current_matchday > 0:
        if not is_matchday_fully_processed(current_matchday):
            logger.info(
                "Matchday %s not fully processed yet (results/leaderboard incomplete) -- "
                "holding off on fetching the next matchday.",
                current_matchday,
            )
            return

    logger.info("Attempting to fetch next matchday fixtures...")
    fixtures = collect_flexible_matchday_fixtures()

    if fixtures:
        matchday = get_next_matchday()
        save_to_db(fixtures, matchday)
        now_str = datetime.now(timezone.utc).isoformat()
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE matchday_tracker SET last_updated = %s WHERE id = 1",
            (now_str,)
        )
        conn.commit()
        logger.info("Matchday %s updated successfully.", matchday)
    else:
        logger.info("No fixtures found. Update aborted.")


if __name__ == "__main__":
    auto_update_if_due()
