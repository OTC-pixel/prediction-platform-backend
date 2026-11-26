import os
import sys
import json
import logging
from datetime import datetime, timezone, timedelta
import requests
import psycopg2
import psycopg2.extras

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
from db import get_db

logger = logging.getLogger(__name__)
from services.predictions import process_and_evaluate_latest_matchday, store_and_evaluate_fixture_result

BBC_API = "https://web-cdn.api.bbci.co.uk/wc-poll-data/container/sport-data-scores-fixtures"
BBC_URN = "urn:bbc:sportsdata:football:tournament-collection:collated"

# How long after kickoff before we bother asking the API whether a fixture
# has finished. 90 min regulation + halftime + typical stoppage time is
# usually done well within 2h; this buffer just avoids wasted API calls
# while a match is still plausibly in progress.
RESULT_CHECK_BUFFER = timedelta(hours=2, minutes=15)

# Fallback: if a fixture still has no result this long after kickoff,
# treat it as postponed/void (everyone gets 0). 10 hours is enough for
# any realistic delay, extra time, or late API update.
POSTPONED_FALLBACK_AFTER = timedelta(hours=10)

VOID_RESULT = "P-P"
VOID_STATUSES = {"Postponed", "Suspended", "Cancelled", "Canceled", "Abandoned"}
VOID_LABEL_MARKERS = ("postponed", "suspended", "cancelled", "canceled", "abandoned")


def is_postponed_or_void_event(event) -> bool:
    """True if the BBC event is postponed / suspended / cancelled."""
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


def get_dict_db():
    conn = get_db()
    conn.cursor_factory = psycopg2.extras.DictCursor
    return conn


def get_latest_completed_matchday():
    """Find the latest matchday whose results have likely been completed."""
    with get_db() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("SELECT DISTINCT matchday FROM fixtures ORDER BY matchday DESC")
            rows = cur.fetchall()

            matchdays = [row['matchday'] for row in rows if row.get('matchday') is not None]

            for md in matchdays:
                cur.execute("SELECT MAX(kickoff_time) AS last_ko FROM fixtures WHERE matchday = %s", (md,))
                row = cur.fetchone()
                last_kickoff = row.get('last_ko') if row else None

                if last_kickoff:
                    if isinstance(last_kickoff, str):
                        last_kickoff_time = datetime.fromisoformat(last_kickoff)
                    else:
                        last_kickoff_time = last_kickoff

                    if datetime.now(timezone.utc) > last_kickoff_time + timedelta(hours=4):
                        cur.execute("SELECT 1 FROM results WHERE matchday = %s", (md,))
                        exists = cur.fetchone()
                        if not exists:
                            return md
    return None


def fetch_results_for_matchday(matchday):
    """Fetch fixture results from the BBC API for a given matchday (batch path)."""
    with get_db() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(
                "SELECT fixture_id, home_team, away_team, kickoff_time FROM fixtures WHERE matchday = %s",
                (matchday,),
            )
            fixtures = cur.fetchall()

    results_json = []
    human_results = []

    for fixture in fixtures:
        fixture_id = fixture['fixture_id']
        home = fixture['home_team']
        away = fixture['away_team']
        kickoff = fixture['kickoff_time']

        date_str = kickoff[:10]
        logger.info("Fetching results for %s vs %s on %s...", home, away, date_str)

        params = {
            "selectedStartDate": date_str,
            "selectedEndDate": date_str,
            "todayDate": datetime.now().strftime('%Y-%m-%d'),
            "urn": BBC_URN,
        }

        try:
            response = requests.get(BBC_API, params=params)
            if response.status_code != 200:
                logger.warning("Failed request for %s: %s", date_str, response.status_code)
                continue

            data = response.json()
            event_groups = data.get("eventGroups", [])

            for group in event_groups:
                for subgroup in group.get("secondaryGroups", []):
                    for event in subgroup.get("events", []):
                        if event.get("status") not in ["Result", "PostEvent"]:
                            continue

                        ev_home = event.get("home", {}).get("fullName", "").lower()
                        ev_away = event.get("away", {}).get("fullName", "").lower()
                        ev_kickoff = event.get("startDateTime", "")
                        score_home = event.get("home", {}).get("runningScores", {}).get("fulltime")
                        score_away = event.get("away", {}).get("runningScores", {}).get("fulltime")

                        if (
                            home.lower() == ev_home
                            and away.lower() == ev_away
                            and ev_kickoff.startswith(date_str)
                            and score_home is not None
                            and score_away is not None
                        ):
                            result_str = f"{score_home}-{score_away}"
                            results_json.append({
                                "fixture_id": fixture_id,
                                "home": home,
                                "away": away,
                                "kickoff": kickoff,
                                "score": {
                                    "fulltime": {
                                        "home": score_home,
                                        "away": score_away,
                                    }
                                },
                            })
                            human_results.append(f"{home} {score_home} - {score_away} {away}")
                            break
        except Exception as e:
            logger.warning("Error fetching results for %s: %s", date_str, e)

    return results_json, human_results


