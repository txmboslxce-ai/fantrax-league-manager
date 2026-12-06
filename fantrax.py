import os
import re
import requests
import json
import unicodedata
from datetime import datetime, timezone, timedelta

# League keys are stable across seasons; the underlying Fantrax league IDs
# are not (Fantrax issues a new leagueId each time a league renews). Rather
# than hardcoding IDs here every season, they're resolved at runtime from
# the commissioner's Fantrax Secret ID (Profile page, under the username).
FANTRAX_SECRET_ID = os.environ.get("FANTRAX_SECRET_ID")

LEAGUE_DISPLAY_NAMES = {
    "premier_league": "Premier League",
    "championship": "Championship",
    "league_one": "League One"
}

_league_id_cache = None

def _fetch_user_leagues(secret_id):
    url = "https://www.fantrax.com/fxea/general/getLeagues"
    response = requests.get(url, params={"userSecretId": secret_id}, headers={"User-Agent": "Mozilla/5.0"})
    response.raise_for_status()
    data = response.json()

    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for value in data.values():
            if isinstance(value, list):
                return value
    raise ValueError(f"Unexpected getLeagues response shape: {data!r}")

def get_league_ids():
    """Resolve league_key -> Fantrax leagueId via the Secret ID, caching the result."""
    global _league_id_cache
    if _league_id_cache is not None:
        return _league_id_cache

    if not FANTRAX_SECRET_ID:
        raise RuntimeError(
            "FANTRAX_SECRET_ID is not set. Find it on your Fantrax Profile page "
            "(under your username) and set it as an environment variable."
        )

    leagues = _fetch_user_leagues(FANTRAX_SECRET_ID)
    by_name = {}
    for league in leagues:
        name = league.get("leagueName") or league.get("name")
        league_id = league.get("leagueId") or league.get("id")
        if name and league_id:
            by_name[normalize(name).lower()] = league_id

    # Fantrax appends a season suffix to the league name each renewal
    # (e.g. "Premier League S12"), so match by prefix rather than exact name.
    resolved = {}
    missing = []
    ambiguous = {}
    for league_key, display_name in LEAGUE_DISPLAY_NAMES.items():
        prefix = display_name.lower()
        matches = {name: lid for name, lid in by_name.items() if name.startswith(prefix)}
        if len(matches) == 1:
            resolved[league_key] = next(iter(matches.values()))
        elif len(matches) == 0:
            missing.append(display_name)
        else:
            ambiguous[display_name] = sorted(matches.keys())

    if missing or ambiguous:
        available = ", ".join(sorted(by_name.keys())) or "(none)"
        details = []
        if missing:
            details.append(f"not found: {missing}")
        if ambiguous:
            details.append(f"ambiguous (matched more than one league): {ambiguous}")
        raise ValueError(
            f"Could not resolve league(s) from Fantrax account leagues ({'; '.join(details)}). "
            f"Leagues found for this Secret ID: {available}"
        )

    _league_id_cache = resolved
    return _league_id_cache

def normalize(s):
    return unicodedata.normalize('NFC', s.strip()) if s else s

def extract_gameweek_end(gw_data):
    """The gameweek's real end date only exists as a human-readable range inside
    subCaption (e.g. "(Fri Aug 21, 2026 - Thu Aug 27, 2026)") — Fantrax's schedule
    payload has no discrete end-date field, so scanning dict keys for one (the old
    approach) always came up empty. Returns the start of the day *after* the listed
    end date, as a buffer against timezone differences and late kickoffs that day.
    """
    sub_caption = gw_data.get("subCaption") or ""
    match = re.search(r"-\s*\w+\s+([A-Za-z]+)\s+(\d{1,2}),\s*(\d{4})", sub_caption)
    if not match:
        return None

    month_name, day, year = match.groups()
    try:
        end_date = datetime.strptime(f"{month_name} {day} {year}", "%b %d %Y")
    except ValueError:
        return None

    return (end_date + timedelta(days=1)).replace(tzinfo=timezone.utc)

