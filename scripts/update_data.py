"""Refresh Coupon Lab data: fixtures/results, Premier League availability, team-news headlines.

Runs in GitHub Actions on a schedule. Standard library only. Every source is optional:
if one fails, the others are still written and the previous file is kept for the failed part.
"""
import datetime as dt
import email.utils
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
LEAGUES = ["en.1", "es.1", "de.1", "it.1", "fr.1"]
UA = {"User-Agent": "Mozilla/5.0 (compatible; coupon-lab-updater/1.0)"}

# Rule-of-thumb weights for turning absences into expected-goals multipliers.
REPLACEMENT_RECOVERY = 0.5   # a replacement recovers about half of a missing player's attacking output
ATT_FLOOR = 0.75             # never cut a team's attack by more than 25% from absences alone
DEF_PENALTY = {1: 0.08, 2: 0.035, 3: 0.015, 4: 0.0}  # GK, DEF, MID, FWD: opponent goals bump per regular starter missing
DEF_CAP = 1.20


def get(url, timeout=25, tries=3):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code != 429 or i == tries - 1:
                raise
            time.sleep(10 * (i + 1))   # rate limited: back off and retry


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def ft_score(x):
    """Full-time score as [home, away], or None. openfootball sometimes uses a list for 'score'."""
    s = x.get("score")
    if isinstance(s, dict) and isinstance(s.get("ft"), list) and len(s["ft"]) == 2:
        return s["ft"]
    return None


def season_code(today):
    y = today.year if today.month >= 7 else today.year - 1
    return f"{y}-{str(y + 1)[2:]}"


# ---------------------------------------------------------------- fixtures & results
def update_leagues(today):
    season = season_code(today)
    frm = (today - dt.timedelta(days=1)).isoformat()
    to = (today + dt.timedelta(days=11)).isoformat()
    path = os.path.join(DATA, "league_data.json")
    out = load_json(path, {})
    for code in LEAGUES:
        url = f"https://raw.githubusercontent.com/openfootball/football.json/master/{season}/{code}.json"
        try:
            d = json.loads(get(url))
        except Exception as e:
            log("leagues: failed", code, e)
            continue
        m = d.get("matches", [])
        res = [[x["team1"], x["team2"], ft_score(x)[0], ft_score(x)[1]] for x in m if ft_score(x)]
        fx = [[x["date"], x.get("time", ""), x["team1"], x["team2"], x.get("round", "")]
              for x in m if frm <= x.get("date", "") <= to and not ft_score(x)]
        out[code] = {"name": d.get("name", code), "results": res, "fixtures": fx}
        log("leagues:", code, len(res), "results,", len(fx), "fixtures")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    return out


# ---------------------------------------------------------------- name matching
ALIASES = {
    "man utd": "manchester united", "man united": "manchester united", "man city": "manchester city",
    "spurs": "tottenham hotspur", "nott'm forest": "nottingham forest", "wolves": "wolverhampton wanderers",
    "newcastle": "newcastle united", "leeds": "leeds united", "west ham": "west ham united",
    "brighton": "brighton & hove albion", "sheffield utd": "sheffield united", "coventry": "coventry city",
    "ipswich": "ipswich town", "hull": "hull city", "leicester": "leicester city", "norwich": "norwich city",
}
DROP = {"fc", "afc", "cf", "sc", "ac", "ssc", "us", "as", "rc", "rcd", "ca", "sv", "ogc", "acf", "tsg",
        "calcio", "bc", "ud", "cfc", "1.", "fsv", "es", "osc", "sco", "de", "la"}


def norm(name):
    n = name.lower().strip()
    n = ALIASES.get(n, n)
    words = [w for w in re.split(r"\s+", n) if w not in DROP and not re.fullmatch(r"\d+", w)]
    return " ".join(words)


def match_team(name, candidates):
    """Map an external team name to an openfootball name from candidates."""
    n = norm(name)
    for c in candidates:
        if norm(c) == n:
            return c
    for c in candidates:
        cn = norm(c)
        if n and (n in cn or cn in n):
            return c
    first = n.split(" ")[0] if n else ""
    hits = [c for c in candidates if first and norm(c).split(" ")[0] == first]
    return hits[0] if len(hits) == 1 else None


NEWS_NAME = {
    "Club Atlético de Madrid": "Atletico Madrid", "FC Internazionale Milano": "Inter Milan",
    "Paris Saint-Germain FC": "PSG", "FC Bayern München": "Bayern Munich", "Borussia Mönchengladbach": "Gladbach",
    "Bayer 04 Leverkusen": "Leverkusen", "AC Milan": "AC Milan", "Real Betis Balompié": "Real Betis",
    "Real Sociedad de Fútbol": "Real Sociedad", "Athletic Club": "Athletic Bilbao", "1. FC Köln": "FC Koln",
    "Olympique de Marseille": "Marseille", "Olympique Lyonnais": "Lyon", "AS Roma": "AS Roma", "Paris FC": "Paris FC",
    "Real Madrid CF": "Real Madrid", "FC Barcelona": "Barcelona", "Juventus FC": "Juventus", "SSC Napoli": "Napoli",
    "Manchester United FC": "Manchester United", "Manchester City FC": "Manchester City",
    "Tottenham Hotspur FC": "Tottenham", "Racing Club de Lens": "RC Lens", "AS Monaco FC": "Monaco",
}