def store_results(matchday, results_json, human_results):
    """Store fetched results in the database and update related tables."""
    now_str = datetime.now(timezone.utc).isoformat()
    results_json_text = json.dumps(results_json)
    human_readable_text = "\n".join(human_results)

    with get_db() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("""
                INSERT INTO results (matchday, results_json, updated_at)
                VALUES (%s, %s, %s)
                ON CONFLICT (matchday) DO UPDATE
                SET results_json = EXCLUDED.results_json, updated_at = EXCLUDED.updated_at
            """, (matchday, results_json_text, now_str))

            for result in results_json:
                fixture_id = result['fixture_id']
                home_score = result['score']['fulltime']['home']
                away_score = result['score']['fulltime']['away']
                result_str = f"{home_score}-{away_score}"

                cur.execute(
                    "UPDATE fixtures SET result = %s WHERE fixture_id = %s",
                    (result_str, fixture_id),
                )
                cur.execute(
                    "UPDATE predictions SET final_result = %s WHERE fixture_id = %s",
                    (result_str, fixture_id),
                )

        conn.commit()
        logger.info("Stored results and updated records for matchday %s.", matchday)


def run_once():
    """
    Whole-matchday batch path -- kept as the manual/admin fallback.
    Not used by the scheduler anymore; see process_pending_results().
    """
    matchday = get_latest_completed_matchday()
    if matchday is None:
        logger.info("No completed matchday found or already processed.")
        return
    logger.info("Fetching results for matchday %s...", matchday)
    results_json, human_results = fetch_results_for_matchday(matchday)
    if results_json:
        store_results(matchday, results_json, human_results)
        logger.info("Triggering prediction evaluation...")
        process_and_evaluate_latest_matchday()
        logger.info("Prediction evaluation complete.")
    else:
        logger.info("No valid results found for this matchday.")


# --- Per-fixture incremental path -------------------------------------

def get_pending_fixtures():
    """
    Fixtures that plausibly have a result available but haven't been
    scored yet: result is still NULL, and kickoff was far enough in the
    past to be worth checking.
    """
    db = get_db()
    cur = db.cursor()
    try:
        cur.execute("""
            SELECT fixture_id, home_team, away_team, kickoff_time, matchday
            FROM fixtures
            WHERE result IS NULL
              AND kickoff_time::timestamptz <= (NOW() - %s::interval)
            ORDER BY kickoff_time
        """, (f"{int(RESULT_CHECK_BUFFER.total_seconds())} seconds",))
        return cur.fetchall()
    finally:
        try:
            cur.close()
        except Exception:
            pass