def extract_gameweek_dates(gw_data):
    """Return (start, end) as "Mon D" strings from subCaption, or (None, None)."""
    sub_caption = gw_data.get("subCaption") or ""
    match = re.search(
        r"\w+\s+([A-Za-z]+\s+\d{1,2}),\s*\d{4}\s*-\s*\w+\s+([A-Za-z]+\s+\d{1,2}),\s*\d{4}",
        sub_caption,
    )
    if not match:
        return None, None
    return match.group(1), match.group(2)

def get_schedule(league_key):
    league_id = get_league_ids()[league_key]
    url = f"https://www.fantrax.com/fxpa/req?leagueId={league_id}"
    payload = json.dumps({
        "msgs": [{"method": "getStandings", "data": {"leagueId": league_id, "view": "SCHEDULE"}}],
        # Fantrax's internal API rejects a client version below its current minimum
        # with a STALE_CLIENT error. Rather than chase their real version number
        # every time they ship a build, send one far ahead of it so this never goes stale.
        "at": 0, "av": "0.0", "dt": 1, "uiv": 3, "v": "999.0.0"
    })
    headers = {
        "Content-Type": "text/plain",
        "User-Agent": "Mozilla/5.0",
        "Referer": f"https://www.fantrax.com/fantasy/league/{league_id}/standings;view=SCHEDULE"
    }
    response = requests.post(url, data=payload, headers=headers)
    return response.json()["responses"][0]["data"]["tableList"]

# Fantrax's roster API reports each player's *current lineup slot* as posId on the
# row (distinct from the player's own eligible positions) — this is what determines
# where they line up on the pitch, since a flex-eligible player (e.g. D/M) is
# assigned to exactly one slot at a time.
SLOT_LABELS = {"704": "G", "703": "D", "702": "M", "701": "F"}

def _request_team_roster(league_id, team_id, period=None):
    roster_query = {"leagueId": league_id, "teamId": team_id, "view": "STATS"}
    if period is not None:
        roster_query["period"] = period
    payload = json.dumps({
        "msgs": [{"method": "getTeamRosterInfo", "data": roster_query}],
        "at": 0, "av": "0.0", "dt": 1, "uiv": 3, "v": "999.0.0"
    })
    headers = {
        "Content-Type": "text/plain",
        "User-Agent": "Mozilla/5.0",
        "Referer": f"https://www.fantrax.com/fantasy/league/{league_id}/team/roster;teamId={team_id}"
    }
    response = requests.post(f"https://www.fantrax.com/fxpa/req?leagueId={league_id}", data=payload, headers=headers)
    return response.json()["responses"][0]["data"]

def _fpts_by_scorer(data):
    fpts_by_scorer = {}
    for table in data.get("tables", []):
        for row in table.get("rows", []):
            scorer = row.get("scorer")
            scorer_id = scorer.get("scorerId") if scorer else None
            if not scorer_id:
                continue
            cells = row.get("cells", [])
            fpts_by_scorer[scorer_id] = _to_float_or_none(cells[1]["content"]) if len(cells) > 1 else None
    return fpts_by_scorer

