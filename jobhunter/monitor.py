"""Surveillance : dit en français pourquoi une source ne marche pas et ce qu'il faut faire.

Le même diagnostic sert à l'onglet « État » du site (docs/data/*/health.json, runs.json) et aux alertes ntfy.
Niveaux : ok (tout va bien) · info (rien à faire) · warn (à surveiller) · bad (en panne).
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from urllib.parse import urlparse

REFUSED = re.compile(r"\b(?:401|403|429)\b|forbidden|too many requests", re.I)
ROBOT_PAGE = re.compile(r"un instant|just a moment|attention required|access denied|acc[eè]s refus|are you (?:a )?(?:human|robot)|captcha"
                        r"|v[eé]rification de s[eé]curit|datadome|request unsuccessful|pardon our interruption", re.I)
SILENT = re.compile(r"timeout|timed out|connectionerror|connection aborted|remote end closed|max retries|ne r[eé]pond plus|trop de temps|ERR_", re.I)
MISSING = re.compile(r"\b(?:404|410)\b|not found", re.I)
SERVER = re.compile(r"\b5\d\d\b|bad gateway|service unavailable", re.I)

ASK = "Dans GitHub : Actions, « Run workflow », mode diagnose, avec le nom de la source. Envoie ensuite le journal à Claude."


def _days(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        t = datetime.fromisoformat(iso)
        return (datetime.now(timezone.utc) - (t if t.tzinfo else t.replace(tzinfo=timezone.utc))).total_seconds() / 86400
    except ValueError:
        return None


def group_of(comp: dict) -> str:
    """Sources qui tombent en panne ensemble (même plateforme)."""
    src = comp.get("source", "html")
    if src == "wttj":
        return "Welcome to the Jungle"
    if src == "workday":
        return "Workday"
    if src == "smartrecruiters":
        return "SmartRecruiters"
    urls = comp.get("urls") or [comp.get("url") or comp.get("url_template") or comp.get("api") or ""]
    host = urlparse(str(urls[0])).netloc.removeprefix("www.")
    return "HelloWork" if "hellowork" in host else host


def record(h: dict, seconds: float) -> None:
    """Garde les 20 dernières lectures de la source : nombre d'offres vues et état."""
    links = h.get("links_found") or 0
    h["seconds"] = round(seconds)
    h["hist"] = ((h.get("hist") or []) + [[h.get("checked_at", "")[:16], links if h.get("status") in ("ok", "vide") else None,
                                           h.get("status")]])[-20:]


def usual(h: dict) -> int:
    """Nombre d'offres vues d'habitude (médiane des lectures précédentes réussies)."""
    vals = [x[1] for x in (h.get("hist") or [])[:-1] if x[2] == "ok" and x[1]]
    return int(median(vals)) if len(vals) >= 4 else 0


