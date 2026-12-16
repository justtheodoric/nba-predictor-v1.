import os, re, json, csv, sys, time
from datetime import date, timedelta
from collections import deque

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HTML = os.path.join(ROOT, "index.html")
STATE_FILE = os.path.join(ROOT, "team_state.json")
LOG_FILE = os.path.join(ROOT, "data", "games_archive.csv")
API = "https://api.balldontlie.io/nba/v1/games"
K = 20.0
HOME_ADV = 65.0
RETENTION = 0.75
WINDOW = 10
TEAM_CODES = {
 "Atlanta Hawks":"ATL","Boston Celtics":"BOS","Brooklyn Nets":"BKN","Charlotte Hornets":"CHA",
 "Chicago Bulls":"CHI","Cleveland Cavaliers":"CLE","Dallas Mavericks":"DAL","Denver Nuggets":"DEN",
 "Detroit Pistons":"DET","Golden State Warriors":"GSW","Houston Rockets":"HOU","Indiana Pacers":"IND",
 "LA Clippers":"LAC","Los Angeles Clippers":"LAC","Los Angeles Lakers":"LAL","Memphis Grizzlies":"MEM",
 "Miami Heat":"MIA","Milwaukee Bucks":"MIL","Minnesota Timberwolves":"MIN","New Orleans Pelicans":"NOP",
 "New York Knicks":"NYK","Oklahoma City Thunder":"OKC","Orlando Magic":"ORL","Philadelphia 76ers":"PHI",
 "Phoenix Suns":"PHX","Portland Trail Blazers":"POR","Sacramento Kings":"SAC","San Antonio Spurs":"SAS",
 "Toronto Raptors":"TOR","Utah Jazz":"UTA","Washington Wizards":"WAS"
}
CSV_FIELDS = ["game_id","game_date","home_team","away_team","home_score","away_score","status"]

def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f: return json.load(f)
    if not os.path.exists(HTML): raise RuntimeError("index.html not found in repository root")
    html = open(HTML, encoding="utf-8").read()
    m = re.search(r'const STATE=(\{.*?\});\s*\nconst names=', html, re.S)
    if not m: raise RuntimeError("Could not locate the existing STATE object in index.html")
    state = json.loads(m.group(1))
    state["processed_game_ids"] = []
    return state

def fetch_games(api_key, start, end):
    headers = {"Authorization": f"Bearer {api_key}"}
    cursor = None
    rows = []
    while True:
        params = {"start_date": start.isoformat(), "end_date": end.isoformat(),
                  "per_page": 100}
        if cursor: params["cursor"] = cursor
        response = requests.get(API, headers=headers, params=params, timeout=30)
        if response.status_code == 401:
            raise RuntimeError("API returned 401: check BALLDONTLIE_API_KEY secret")
        if response.status_code == 429:
            raise RuntimeError("API rate limit reached; rerun later")
        response.raise_for_status()
        payload = response.json()
        rows.extend(payload.get("data", []))
        meta = payload.get("meta", {}) or {}
        cursor = meta.get("next_cursor")
        if not cursor: break
        time.sleep(12.5)  # stay below the free-tier 5 requests/minute limit
    return rows