def get_team_roster(league_key, team_id, period=None):
    league_id = get_league_ids()[league_key]
    data = _request_team_roster(league_id, team_id, period)

    status_names = {s["id"]: s["name"] for s in data.get("miscData", {}).get("statusTotals", [])}
    displayed_period = data.get("displayedSelections", {}).get("displayedPeriod")

    # The roster API only reports cumulative season-to-date points, not a single
    # gameweek's score. When a specific period is requested (e.g. for the Matchups
    # page), pull the prior gameweek's cumulative total too, so that week's score
    # can be derived as the difference between the two.
    prev_fpts_by_scorer = {}
    if period is not None and displayed_period and displayed_period > 1:
        prev_data = _request_team_roster(league_id, team_id, displayed_period - 1)
        prev_fpts_by_scorer = _fpts_by_scorer(prev_data)

    players = []
    unresolved_scorer_ids = set()
    for table in data.get("tables", []):
        for row in table.get("rows", []):
            scorer = row.get("scorer")
            if not scorer:
                continue

            cells = row.get("cells", [])
            fpts = _to_float_or_none(cells[1]["content"]) if len(cells) > 1 else None
            fpts_per_game = _to_float_or_none(cells[2]["content"]) if len(cells) > 2 else None
            status_id = row.get("statusId")
            slot_pos_id = row.get("posId")
            scorer_id = scorer.get("scorerId")

            if period is not None and fpts is not None and displayed_period != 1:
                if scorer_id not in prev_fpts_by_scorer:
                    unresolved_scorer_ids.add(scorer_id)

            players.append({
                "name": normalize(scorer.get("name")),
                "short_name": normalize(scorer.get("shortName")) or normalize(scorer.get("name")),
                "position": scorer.get("posShortNames"),
                "slot": SLOT_LABELS.get(slot_pos_id, scorer.get("posShortNames")),
                "real_team": scorer.get("teamShortName"),
                "status": status_names.get(status_id, status_id),
                "status_id": status_id,
                "fpts": fpts,
                "fpts_per_game": fpts_per_game,
                "_scorer_id": scorer_id
            })

    # A player who was picked up onto this roster since last gameweek won't appear in
    # *this team's* prior-period roster, but fpts is a real-world stat independent of
    # fantasy ownership — so check every other team in the league for the same baseline
    # before giving up on that player's weekly score.
    if unresolved_scorer_ids and period is not None:
        for other_team_id in get_team_id_map(league_key):
            if not unresolved_scorer_ids or other_team_id == team_id:
                continue
            other_data = _request_team_roster(league_id, other_team_id, displayed_period - 1)
            other_fpts = _fpts_by_scorer(other_data)
            for scorer_id in list(unresolved_scorer_ids):
                if scorer_id in other_fpts:
                    prev_fpts_by_scorer[scorer_id] = other_fpts[scorer_id]
                    unresolved_scorer_ids.discard(scorer_id)

    for player in players:
        scorer_id = player.pop("_scorer_id")
        gw_points = None
        if period is not None and player["fpts"] is not None:
            if displayed_period == 1:
                gw_points = player["fpts"]
            else:
                prev_fpts = prev_fpts_by_scorer.get(scorer_id)
                if prev_fpts is not None:
                    gw_points = round(player["fpts"] - prev_fpts, 2)
        player["gw_points"] = gw_points

    # Active players first, then reserves, then IR — status ids sort in that order;
    # sort is stable so each group keeps the API's own fpts-ranked order.
    players.sort(key=lambda p: p["status_id"] or "")
    return {
        "period": displayed_period,
        "players": players
    }

def get_gw_matches(league_key, gw):
    schedule = get_schedule(league_key)
    if gw < 1 or gw > len(schedule):
        return []

    gw_data = schedule[gw - 1]
    matches = []
    for row in gw_data.get("rows", []):
        cells = row.get("cells", [])
        if len(cells) < 4:
            continue

        away_score = float(cells[1]["content"]) if cells[1].get("content") else 0.0
        home_score = float(cells[3]["content"]) if cells[3].get("content") else 0.0
        matches.append({
            "away_id": cells[0].get("teamId"),
            "away": normalize(cells[0].get("content", "")),
            "away_score": away_score,
            "home_id": cells[2].get("teamId"),
            "home": normalize(cells[2].get("content", "")),
            "home_score": home_score,
            "played": not (away_score == 0.0 and home_score == 0.0)
        })
    return matches

def _to_float_or_none(value):
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None