def short_name(name):
    if name in NEWS_NAME:
        return NEWS_NAME[name]
    n = norm(name)
    return " ".join(w.capitalize() if w.islower() else w for w in n.split(" ")) or name


# ---------------------------------------------------------------- Premier League availability (FPL)
def availability_from_fpl(boot, pl_teams):
    teams = {t["id"]: t["name"] for t in boot.get("teams", [])}
    by_team = {}
    for p in boot.get("elements", []):
        by_team.setdefault(p["team"], []).append(p)
    out = {}
    for tid, players in by_team.items():
        of_name = match_team(teams.get(tid, ""), pl_teams)
        if not of_name:
            log("fpl: no match for", teams.get(tid))
            continue
        max_min = max([p.get("minutes", 0) for p in players] + [1])
        tot_xgi = sum(float(p.get("expected_goal_involvements") or 0) for p in players) or 1.0
        att_loss, def_bump, absent = 0.0, 0.0, []
        for p in players:
            st = p.get("status", "a")
            if st not in ("d", "i", "s"):
                continue
            chance = p.get("chance_of_playing_next_round")
            miss = (1 - chance / 100) if chance is not None else (0.5 if st == "d" else 1.0)
            if miss <= 0:
                continue
            share_min = p.get("minutes", 0) / max_min
            share_xgi = float(p.get("expected_goal_involvements") or 0) / tot_xgi
            a = miss * share_xgi * (1 - REPLACEMENT_RECOVERY)
            d = miss * DEF_PENALTY.get(p.get("element_type"), 0) * (1 if share_min >= 0.5 else share_min)
            att_loss += a
            def_bump += d
            absent.append({
                "name": p.get("web_name"), "pos": {1: "GK", 2: "DEF", 3: "MID", 4: "FWD"}.get(p.get("element_type"), ""),
                "status": {"d": "doubtful", "i": "injured", "s": "suspended"}[st],
                "chance": chance, "news": p.get("news", ""), "regular": share_min >= 0.5,
                "impact": round(a * 100 + d * 100, 1),
            })
        absent.sort(key=lambda x: -x["impact"])
        out[of_name] = {
            "att": round(max(ATT_FLOOR, 1 - att_loss), 3),
            "def": round(min(DEF_CAP, 1 + def_bump), 3),
            "absent": absent[:12], "source": "Fantasy Premier League",
        }
    return out


def update_pl_availability(leagues):
    pl_teams = sorted({t for r in leagues.get("en.1", {}).get("results", []) for t in r[:2]} |
                      {t for f in leagues.get("en.1", {}).get("fixtures", []) for t in f[2:4]})
    try:
        boot = json.loads(get("https://fantasy.premierleague.com/api/bootstrap-static/"))
    except Exception as e:
        log("fpl: failed", e)
        return None
    out = availability_from_fpl(boot, pl_teams)
    log("fpl: teams", len(out))
    return out


# ---------------------------------------------------------------- headlines (Google News RSS)
NEWS_TERMS = ("injury OR injured OR suspended OR suspension OR ban OR doubt OR \"ruled out\" OR "
              "\"team news\" OR lineup OR absent")
FLAG = re.compile(r"injur|ruled out|out for|suspen|\bban\b|banned|doubt|sidelined|miss(es)? |absent|knock", re.I)


def parse_rss(xml_bytes, limit=6):
    items = []
    root = ET.fromstring(xml_bytes)
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        src = (it.findtext("source") or "").strip()
        pub = it.findtext("pubDate") or ""
        try:
            pub = email.utils.parsedate_to_datetime(pub).date().isoformat()
        except Exception:
            pub = ""
        if src and title.endswith(" - " + src):
            title = title[: -len(" - " + src)]
        items.append({"t": title, "u": link, "s": src, "d": pub, "flag": bool(FLAG.search(title))})
    items.sort(key=lambda x: x["d"], reverse=True)   # newest first
    items.sort(key=lambda x: not x["flag"])          # stable: injury/suspension headlines on top
    return items[:limit]


def update_headlines(leagues):
    teams = sorted({t for code in LEAGUES for f in leagues.get(code, {}).get("fixtures", []) for t in f[2:4]})
    out = {}
    for t in teams:
        q = f"\"{short_name(t)}\" ({NEWS_TERMS}) when:7d"
        url = "https://news.google.com/rss/search?" + urllib.parse.urlencode(
            {"q": q, "hl": "en-GB", "gl": "GB", "ceid": "GB:en"})
        try:
            out[t] = parse_rss(get(url))
        except Exception as e:
            log("news: failed", t, e)
        time.sleep(1.0)
    log("news: teams", len(out))
    return out


def main():
    today = dt.date.today()
    os.makedirs(DATA, exist_ok=True)
    try:
        leagues = update_leagues(today)
    except Exception as e:
        log("leagues: crashed", e)
        leagues = load_json(os.path.join(DATA, "league_data.json"), {})
    path = os.path.join(DATA, "news.json")
    prev = load_json(path, {})
    try:
        pl = update_pl_availability(leagues)
    except Exception as e:
        log("fpl: crashed", e)
        pl = None
    try:
        heads = update_headlines(leagues)
    except Exception as e:
        log("news: crashed", e)
        heads = {}
    news = {
        "updated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "availability": pl if pl is not None else prev.get("availability", {}),
        "headlines": heads if heads else prev.get("headlines", {}),
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(news, f, ensure_ascii=False, separators=(",", ":"))
    log("wrote", path)


if __name__ == "__main__":
    main()