def _fetch_events_for_date(date_str):
    """
    One BBC API call for a given date.
    Returns two lists:
      - finished: events with a full-time score (PostEvent / Result)
      - voided:   events marked Postponed / Suspended / Cancelled
    """
    params = {
        "selectedStartDate": date_str,
        "selectedEndDate": date_str,
        "todayDate": datetime.now().strftime('%Y-%m-%d'),
        "urn": BBC_URN,
    }

    finished = []
    voided = []

    try:
        response = requests.get(BBC_API, params=params, timeout=15)
        if response.status_code != 200:
            logger.warning("Failed request for %s: %s", date_str, response.status_code)
            return finished, voided

        data = response.json()
        for group in data.get("eventGroups", []):
            for subgroup in group.get("secondaryGroups", []):
                for event in subgroup.get("events", []):
                    home = event.get("home", {}).get("fullName", "").lower()
                    away = event.get("away", {}).get("fullName", "").lower()
                    kickoff = event.get("startDateTime", "")

                    if is_postponed_or_void_event(event):
                        voided.append({
                            "home": home,
                            "away": away,
                            "kickoff": kickoff,
                        })
                        continue

                    if event.get("status") not in ("Result", "PostEvent"):
                        continue

                    score_home = event.get("home", {}).get("runningScores", {}).get("fulltime")
                    score_away = event.get("away", {}).get("runningScores", {}).get("fulltime")
                    if score_home is None or score_away is None:
                        continue

                    finished.append({
                        "home": home,
                        "away": away,
                        "kickoff": kickoff,
                        "home_score": score_home,
                        "away_score": score_away,
                    })
    except Exception as e:
        logger.warning("Error fetching events for %s: %s", date_str, e)

    return finished, voided


def process_pending_results():
    """
    Scheduler entry point for the incremental path.

    1. Score any fixture the API confirms has finished (normal path).
    2. Mark as P-P any fixture the API now reports as Postponed/Suspended.
    3. Fallback: if a fixture is still scoreless 10 hours after kickoff,
       mark it P-P so the matchday can complete and everyone gets 0 on it.
    """
    pending = get_pending_fixtures()
    if not pending:
        logger.info("No pending fixtures to check.")
        return

    by_date = {}
    for f in pending:
        date_str = f["kickoff_time"][:10]
        by_date.setdefault(date_str, []).append(f)

    scored = 0
    voided_count = 0
    now = datetime.now(timezone.utc)

    for date_str, fixtures in by_date.items():
        logger.info("Checking %s pending fixture(s) for %s...", len(fixtures), date_str)
        finished_events, voided_events = _fetch_events_for_date(date_str)

        for fixture in fixtures:
            home = fixture["home_team"].lower()
            away = fixture["away_team"].lower()
            fixture_id = fixture["fixture_id"]

            # 1. Normal finished score
            match = next(
                (
                    e for e in finished_events
                    if e["home"] == home
                    and e["away"] == away
                    and e["kickoff"].startswith(date_str)
                ),
                None,
            )
            if match:
                result_str = f"{match['home_score']}-{match['away_score']}"
                if store_and_evaluate_fixture_result(fixture_id, result_str):
                    scored += 1
                    logger.info(
                        "Scored fixture %s: %s %s %s",
                        fixture_id, fixture["home_team"], result_str, fixture["away_team"],
                    )
                continue

            # 2. API explicitly says postponed / suspended
            void_match = next(
                (
                    e for e in voided_events
                    if e["home"] == home
                    and e["away"] == away
                    and e["kickoff"].startswith(date_str)
                ),
                None,
            )
            if void_match:
                if store_and_evaluate_fixture_result(fixture_id, VOID_RESULT):
                    voided_count += 1
                    logger.info(
                        "Marked fixture %s as %s (API status): %s vs %s",
                        fixture_id, VOID_RESULT, fixture["home_team"], fixture["away_team"],
                    )
                continue

            # 3. Fallback – still no result long after kickoff
            try:
                kickoff_dt = datetime.fromisoformat(
                    str(fixture["kickoff_time"]).replace("Z", "+00:00")
                )
                if kickoff_dt.tzinfo is None:
                    kickoff_dt = kickoff_dt.replace(tzinfo=timezone.utc)
            except Exception:
                continue

            if now >= kickoff_dt + POSTPONED_FALLBACK_AFTER:
                if store_and_evaluate_fixture_result(fixture_id, VOID_RESULT):
                    voided_count += 1
                    logger.info(
                        "Marked fixture %s as %s (10h fallback, no API result): %s vs %s",
                        fixture_id, VOID_RESULT, fixture["home_team"], fixture["away_team"],
                    )

    logger.info(
        "process_pending_results: scored %s fixture(s), voided %s fixture(s).",
        scored, voided_count,
    )


if __name__ == "__main__":
    run_once()
