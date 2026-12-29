"""Point d'entrée : `python -m jobhunter` (veille normale) ou `python -m jobhunter --diagnose`.

--diagnose : n'ouvre aucune fiche et n'envoie aucune notif. Affiche, pour chaque
entreprise, combien de liens d'offres ont été trouvés et quelques titres. Sert à
vérifier qu'une source fonctionne (à lancer après avoir ajouté une entreprise).
--only "Air France" : ne traite qu'une entreprise.
"""
from __future__ import annotations

import argparse
import html
import json
import re
import time
import logging
import sys
from pathlib import Path

import yaml

from . import cv as cvgen, monitor
from . import ghost, match
from .sponsors import SponsorRegister
from .ai_check import ExperienceAI
from .filters import (Criteria, canada_route, german_required, internship_evidence, needs_existing_work_rights, norm,
                      open_to_foreigners)
from .notify import Notifier, Progress
from .sources import Fetcher, Postponed, collect, detail_for, fetch_detail
from .store import ROOT, SITE_DATA, Store, job_id, now, _save

log = logging.getLogger("jobwatch")

# À augmenter quand les règles de tri changent : les offres déjà affichées sont alors
# revérifiées (fiche rouverte) et retirées si elles ne passent plus.
RULES_VERSION = 9   # v9 : offres sans contrat indiqué gardées avec « Contrat non précisé » (09/12/2026) ; v8 : lieu Workday lu dans l'adresse de l'offre (07/12/2026) ; v7 : contrat lu dans l'intitulé, communes d'Île-de-France ajoutées, fiches Workday non lues (21/11/2026)
LISTS = ["main", "boards", "canada"]   # sites carrière · sites d'emploi · Canada
CONFIGS = {"main": "config.yaml", "boards": "config_boards.yaml", "canada": "config_canada.yaml"}
LATER = "__later__"  # pas de verdict possible ce passage (budget IA épuisé ou IA en panne) : on réessaiera


def workday_place(url: str) -> str:
    """Adresse Workday …/job/LA-COURNEUVE/Analyste… : le lieu est le segment après /job/."""
    m = re.search(r"myworkdayjobs\.com/.*?/job/([^/]+)/", url or "")
    return m.group(1).replace("-", " ") if m else ""


def judge(crit: Criteria, ai: ExperienceAI, comp: dict, title: str, context: str, d, url: str = "") -> tuple[bool, str, object]:
    """Verdict complet d'une offre : règles (filters.py) puis, si elles laissent passer, contrôle IA."""
    # Le texte autour du lien n'est fiable que s'il est court (sinon c'est toute la liste d'offres de la page)
    ctx = context if len(context or "") <= 400 else ""
    structured = " ".join(filter(None, [ctx, d.structured if d else "", workday_place(url)]))
    text = d.text if d else ("" if ctx else context or "")
    v = crit.evaluate(title, structured, text, comp.get("default_location"))
    if not v.ok:
        return False, v.reason, v
    ev = internship_evidence(structured + " " + text)
    if ev:
        return False, f"stage / alternance « {ev[:110]} »", v
    rules = crit.country_rules.get(v.country, {}) or {}
    if rules.get("reject_german", crit.reject_german):
        why = german_required(title, structured + " " + text)
        if why:
            return False, why[:160], v
    if rules.get("reject_needs_work_rights"):
        quote = needs_existing_work_rights(structured + " " + text)
        if quote:
            return False, f"réservée aux personnes ayant déjà le droit de travailler sur place (pas de visa) « {quote[:110]} »", v
    if rules.get("require_open_to_foreigners"):      # Canada : il faut une preuve écrite, pas seulement l'absence de refus
        is_open, quote = open_to_foreigners(structured + " \n " + text)
        if not is_open:
            return False, (f"réservée aux personnes ayant déjà un permis de travail « {quote[:110]} »" if quote else
                           "rien n'indique que l'employeur accepte un candidat sans permis de travail"), v
        v.visa_proof = quote[:160]
    sal_max = (d.extra.get("salary_max") if d else None)
    if rules.get("min_salary") and sal_max and sal_max < int(rules["min_salary"]):
        return False, (f"salaire max {d.extra.get('salary') or sal_max} sous le minimum visa "
                       f"({int(rules['min_salary']):,} {rules.get('currency', 'GBP')})".replace(",", " ")), v
    res = ai.check(title, comp["name"], (structured + "\n" + text).strip())
    if res:
        max_exp = int(rules.get("max_experience_years", crit.max_experience_years))
        years, level = res["years"], res["level"]
        too_much = (years is not None and years > max_exp) or level == "senior"
        if too_much and not crit.title_is_junior(title):
            label = f"≥ {years} ans" if years is not None else level
            return False, f"expérience demandée {label} (lu par l'IA) « {res['quote'][:110]} »", v
        if v.experience == "non précisée" and years is not None:
            v.experience = "débutant accepté" if years == 0 else f"{years} an{'s' if years > 1 else ''} min."
            v.junior = v.junior or years <= 1
    # Expérience introuvable, même par l'IA : écartée si unknown_experience = drop
    if v.experience == "non précisée" and crit.unknown_experience == "drop":
        if comp.get("source") in ("workday", "smartrecruiters") and len(text or "") < 300:
            return False, LATER, v        # fiche pas lue (site saturé) : on ne juge pas une offre sans l'avoir lue
        if (ai.enabled and ai.calls >= ai.budget) or ai.failed or ai.broken:
            return False, LATER, v
        return False, "expérience non précisée (ni sur la fiche, ni par l'IA)", v
    return True, "", v