def get_standings(league_key):
    league_id = get_league_ids()[league_key]
    url = "https://www.fantrax.com/fxea/general/getStandings"
    response = requests.get(url, params={"leagueId": league_id}, headers={"User-Agent": "Mozilla/5.0"})
    raw = response.json()

    enriched = []
    for team in raw:
        parts = team["points"].split("-")
        w = int(parts[0]) if len(parts) > 0 else 0
        d = int(parts[1]) if len(parts) > 1 else 0
        l = int(parts[2]) if len(parts) > 2 else 0
        pts = (w * 3) + (d * 1)
        enriched.append({
            "teamName": normalize(team["teamName"]),
            "teamId": team["teamId"],
            "rank": team["rank"],
            "w": w, "d": d, "l": l,
            "pts": pts,
            "pf": team["totalPointsFor"],
            "pa": 0.0,
            "winPercentage": team["winPercentage"]
        })

    # Use teamId for PA matching — avoids emoji encoding mismatches
    schedule = get_schedule(league_key)
    pa_by_id = {}
    for gw_data in schedule:
        for row in gw_data["rows"]:
            cells = row["cells"]
            away_id = cells[0].get("teamId")
            home_id = cells[2].get("teamId")
            try:
                away_score = float(cells[1]["content"]) if cells[1]["content"] else 0.0
                home_score = float(cells[3]["content"]) if cells[3]["content"] else 0.0
            except (ValueError, KeyError):
                continue
            if away_score == 0.0 and home_score == 0.0:
                continue
            if away_id:
                pa_by_id[away_id] = pa_by_id.get(away_id, 0.0) + home_score
            if home_id:
                pa_by_id[home_id] = pa_by_id.get(home_id, 0.0) + away_score

    for team in enriched:
        team["pa"] = round(pa_by_id.get(team["teamId"], 0.0), 2)
        team["pd"] = round(team["pf"] - team["pa"], 2)

    return enriched

def get_team_id_map(league_key):
    schedule = get_schedule(league_key)
    id_to_name = {}
    for gw_data in schedule:
        for row in gw_data["rows"]:
            cells = row["cells"]
            if "teamId" in cells[0]:
                id_to_name[cells[0]["teamId"]] = normalize(cells[0]["content"])
            if "teamId" in cells[2]:
                id_to_name[cells[2]["teamId"]] = normalize(cells[2]["content"])
    return id_to_name

def get_all_team_id_maps():
    combined = {}
    for league_key in LEAGUE_DISPLAY_NAMES:
        combined.update(get_team_id_map(league_key))
    return combined

def get_gw_scores(league_key, gw):
    schedule = get_schedule(league_key)
    gw_data = schedule[gw - 1]
    scores = {}
    for row in gw_data["rows"]:
        cells = row["cells"]
        away_team = normalize(cells[0]["content"])
        away_score = float(cells[1]["content"]) if cells[1]["content"] else 0.0
        home_team = normalize(cells[2]["content"])
        home_score = float(cells[3]["content"]) if cells[3]["content"] else 0.0
        scores[away_team] = away_score
        scores[home_team] = home_score
    return scores

def get_score_by_id(team_id, gw, league_key):
    schedule = get_schedule(league_key)
    gw_data = schedule[gw - 1]
    for row in gw_data["rows"]:
        cells = row["cells"]
        if cells[0].get("teamId") == team_id:
            return float(cells[1]["content"]) if cells[1]["content"] else 0.0
        if cells[2].get("teamId") == team_id:
            return float(cells[3]["content"]) if cells[3]["content"] else 0.0
    return None

GW_OVERRIDES_FILE = "config/gw_overrides.json"

def load_gw_overrides():
    if not os.path.exists(GW_OVERRIDES_FILE):
        return {}
    with open(GW_OVERRIDES_FILE) as f:
        return json.load(f)

def save_gw_overrides(overrides):
    with open(GW_OVERRIDES_FILE, "w") as f:
        json.dump(overrides, f, indent=2)