def main():
    key = os.environ.get("BALLDONTLIE_API_KEY")
    if not key: raise RuntimeError("Missing BALLDONTLIE_API_KEY environment variable")
    state = load_state()
    teams = state["teams"]
    today = date.today()
    last = date.fromisoformat(state["as_of"])
    # The V2.2 snapshot stores last-10 averages but not the underlying ten game rows.
    # Seed those rows once from the API before applying new games, otherwise the first
    # new result would incorrectly replace the prior last-10 window with a one-game window.
    if not all("recent_games" in t for t in teams.values()):
        seed_start = date(2026, 10, 1)
        seed_games = fetch_games(key, seed_start, last)
        histories = {code: [] for code in teams}
        seed_games.sort(key=lambda g: (str(g.get("date",""))[:10], int(g.get("id",0))))
        for g in seed_games:
            hs, aws = g.get("home_team_score"), g.get("visitor_team_score")
            status = str(g.get("status","")).lower()
            if hs is None or aws is None or not any(x in status for x in ("final","completed")):
                continue
            ho, ao = g.get("home_team") or {}, g.get("visitor_team") or {}
            h = TEAM_CODES.get(ho.get("full_name") or ho.get("name"))
            a = TEAM_CODES.get(ao.get("full_name") or ao.get("name"))
            if h not in histories or a not in histories: continue
            hs, aws = int(hs), int(aws)
            histories[h].append({"win":int(hs>aws),"diff":hs-aws,"pf":hs,"pa":aws})
            histories[a].append({"win":int(aws>hs),"diff":aws-hs,"pf":aws,"pa":hs})
        for code, hist in histories.items():
            hist = hist[-WINDOW:]
            t = teams[code]
            t["recent_games"] = hist
            if hist:
                t["last10_win_pct"] = sum(x["win"] for x in hist)/len(hist)
                t["last10_point_diff"] = sum(x["diff"] for x in hist)/len(hist)
                t["last10_points_scored"] = sum(x["pf"] for x in hist)/len(hist)
                t["last10_points_allowed"] = sum(x["pa"] for x in hist)/len(hist)
    # Fetch a short overlap to catch late final-score corrections; processed IDs prevent replay.
    start = max(date(2026, 10, 1), last - timedelta(days=2))
    end = today - timedelta(days=1)
    if end < start:
        print("No completed-date window to update.")
        return
    games = fetch_games(key, start, end)
    games.sort(key=lambda g: (str(g.get("date",""))[:10], int(g.get("id",0))))
    processed = set(str(x) for x in state.get("processed_game_ids", []))
    # Seed the IDs in the overlap from archive if available. Newly seen final games are applied once.
    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
    existing = {}
    if os.path.exists(LOG_FILE):
        with open(LOG_FILE, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f): existing[str(row["game_id"])] = row
    new_rows = []
    for g in games:
        gid = str(g.get("id",""))
        status = str(g.get("status","")).lower()
        hs, aws = g.get("home_team_score"), g.get("visitor_team_score")
        if not gid or gid in processed or gid in existing: continue
        if hs is None or aws is None or not any(x in status for x in ("final","completed")): continue
        home_obj, away_obj = g.get("home_team") or {}, g.get("visitor_team") or {}
        home = TEAM_CODES.get(home_obj.get("full_name") or home_obj.get("name"))
        away = TEAM_CODES.get(away_obj.get("full_name") or away_obj.get("name"))
        if not home or not away or home not in teams or away not in teams: continue
        new_rows.append({"game_id":gid,"game_date":str(g.get("date",""))[:10],
          "home_team":home,"away_team":away,"home_score":int(hs),"away_score":int(aws),"status":status})
    # Only apply games strictly after stored state date. Overlap rows are for correction detection, not replay.
    applicable = [r for r in new_rows if r["game_date"] > state["as_of"]]
    # Process games by date. Same-day games use pre-day ratings, then update together.
    by_day = {}
    for r in applicable: by_day.setdefault(r["game_date"], []).append(r)
    for day in sorted(by_day):
        batch = by_day[day]
        for r in batch:
            h, a = r["home_team"], r["away_team"]
            eh, ea = teams[h]["elo"], teams[a]["elo"]
            expected = 1/(1+10**(-((eh+HOME_ADV)-ea)/400))
            actual = 1 if r["home_score"] > r["away_score"] else 0
            change = K*(actual-expected)
            teams[h]["elo"] = eh + change
            teams[a]["elo"] = ea - change
            for code, won, pf, pa in [
                (h, actual, r["home_score"], r["away_score"]),
                (a, 1-actual, r["away_score"], r["home_score"])
            ]:
                t=teams[code]
                old_n=int(t.get("games_played",0))
                t["wins"]=int(t.get("wins",0))+int(won)
                t["losses"]=int(t.get("losses",0))+int(1-won)
                t["games_played"]=old_n+1
                t["season_win_pct"]=t["wins"]/t["games_played"]
                # Keep last-10 statistics by maintaining a compact game history per team.
                hist=t.setdefault("recent_games",[])
                hist.append({"win":int(won),"diff":pf-pa,"pf":pf,"pa":pa})
                t["recent_games"]=hist[-WINDOW:]
                hist=t["recent_games"]
                t["last10_win_pct"]=sum(x["win"] for x in hist)/len(hist)
                t["last10_point_diff"]=sum(x["diff"] for x in hist)/len(hist)
                t["last10_points_scored"]=sum(x["pf"] for x in hist)/len(hist)
                t["last10_points_allowed"]=sum(x["pa"] for x in hist)/len(hist)
            processed.add(r["game_id"])
        state["as_of"] = day
    # Persist all newly processed results.
    if applicable:
        with open(LOG_FILE, "a", newline="", encoding="utf-8") as f:
            w=csv.DictWriter(f,fieldnames=CSV_FIELDS)
            if f.tell()==0: w.writeheader()
            w.writerows(applicable)
    state["processed_game_ids"] = sorted(processed, key=lambda x:int(x) if x.isdigit() else x)
    state["last_updated_utc"] = __import__("datetime").datetime.utcnow().isoformat(timespec="seconds")+"Z"
    with open(STATE_FILE,"w",encoding="utf-8") as f: json.dump(state,f,indent=2)
    html=open(HTML,encoding="utf-8").read()
    state_js=json.dumps(state,separators=(",",":"))
    html,n=re.subn(r'const STATE=\{.*?\};(?=\s*\nconst names=)',"const STATE="+state_js+";",html,count=1,flags=re.S)
    if n != 1: raise RuntimeError("Could not update STATE in index.html; no commit made")
    html=html.replace("Model state: 3 Dec 2026", "Model state: "+state["as_of"])
    html=html.replace("Current team form is only updated through 3 December 2026.", "Current team form is updated through "+state["as_of"]+".")
    open(HTML,"w",encoding="utf-8").write(html)
    print(f"Updated through {state['as_of']}; new completed games applied: {len(applicable)}; total processed IDs: {len(processed)}")

if __name__ == "__main__":
    main()