def load_config(path: Path) -> dict:
    """Un fichier peut reprendre les critères d'un autre ("extends: config.yaml") et n'y changer que ce qu'il précise."""
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    base = cfg.pop("extends", None)
    if base:
        merged = load_config(path.parent / base)
        merged.update(cfg)
        return merged
    return cfg


def run(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--diagnose", action="store_true")
    ap.add_argument("--only", default="")
    ap.add_argument("--config", default=str(ROOT / "config.yaml"))
    ap.add_argument("--data", default="main", help="main = sites carrière, boards = sites d'emploi, canada = Canada")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)

    cfg = load_config(Path(args.config))
    crit = Criteria.from_config(cfg)
    fetcher = Fetcher(delay=float(cfg.get("delay_seconds", 1.5)))
    store = Store(args.data)
    if args.diagnose:
        fetcher.dump_dir = store.dir / "diag"     # pages vides gardées pour comprendre pourquoi (commit avec les données)
    other_dirs = [SITE_DATA if n == "main" else SITE_DATA / n for n in LISTS if n != args.data]
    for d in other_dirs:
        store.see_also(d)                      # une offre déjà dans une autre liste n'est pas ajoutée deux fois
    run_start = now()
    history = ghost.History(store.dir / "history.json", [d / "history.json" for d in other_dirs])
    notifier = Notifier(cfg)
    progress = Progress(notifier)
    alert_after = int(cfg.get("alert_after_failures", 6))
    companies = [c for c in cfg.get("companies", []) if c.get("enabled", True)]
    if args.only:
        wanted = {n.strip().lower() for n in args.only.split(",") if n.strip()}   # plusieurs noms : "RATP, Accor"
        companies = [c for c in companies if c["name"].lower() in wanted]
    all_names = [c["name"] for c in companies]
    # Tour de rôle : on commence là où le passage précédent s'est arrêté (si coupé faute de temps)
    start = store.state.get("next_company", 0) % max(1, len(companies)) if not args.only else 0
    companies = companies[start:] + companies[:start]
    # Workday refuse vite le robot (429) : ses sources passent en tête, la moins récemment lue d'abord,
    #  pour qu'à chaque passage ce soient d'autres entreprises qui soient lues avant la pause.
    wd = sorted((c for c in companies if c.get("source") == "workday"),
                key=lambda c: (store.health.get(c["name"], {}).get("last_ok") or ""))
    if wd and not args.only:
        companies = wd + [c for c in companies if c.get("source") != "workday"]
    deadline = time.monotonic() + 60 * float(cfg.get("time_budget_minutes", 38))
    ai = ExperienceAI(enabled=cfg.get("experience_ai", True) and not args.diagnose,
                      budget=int(cfg.get("experience_ai_per_run", 40)))
    recheck_budget = int(cfg.get("recheck_per_company", 12))
    sponsors = SponsorRegister(fetcher.s)
    # Zones ajoutées depuis le dernier passage : les offres écartées pour leur lieu sont réexaminées
    zones_sig = ",".join(sorted(crit.zone_labels))
    if not args.diagnose and store.state.get("zones_sig") != zones_sig:
        before = len(store.rejected)
        store.rejected = {k: r for k, r in store.rejected.items() if not r.get("reason", "").startswith("lieu")}
        store.state["zones_sig"] = zones_sig
        log.info("Zones modifiées : %d offre(s) écartée(s) pour leur lieu seront réexaminées", before - len(store.rejected))
    match_budget = int(cfg.get("match_backfill_per_company", 8))

    # Offres venant d'une source désactivée depuis (ex. faux résultats) : on les retire du site
    disabled = {c["name"] for c in cfg.get("companies", []) if not c.get("enabled", True)}
    if not args.diagnose and disabled:
        for jid, job in list(store.jobs.items()):
            if job.get("company") in disabled and not job.get("via"):
                store.remove(jid)
                log.info("  retirée (source désactivée) : %s", job.get("title"))
    # Offres d'un site d'annonces qui n'est plus dans cette liste (ex. jobs.ch passé dans
    # « Sites d'emploi ») : retirées ici pour que l'autre liste puisse les reprendre
    active = {c["name"] for c in cfg.get("companies", []) if c.get("enabled", True)}
    if not args.diagnose:
        for jid, job in list(store.jobs.items()):
            if job.get("via") and job["via"] not in active:
                store.remove(jid)
                log.info("  retirée (site %s plus suivi dans cette liste) : %s", job["via"], job.get("title"))
        # État de santé des sources supprimées de la config (ex. Oman) : on l'oublie
        known = {c["name"] for c in cfg.get("companies", [])}
        store.health = {k: v for k, v in store.health.items() if k in known}
        for c in cfg.get("companies", []):          # source désactivée : retirée de l'état des sources
            if not c.get("enabled", True):
                store.health.pop(c["name"], None)
    # Offres déjà affichées dont le contrat ou l'expérience n'ont pas été trouvés : écartées si "drop"
    if not args.diagnose:
        for jid, job in list(store.jobs.items()):
            why = ("contrat non précisé" if crit.unknown_contract == "drop" and job.get("contract", "?") == "?" else
                   "expérience non précisée" if crit.unknown_experience == "drop" and job.get("experience") == "non précisée" else "")
            if why:
                store.remove(jid)
                store.reject(jid, job["company"], job["title"], job["url"], why + " (retirée)")
    # Règles changées : les offres écartées pour leur contrat sont réexaminées une fois
    # (la v3 ne lit plus le texte de toute une page de liste, qui faisait passer des CDI pour des stages)
    if not args.diagnose and store.state.get("rules_version", 1) < RULES_VERSION:
        before = len(store.rejected)
        if store.state.get("rules_version", 1) < 7:
            store.rejected = {k: r for k, r in store.rejected.items()
                              if not r.get("reason", "").startswith(("contrat", "expérience non précisée (ni sur la fiche", "lieu inconnu"))
                              and "myworkdayjobs.com" not in (r.get("url") or "")}
        else:   # v8 : offres au lieu inconnu réexaminées ; v9 : offres sans contrat indiqué réexaminées
            again = (("lieu inconnu",) if store.state.get("rules_version", 1) < 8 else ()) + ("contrat non précisé",)
            store.rejected = {k: r for k, r in store.rejected.items() if not r.get("reason", "").startswith(again)}
        store.state["rules_version"] = RULES_VERSION
        log.info("Règles v%d : %d offre(s) écartée(s) seront réexaminées", RULES_VERSION, before - len(store.rejected))
    # Offres d'une zone retirée de config.yaml (ex. Londres) : on les retire du site
    if not args.diagnose:
        for jid, job in list(store.jobs.items()):
            if job.get("zone") and job["zone"] not in crit.zone_labels:
                store.remove(jid)
                log.info("  retirée (zone %s abandonnée) : %s", job["zone"], job.get("title"))
    # Offres déjà affichées dont le titre ne passe plus (mots exclus ajoutés depuis) : on les retire
    if not args.diagnose:
        for jid, job in list(store.jobs.items()):
            job["title"] = html.unescape(job.get("title", ""))
            ok, reason = crit.title_check(job["title"])
            if not ok:
                store.remove(jid)
                store.reject(jid, job["company"], job["title"], job["url"], reason + " (retirée)")
                log.info("  retirée : %s — %s", job["title"], reason)

    # Les CV ne sont plus générés ici : bouton « Générer mon CV » sur le site (workflow cv.yml)
    fresh: list[dict] = []
    seeded_summary: list[str] = []
    diagnose: dict = {}
    progress.emit(state="start", companies=[c["name"] for c in companies], n=len(companies))
    # Garde-fou : une source qui bloque (site qui ne répond plus) ne doit pas faire dépasser le délai de
    #  GitHub (55 min), sinon le passage est tué et rien n'est publié. Au-delà du budget + 6 min, on arrête
    #  la source en cours, on la met en fin de file et on publie ce qui a été trouvé.
    import signal

    class TimeUp(BaseException):
        pass

    def _time_up(*_):
        if not fetcher.expire():
            raise TimeUp()

    comps = {c["name"]: c for c in cfg.get("companies", [])}
    t_run, cut = time.monotonic(), False
    per_source = int(60 * float(cfg.get("max_minutes_per_source", 9)))
    hard = int(60 * (float(cfg.get("time_budget_minutes", 38)) + 6))
    if not args.diagnose and hasattr(signal, "SIGALRM"):
        signal.signal(signal.SIGALRM, _time_up)
        signal.alarm(hard)
    name = ""
    try:
      try:
        for i, comp in enumerate(companies):
            name = comp["name"]
            if not args.diagnose and time.monotonic() > deadline:
                store.state["next_company"] = all_names.index(name)
                log.warning("⏱ Temps écoulé : %s et les suivantes passent en premier au prochain passage", name)
                progress.emit(state="timeout", company=name)
                break
            store.state["next_company"] = 0
            need = comp.get("requires_env")
            if need and not __import__("os").getenv(need, "").strip():
                log.info("▶ %s : ignorée (secret %s absent)", name, need)
                store.health[name] = {"checked_at": now(), "status": "désactivée", "error": f"ajoute le secret GitHub {need} pour l'activer",
                                      "failures": 0, "warnings": []}
                progress.emit(state="company", company=name, i=i + 1, n=len(companies), status="désactivée", links=0, kept=0, error="")
                continue
            h = store.health.get(name, {})
            if not args.diagnose and not args.only and monitor.resting(h):
                log.info("▶ %s : au repos (%s), réessayée deux fois par jour", name, h["diag"]["title"].lower())
                progress.emit(state="company", company=name, i=i + 1, n=len(companies), status="au repos", links=0, kept=0, error=h["diag"]["title"])
                continue
            log.info("▶ %s", name)
            t0 = time.monotonic()
            left = hard - (t0 - t_run)
            if not args.diagnose and hasattr(signal, "SIGALRM"):
                signal.alarm(max(1, int(min(per_source, left))))
            fetcher.renew()
            fetcher.page_info = ""
            h.update({"checked_at": now(), "error": "", "warnings": []})
            fetcher.empty_ok = False
            try:
                listings, errors = collect(comp, fetcher, cfg.get("search_keywords") or crit.keywords, crit.keyword_hit,
                                           None if args.diagnose else store.state)
                must = [norm(x) for x in comp.get("context_must_contain", [])]
                if must:
                    listings = [l for l in listings if any(m in norm(l.title + " " + l.context) for m in must)]
                matching = [l for l in listings if crit.keyword_hit(l.title)]
                h["links_found"], h["keyword_matches"] = len(listings), len(matching)
                h["warnings"] = errors[:5]
                log.info("  %d liens, %d avec mots-clés%s", len(listings), len(matching),
                         f", {len(errors)} URL en erreur" if errors else "")

                if args.diagnose:
                    diagnose[name] = {"links_found": len(listings), "keyword_matches": len(matching),
                                      "errors": errors,
                                      "sample_all": [l.title for l in listings[:10]],
                                      "sample_matching": [{"title": l.title, "url": l.url, "context": l.context[:200]}
                                                          for l in matching[:10]]}
                    for l in matching[:8]:
                        log.info("    · %s  →  %s", l.title, l.url)
                    if not matching:
                        for l in listings[:5]:
                            log.info("    (tout) %s  →  %s", l.title, l.url)
                    for line in fetcher.diag[:6]:
                        log.info("    %s", line)
                    diagnose[name]["json"] = fetcher.diag[:10]
                    if len(matching) < 3 and comp.get("render"):
                        noise = ("google", "analytics", "doubleclick", "facebook", "linkedin", "hotjar",
                                 "didomi", "onetrust", "cookie", "consent", "tagcommander", "contentsquare")
                        calls = [c for c in fetcher.json_calls if not any(n in c.lower() for n in noise)]
                        log.info("    [page] %s", fetcher.page_info or "?")
                        for c in calls[:12]:
                            log.info("    [json] %s", c)
                        diagnose[name]["page_info"] = fetcher.page_info
                        diagnose[name]["json_calls"] = calls[:30]
                    continue

                if fetcher.expired and not listings:
                    raise TimeUp()
                if not listings and errors:
                    raise RuntimeError(errors[0])

                first_time = not store.is_seeded(name)
                kept, details_done = 0, 0
                max_details = int(comp.get("max_details", cfg.get("max_details_per_company", 25)))
                if first_time:  # au 1er passage on ingère tout le stock existant, sans notif
                    max_details = max(max_details, 120)
                backfill = int(cfg.get("date_backfill_per_company", 10))
                rechecks, matches = recheck_budget, match_budget
                render_detail = comp.get("render_detail", comp.get("render", False))
                for l in matching:
                    l.title = html.unescape(l.title)
                    jid = job_id(comp.get("id_as", name), l.url)   # id_as : même offre lue par 2 sources du même site = 1 seule offre
                    if store.has(jid):
                        store.touch(jid)
                        job = store.jobs[jid]
                        dd_cache: list = []

                        def detail_once():
                            if not dd_cache:
                                dd_cache.append(l.detail or (detail_for(comp, fetcher, l.url)
                                                             if comp.get("details", True) else None))
                            return dd_cache[0]
                        # Revérification avec les règles à jour (fiche rouverte)
                        if job.get("rv", 1) < RULES_VERSION and rechecks > 0:
                            rechecks -= 1
                            try:
                                dd = detail_once()
                                ok, reason, v = judge(crit, ai, comp, l.title, l.context, dd, l.url)
                            except Exception as e:
                                log.warning("  revérification impossible (%s) : %s", type(e).__name__, l.title)
                                ok, reason, v = True, "", None
                            if not ok and reason == LATER:
                                ok, v = True, None
                            if not ok:
                                store.remove(jid)
                                store.reject(jid, name, l.title, l.url, reason + " (retirée)")
                                log.info("  ✗ retirée : %s — %s", l.title, reason)
                                continue
                            if v is not None:
                                job.update({"zone": v.zone, "country": v.country, "contract": v.contract,
                                            "experience": v.experience, "junior": v.junior, "rv": RULES_VERSION})
                        # Score de correspondance pour les offres affichées avant cette fonction
                        if "match" not in job and (dd_cache or matches > 0):
                            if not dd_cache:
                                matches -= 1
                            try:
                                dd = detail_once()
                                job["match"] = match.compute(l.title, ((dd.text if dd else "") or l.context))
                            except Exception:
                                job["match"] = None
                        # Date de publication manquante sur une offre déjà connue : on la complète
                        if not job.get("published"):
                            if l.published:
                                job["published"] = l.published
                            elif backfill > 0 and comp.get("details", True) and job.get("date_tries", 0) < 3:
                                backfill -= 1
                                job["date_tries"] = job.get("date_tries", 0) + 1
                                try:
                                    dd = detail_once()
                                    if dd and dd.published:
                                        job["published"] = dd.published
                                        log.info("  📅 %s → publiée %s", l.title, dd.published)
                                except Exception:
                                    pass
                        continue
                    if jid in store.rejected:
                        continue
                    aggregator = comp.get("aggregator", False)
                    if aggregator and l.employer and store.similar(l.employer, l.title):
                        continue      # déjà vue sur un autre site (jobs.ch ↔ jobup.ch, ou site de l'entreprise)
                    ok, reason = crit.title_check(l.title)
                    if not ok:
                        store.reject(jid, name, l.title, l.url, reason)
                        continue
                    if details_done >= max_details:  # le reste sera traité au prochain passage
                        continue
                    details_done += 1
                    d = l.detail
                    if d is None and comp.get("details", True):   # details: false → infos de la liste seules
                        try:
                            d = detail_for(comp, fetcher, l.url)
                        except Exception as e:
                            log.warning("  fiche illisible (%s) : %s", type(e).__name__, l.url)
                    title = l.title
                    text = d.text if d else ""
                    ok, reason, v = judge(crit, ai, comp, title, l.context, d, l.url)
                    if not ok and reason == LATER:
                        continue          # relue au prochain passage, quand l'IA aura du budget
                    if not ok:
                        store.reject(jid, name, title, l.url, reason)
                        log.info("  ✗ %s — %s", title, reason)
                        continue
                    employer = l.company or ((l.employer or (d.employer if d else None)) if aggregator else None)
                    if aggregator and employer and store.similar(employer, title):
                        continue
                    job = {"id": jid, "company": employer or name, "title": title, "url": l.url,
                           "via": name if aggregator else None,
                           "zone": v.zone, "country": v.country, "contract": v.contract, "experience": v.experience,
                           "junior": v.junior, "published": l.published or (d.published if d else None),
                           "seed": first_time, "rv": RULES_VERSION,
                           "match": match.compute(title, text or l.context),
                           "salary": (d.extra.get("salary") if d else None) or None}
                    if v.country == "Canada":
                        where = l.context.split(" · ")[0].removesuffix(", Canada")
                        if canada_route(where) == "inconnue":       # lieu absent de la liste : celui de la fiche
                            where = (d.extra.get("place") if d else None) or where
                        job["place"] = where[:80]
                        job["visa"] = {"route": canada_route(where), "proof": v.visa_proof}
                    if v.country == "Royaume-Uni":
                        job["sponsor"] = sponsors.status(employer or name)
                        if crit.country_rules.get("Royaume-Uni", {}).get("require_sponsor") and job["sponsor"] is False:
                            store.reject(jid, name, title, l.url, f"{employer or name} n'est pas sponsor de visa (registre UK)")
                            log.info("  ✗ %s — employeur non sponsor", title)
                            continue
                    sig = ghost.text_signals(text)
                    if sig:
                        job["ghost_text"] = sig
                    store.add(job)
                    kept += 1
                    log.info("  ✓ %s (%s, %s, %s, publiée %s)", title, v.zone, v.contract, v.experience,
                             job["published"] or "?")
                    if not first_time or cfg.get("notify", {}).get("first_run", False):
                        fresh.append(job)
                if first_time:
                    store.mark_seeded(name)
                    if kept:
                        seeded_summary.append(f"{name} : {kept}")
                h["kept_this_run"] = kept
                h["status"] = "ok" if listings or fetcher.empty_ok else "vide"
                if listings or fetcher.empty_ok:
                    h["last_ok"] = now()
                    h["failures"] = 0
                else:
                    h["failures"] = h.get("failures", 0) + 1
            except TimeUp:
                if time.monotonic() - t_run >= hard - 1:
                    raise                             # le passage entier est au bout de son temps
                h["status"], h["error"] = "erreur", f"le site ne répond plus : lecture coupée après {per_source // 60} min"
                h["failures"] = h.get("failures", 0) + 1
                log.error("  ⏱ coupée après %d min, le robot passe à la suivante", per_source // 60)
            except Postponed as e:
                # le site demande une pause (ex. Workday) : pas une panne, la source sera lue au prochain passage
                h["status"] = "en attente"
                h["error"] = str(e)
                log.info("  ⏸ %s", e)
            except Exception as e:
                h["status"] = "erreur"
                h["error"] = f"{type(e).__name__}: {str(e)[:300]}"
                h["failures"] = h.get("failures", 0) + 1
                log.error("  ERREUR %s", h["error"])
            if h.get("status") in ("erreur", "vide"):
                h["page"] = fetcher.page_info
                h["links_found"] = h["keyword_matches"] = 0
            else:
                h.pop("page", None)
            monitor.record(h, time.monotonic() - t0)
            h["diag"] = monitor.diagnose(comp, h)
            if time.monotonic() - t0 >= 20:
                log.info("  (%d s)", time.monotonic() - t0)
            if h["diag"]["level"] in ("warn", "bad"):
                log.info("  → %s. %s", h["diag"]["title"], h["diag"]["why"])
            store.health[name] = h
            progress.emit(state="company", company=name, i=i + 1, n=len(companies), status=h.get("status"),
                          links=h.get("links_found", 0), kept=h.get("kept_this_run", 0), error=(h.get("error") or "")[:160])
      except TimeUp:
        cut = True
        log.error("⏱ %s bloque le passage (plus de %d min au total) : arrêtée, lue en dernier la prochaine fois", name, hard // 60)
        store.health[name] = dict(store.health.get(name, {}), checked_at=now(), status="erreur",
                                  error="le site ne répond plus assez vite : lecture arrêtée pour ne pas bloquer le passage",
                                  failures=store.health.get(name, {}).get("failures", 0) + 1)
        if name in all_names:
            store.state["next_company"] = (all_names.index(name) + 1) % len(all_names)
    finally:
        if hasattr(signal, "SIGALRM"):
            signal.alarm(0)
        fetcher.close()

    if args.diagnose:
        _save(store.dir / "diagnose.json", {"at": now(), "companies": diagnose})
        log.info("\nDiagnostic écrit dans docs/data/diagnose.json")
        return 0

    n_ghost = ghost.refresh(store, history, cfg, run_start)
    if n_ghost:
        log.info("👻 %d annonce(s) fantôme(s) rangée(s) à part", n_ghost)
    fresh = [j for j in fresh if j["id"] in store.jobs and not j.get("ghost")]
    notifier.new_jobs(fresh)
    if seeded_summary:
        notifier.send("JobHunter est en route ✅",
                      "Offres déjà en ligne ajoutées au site (sans notif) : " + ", ".join(seeded_summary)
                      + ". Tu seras notifié pour chaque nouvelle offre à partir de maintenant.",
                      click=notifier.site_url or None, tags=["tada"])
    meta = {"updated": now(), "keywords": crit.keywords, "contracts": crit.contracts,
            "zones": sorted(crit.zone_labels), "max_experience_years": crit.max_experience_years,
            "companies": all_names}
    from .llm import STATUS as ai_status
    if ai_status["ok"] or ai_status["errors"]:
        meta["ai"] = dict(ai_status, at=now())
    else:
        old = (json.loads((store.dir / "meta.json").read_text(encoding="utf-8")) if (store.dir / "meta.json").exists() else {}).get("ai")
        if old:
            meta["ai"] = old
    # Surveillance : diagnostic de chaque source, une seule notification groupée en cas de changement
    for n, x in store.health.items():
        x["diag"] = monitor.diagnose(comps.get(n, {}), x)
    if not args.only:
        down, up, store.state["alerts"] = monitor.changes(store.health, store.state.get("alerts") or {}, alert_after)
        link = (notifier.site_url.rstrip("/") + "/?tab=health") if notifier.site_url else None
        if down:
            notifier.send(f"⚠ {len(down)} source{'s' if len(down) > 1 else ''} en panne", monitor.alert_text(down, store.health),
                          tags=["warning"], priority=3, click=link)
        if up:
            notifier.send(f"✅ {len(up)} source{'s' if len(up) > 1 else ''} repartie{'s' if len(up) > 1 else ''}", ", ".join(up), priority=2, click=link)
        lv = [x["diag"]["level"] for x in store.health.values()]
        monitor.save_run(store.dir / "runs.json", {"start": run_start, "end": now(), "min": round((time.monotonic() - t_run) / 60, 1),
                                                    "sources": len(lv), "bad": lv.count("bad"), "warn": lv.count("warn"),
                                                    "new": len(fresh), "cut": cut or bool(store.state.get("next_company"))})
    store.save(meta)
    cvgen.publish_base()
    progress.emit(state="done", fresh=len(fresh), total=len(store.jobs))
    log.info("\nTerminé : %d nouvelle(s) offre(s), %d notif(s) envoyée(s), %d contrôle(s) IA.",
             len(fresh), notifier.sent, ai.calls)
    return 0


if __name__ == "__main__":
    sys.exit(run())