def set_gameweek_override(league_key, gw, complete=True):
    """Admin-forced gameweek completion — an escape hatch for when the automatic
    checks (scheduled end time + all scores posted) are being too conservative,
    e.g. Fantrax's own week-long window runs well past when the games that
    actually matter have finished."""
    overrides = load_gw_overrides()
    gws = set(overrides.get(league_key, []))
    if complete:
        gws.add(gw)
    else:
        gws.discard(gw)
    overrides[league_key] = sorted(gws)
    save_gw_overrides(overrides)
    return overrides[league_key]

def is_gameweek_complete(league_key, gw):
    if gw in load_gw_overrides().get(league_key, []):
        return True

    schedule = get_schedule(league_key)
    gw_data = schedule[gw - 1]

    # A gameweek isn't complete until its scheduled end time has passed
    # (when known) AND every match has actually posted a score — a
    # delayed/postponed match can still be sitting at 0-0 after the
    # scheduled end time, so time alone isn't sufficient.
    end_time = extract_gameweek_end(gw_data)
    if end_time is not None and datetime.now(timezone.utc) < end_time:
        return False

    for row in gw_data.get("rows", []):
        cells = row.get("cells", [])
        if len(cells) < 4:
            return False
        away_score = float(cells[1]["content"]) if cells[1]["content"] else 0.0
        home_score = float(cells[3]["content"]) if cells[3]["content"] else 0.0
        if away_score == 0.0 and home_score == 0.0:
            return False
    return True

def get_league_for_id(team_id, cup_config):
    for league_key, teams in cup_config["team_ids"].items():
        if team_id in teams.values():
            return league_key
    return None

def get_current_round(cup_config):
    rounds = ["playoff", "round_of_16", "quarter_final", "semi_final", "final"]
    current = "groups"
    for round_name in rounds:
        matches = cup_config.get(round_name, {}).get("matches", [])
        if matches:
            current = round_name
            if any(m["winner"] is None for m in matches):
                break
    return current

def get_team_fixtures(league_key, team_id, count=5):
    schedule = get_schedule(league_key)
    fixtures = []

    for idx, gw_data in enumerate(schedule):
        gw = idx + 1
        for row in gw_data.get("rows", []):
            cells = row["cells"]
            away_id = cells[0].get("teamId")
            home_id = cells[2].get("teamId")
            if team_id not in (away_id, home_id):
                continue

            away_name = normalize(cells[0].get("content", ""))
            home_name = normalize(cells[2].get("content", ""))
            away_score = float(cells[1]["content"]) if cells[1]["content"] else 0.0
            home_score = float(cells[3]["content"]) if cells[3]["content"] else 0.0
            played = not (away_score == 0.0 and home_score == 0.0)

            is_home = team_id == home_id
            team_name = home_name if is_home else away_name
            opponent = away_name if is_home else home_name
            opponent_id = away_id if is_home else home_id
            team_score = home_score if is_home else away_score
            opp_score = away_score if is_home else home_score

            result = None
            if played:
                if team_score > opp_score:
                    result = "W"
                elif team_score < opp_score:
                    result = "L"
                else:
                    result = "D"

            fixtures.append({
                "gw": gw,
                "team": team_name,
                "opponent": opponent,
                "opponent_id": opponent_id,
                "is_home": is_home,
                "team_score": team_score if played else None,
                "opp_score": opp_score if played else None,
                "played": played,
                "result": result
            })
            break

    played = [f for f in fixtures if f["played"]]
    upcoming = [f for f in fixtures if not f["played"]]
    return {
        "last5": played[-count:][::-1],
        "next5": upcoming[:count]
    }

def get_public_team_url(league_key, team_id):
    league_id = get_league_ids().get(league_key)
    if not league_id:
        return None
    return f"https://www.fantrax.com/fantasy/league/{league_id}/team/roster;teamId={team_id}"

if __name__ == "__main__":
    print("Testing standings...")
    standings = get_standings("premier_league")
    for team in standings:
        print(f"{team['rank']}. {team['teamName']} — W{team['w']} D{team['d']} L{team['l']} | Pts:{team['pts']} | PF:{team['pf']} | PA:{team['pa']} | PD:{team['pd']}")
