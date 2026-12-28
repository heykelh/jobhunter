"""Gardien : vérifie de l'extérieur que chaque robot tourne et publie (workflow « Surveillance »).

Un passage tué par GitHub ne publie rien : lui seul ne peut donc pas prévenir. Le gardien lit la liste des
passages sur GitHub, note ce qui a échoué et à quelle étape (docs/data/watch.json) et envoie une notification."""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import requests
import yaml

from .notify import Notifier

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "data" / "watch.json"
ROBOTS = {"main": ("Sites carrière", "jobhunter.yml", 14), "boards": ("Sites d'emploi", "boards.yml", 14), "canada": ("Canada", "canada.yml", 16)}
STEP_HELP = {
    "Installer les dépendances": "l'installation de Python a échoué, souvent passager",
    "Installer Chromium": "l'installation du navigateur a échoué ou a été trop longue, souvent passager",
    "Lancer la veille": "le robot s'est arrêté pendant la lecture des sites",
    "Enregistrer les offres": "les offres ont été lues mais GitHub n'a pas accepté l'enregistrement",
}


def hours(iso: str, now: datetime) -> float:
    return (now - datetime.fromisoformat(iso.replace("Z", "+00:00"))).total_seconds() / 3600


def assess(label: str, limit: float, runs: list[dict], failed_step, now: datetime) -> dict:
    """runs : passages du plus récent au plus ancien. failed_step(run) → nom de l'étape en échec."""
    done = [r for r in runs if r["status"] == "completed" and r["conclusion"] != "skipped"]
    ok = next((r for r in done if r["conclusion"] == "success"), None)
    day = [r for r in done if hours(r["created_at"], now) <= 24]
    # « cancelled » en attente = GitHub a remplacé un passage par le suivant : pas un échec
    bad = [r for r in day if r["conclusion"] in ("failure", "timed_out", "startup_failure")
           or (r["conclusion"] == "cancelled" and hours(r["created_at"], now) - hours(r["updated_at"], now) > 0.9)]
    out = {"label": label, "level": "ok", "last_ok": ok["updated_at"] if ok else None, "runs_24h": len(day), "failed_24h": len(bad),
           "why": "", "todo": "", "url": None}
    recent_bad = bool(done) and done[0] in bad
    late = ok is None or hours(ok["updated_at"], now) > limit
    if recent_bad or late:
        r = done[0] if recent_bad else None
        if r:
            step = failed_step(r)
            cause = "le passage a dépassé le temps autorisé par GitHub" if r["conclusion"] in ("timed_out", "cancelled") else \
                STEP_HELP.get(step or "", f"échec à l'étape « {step} »" if step else "cause non précisée par GitHub")
            out.update(why=f"Dernier passage en échec : {cause}.", url=r["html_url"])
        elif not day:
            out.update(why="GitHub n'a lancé aucun passage depuis 24 h.")
        else:
            out.update(why="Aucun passage réussi récemment.")
        out["level"] = "bad" if late else "warn"
        out["todo"] = ("Ouvre le passage en échec et envoie le journal à Claude." if r else
                       "Lance une recherche depuis le site. Si rien ne démarre, vérifie dans GitHub, onglet Actions, que le workflow n'est pas désactivé.") \
            if late else "Rien pour l'instant : le prochain passage dira si c'était passager."
    return out


def main() -> int:
    repo, token = os.environ["GITHUB_REPOSITORY"], os.environ.get("GITHUB_TOKEN", "")
    s = requests.Session()
    s.headers.update({"Accept": "application/vnd.github+json", **({"Authorization": f"Bearer {token}"} if token else {})})
    api, now = f"https://api.github.com/repos/{repo}", datetime.now(timezone.utc)

    def failed_step(run):
        try:
            jobs = s.get(f"{api}/actions/runs/{run['id']}/jobs", timeout=30).json().get("jobs", [])
            return next((st["name"] for j in jobs for st in j.get("steps", []) if st.get("conclusion") in ("failure", "timed_out", "cancelled")), None)
        except Exception:
            return None

    try:
        before = json.loads(OUT.read_text(encoding="utf-8")).get("robots", {})
    except Exception:
        before = {}
    robots = {}
    for key, (label, wf, limit) in ROBOTS.items():
        r = s.get(f"{api}/actions/workflows/{wf}/runs", params={"per_page": 40}, timeout=30)
        r.raise_for_status()
        robots[key] = assess(label, limit, r.json().get("workflow_runs", []), failed_step, now)
        print(key, robots[key])
    OUT.write_text(json.dumps({"updated": now.isoformat(timespec="seconds"), "robots": robots}, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    notifier = Notifier(yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")))
    was = {k for k, v in before.items() if v.get("level") == "bad"}
    bad = {k for k, v in robots.items() if v["level"] == "bad"}
    if bad - was:
        notifier.send("⚠ JobHunter ne publie plus", "\n".join(f"• {robots[k]['label']} : {robots[k]['why']}" for k in sorted(bad - was)),
                      tags=["warning"], priority=4, click=notifier.site_url or None)
    if was - bad:
        notifier.send("✅ JobHunter est reparti", "\n".join(f"• {robots[k]['label']}" for k in sorted(was - bad)), priority=2, click=notifier.site_url or None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