def diagnose(comp: dict, h: dict) -> dict:
    st, err = h.get("status"), " ".join([h.get("error") or "", *(h.get("warnings") or [])[:2]])
    page, links = h.get("page") or "", h.get("links_found") or 0
    age, never = _days(h.get("last_ok")), not h.get("last_ok")
    seq = comp.get("source") == "sequence"

    def d(level, code, title, why, todo=""):
        return {"level": level, "code": code, "title": title, "why": why, "todo": todo, "group": group_of(comp)}

    if st == "désactivée":
        return d("info", "cle", "Clé manquante", h.get("error") or "Cette source a besoin d'une clé.", "Ajoute le secret dans GitHub.")
    if st == "en attente":
        why = "Workday limite le nombre de lectures depuis les serveurs de GitHub. Les entreprises sont lues à tour de rôle."
        if never:
            return d("bad", "workday", "Jamais lue", why, "Rien ne débloquera cette source depuis GitHub : regarde ses offres sur son site, ou retire-la.")
        if age > 7:
            return d("warn", "workday", f"Pas lue depuis {int(age)} jours", why, "Regarde ses offres sur son site de temps en temps.")
        return d("info", "workday", "Attend son tour", why)
    if st == "ok":
        n = usual(h)
        if n >= 10 and links < 0.35 * n:
            return d("warn", "chute", "Beaucoup moins d'offres que d'habitude", f"{links} offres lues, contre {n} d'habitude. La page ne s'affiche peut-être qu'en partie.",
                     "Si cela dure plus de 2 jours : " + ASK)
        if not links:
            return d("ok", "rien", "Aucune offre pour toi en ce moment", "Le site répond normalement.")
        return d("ok", "ok", "Fonctionne", "")
    if seq and st == "vide" and age is not None and age < 5:
        return d("ok", "rien", "Aucune nouvelle offre", "Le robot suit les numéros d'offre : rien de neuf depuis son dernier passage.")
    refused = REFUSED.search(err) or ROBOT_PAGE.search(page + " " + err)
    # une seule lecture ratée : souvent passager
    soft = (h.get("failures") or 0) < 3
    lvl = "warn" if soft else "bad"
    wait = "Le robot réessaie tout seul au prochain passage." if soft else "Le robot réessaie tout seul deux fois par jour et te prévient si ça repart."
    if refused:
        return d(lvl, "refus", "Le site refuse le robot", "Le site a repéré un robot et bloque les serveurs de GitHub. Ce n'est pas une erreur du code.",
                 wait + ("" if soft else " En attendant, cherche directement sur le site."))
    if "clés algolia" in err.lower():
        return d(lvl, "cles", "Clé de recherche non reçue", "Welcome to the Jungle n'a pas donné sa clé de recherche publique à ce passage.",
                 wait if soft else ASK)
    if SILENT.search(err):
        return d(lvl, "muet", "Le site ne répond pas", "Les pages mettent trop de temps à répondre : site en panne, ou robot ignoré exprès.", wait)
    if MISSING.search(err):
        return d(lvl, "adresse", "Adresse introuvable", "La page des offres a changé d'adresse.", ASK)
    if SERVER.search(err):
        return d(lvl, "serveur", "Le site est en panne", "Il renvoie une erreur interne.", wait)
    if st == "vide":
        if seq:
            return d("warn", "numeros", "Numéros d'offre perdus", "Aucune nouvelle fiche depuis plusieurs jours : la numérotation a sans doute fait un saut.", ASK)
        return d(lvl, "change", "La page s'ouvre, mais sans offre lisible",
                 "Le site a sans doute changé sa présentation" + (f" (page reçue : {page})" if page else "") + ".", wait if soft else ASK)
    return d(lvl, "autre", "Erreur inattendue", (h.get("error") or "Cause inconnue")[:200], wait if soft else ASK)


def resting(h: dict, hours: float = 11) -> bool:
    """Source refusée ou muette depuis longtemps : essayée deux fois par jour seulement, pour ne pas ralentir les autres."""
    if (h.get("failures") or 0) < 5 or (h.get("diag") or {}).get("code") not in ("refus", "muet"):
        return False
    age = _days(h.get("checked_at"))
    return age is not None and age * 24 < hours


def changes(health: dict, alerted: dict, after: int = 3) -> tuple[list[str], list[str], dict]:
    """(sources nouvellement en panne, sources reparties, nouvel état des alertes)."""
    down, up, state = [], [], {}
    for name, h in health.items():
        lvl = (h.get("diag") or {}).get("level")
        if lvl == "bad" and (h.get("failures") or 0) >= after:
            state[name] = alerted.get(name) or h.get("checked_at") or ""
            if name not in alerted:
                down.append(name)
        elif name in alerted:
            if h.get("status") == "ok":
                up.append(name)
            else:
                state[name] = alerted[name]
    return down, up, state


def alert_text(names: list[str], health: dict) -> str:
    """Une ligne par cause, pas une par source : « HelloWork (3 sources) : le site refuse le robot »."""
    by: dict[tuple, list[str]] = {}
    for n in names:
        g = (health.get(n) or {}).get("diag") or {}
        by.setdefault((g.get("group"), g.get("title")), []).append(n)
    return "\n".join(f"• {ns[0] if len(ns) == 1 else f'{grp} ({len(ns)} sources)'} : {title[:1].lower() + title[1:]}"
                     for (grp, title), ns in by.items())


def save_run(path: Path, entry: dict, keep: int = 80) -> None:
    try:
        runs = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        runs = []
    path.write_text(json.dumps((runs + [entry])[-keep:], ensure_ascii=False, indent=0) + "\n", encoding="utf-8")
