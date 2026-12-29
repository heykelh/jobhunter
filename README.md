# JobHunter

Veille automatique des offres d'emploi **directement sur les sites carrière** d'une vingtaine d'entreprises, plus les grands sites d'emploi (France, Suisse, Luxembourg).
Les offres qui correspondent aux critères arrivent sur un site privé et en notification **ntfy** sur le téléphone, avec un **CV adapté à l'offre en un clic** (modifiable, téléchargeable en Word et en PDF).

- Robot : **GitHub Actions**, plusieurs passages par jour de 6 h à minuit (heure de Paris)
- Site : **Vercel**, protégé par mot de passe
- Notifications : **ntfy**
- CV : adaptation par règles et reformulation par IA (**Groq**, gratuit)
- Coût : 0 €

---

## Sommaire

1. [Comment ça marche](#1-comment-ça-marche)
2. [Le tri des offres](#2-le-tri-des-offres)
3. [Utiliser le site](#3-utiliser-le-site)
4. [Modifier les critères](#4-modifier-les-critères)
5. [Ajouter une entreprise](#5-ajouter-une-entreprise)
6. [Vérifier que tout tourne](#6-vérifier-que-tout-tourne)
7. [Installation (depuis zéro)](#7-installation-depuis-zéro)
8. [Organisation du code](#8-organisation-du-code)
9. [Confidentialité](#9-confidentialité)
10. [Dépannage](#10-dépannage)

---

## 1. Comment ça marche

```
GitHub Actions (toutes les 30 min, en pratique 5 à 7 passages par jour)
   │
   ├─ 1. lit la liste des offres de chaque entreprise (RSS, API, page web, navigateur Chromium)
   ├─ 2. garde les titres avec un mot-clé (data, analyst…) et sans mot exclu (senior, stage…)
   ├─ 3. ouvre chaque nouvelle fiche : lieu → pays, contrat, expérience demandée
   ├─ 4. fait relire l'expérience par l'IA, qui doit citer la phrase exacte de la fiche
   ├─ 5. envoie une notif ntfy (drapeau du pays + lien)
   └─ 6. enregistre tout dans docs/data/ (commit "Offres …")

Bouton « Générer mon CV » sur une offre → workflow « JobHunter CV » → docs/data/cv/<id>.json
                    │
                    ▼
      Vercel publie docs/ → site JobHunter (mot de passe)
```

Au **premier passage** pour une entreprise, les offres déjà en ligne sont ajoutées au site **sans notification**, pour éviter une rafale. Ensuite, chaque nouvelle offre retenue déclenche une notif.

Un passage s'arrête de lui-même après 38 minutes (`time_budget_minutes`). Le passage suivant reprend là où il s'était arrêté, pour que les dernières entreprises de la liste ne soient jamais oubliées.

---

### Surveillance : savoir si tout marche, et sinon pourquoi

Onglet **État du robot** du site (visible depuis chaque page) : état des 3 robots, durée des derniers passages, et pour chaque source en panne la cause et quoi faire. Une notification groupée arrive quand une source tombe en panne (3 passages ratés) ou repart.

- `jobhunter/monitor.py` : traduit les erreurs en causes (robot refusé, site muet, page changée, Workday…).
- `jobhunter/watchdog.py` et le workflow **Surveillance** (3 fois par jour) : vérifient sur GitHub que les robots tournent et publient ; préviennent si un robot est bloqué.
- Une source refusée ou muette est mise au repos : essayée deux fois par jour. Une source qui dépasse `max_minutes_per_source` est coupée.

### Trois listes : sites carrière, sites d'emploi, Canada

| Liste | Sources | Réglages | Robot (GitHub Actions) | Données |
|---|---|---|---|---|
| Sites carrière (page d'accueil) | une cinquantaine d'entreprises : groupe SNCF et filiales (Connect & Tech, Keolis, Geodis, Hexafret), RATP, Eurostar, constructeurs (Alstom, Siemens Mobility, Hitachi Rail, Wabtec), ingénieries (Systra, Egis, Setec), SGP, IDFM, Transdev, Getlink, ESN (Sopra Steria, Capgemini, Akkodis, ALTEN, Expleo, Segula), banques… | `config.yaml` | **JobHunter**, toutes les 30 min | `docs/data/` |
| Sites d'emploi (`?p=boards`) | Welcome to the Jungle, HelloWork, jobs.ch, jobup.ch, Moovijob, France Travail (si clés ajoutées) ; APEC désactivé : anti-robot | `config_boards.yaml` (reprend les critères de `config.yaml`) | **JobHunter sites d'emploi**, toutes les 2 h | `docs/data/boards/` |
| Canada (`?p=canada`) | Guichet-Emplois (site officiel, filtre candidats internationaux), Welcome to the Jungle Canada et 14 employeurs ; seules les offres qui acceptent par écrit un candidat sans permis de travail sont gardées | `config_canada.yaml` (reprend les critères de `config.yaml`, zone Canada) | **JobHunter Canada**, toutes les 6 h | `docs/data/canada/` |

On passe de l'une à l'autre avec le sélecteur en haut du site. Chaque page a son bouton « Lancer une recherche ». Une offre déjà présente dans une liste n'est pas ajoutée aux autres. Le suivi des candidatures et les CV sont communs aux trois listes.

## 2. Le tri des offres

Une offre est retenue seulement si elle passe **toutes** les étapes. Sinon, elle est rangée dans l'onglet **Écartées** du site, avec la raison.

| Étape | Règle | Exemple de rejet |
|---|---|---|
| Titre | contient un mot-clé (`keywords`) | « Mécanicien avion » |
| Titre | ne contient aucun mot exclu (`exclude_title`) | « Senior Data Analyst », « Stage… », « Team Leader… », « …Datacenter » |
| Lieu | Île-de-France, Suisse ou Luxembourg (page Canada : Canada) | « Data Analyst, Lyon » |
| Permis de travail (page Canada) | l'offre dit qu'elle accepte un candidat sans permis canadien (Guichet-Emplois « with or without a valid Canadian work permit », EIMT demandée, Mobilité francophone, visa pris en charge) ; aucune mention = écartée | « You must be authorized to work in Canada » |
| Stage déguisé | « Type de contrat : Stage », « stage de 6 mois », « gratification »… même si « CDD » figure aussi | « Data Visualization Analyst, stage 6 mois » |
| Allemand (tous pays) | l'offre exige l'allemand, est rédigée en allemand ou porte (m/w/d) ; « l'allemand est un atout » reste accepté | « Data Analyst (m/w/d) » |
| Contrat | CDI ou CDD ; contrat non précisé = gardée avec la mention « Contrat non précisé » | « Alternance », « VIE » |
| Expérience | 2 ans maximum (`max_experience_years`), trouvée sur la fiche ou par l'IA (non précisée = écartée) | « Niveau d'expérience : 3 - 5 ans » |
| IA | relit l'expérience sur la fiche | « vous justifiez d'une expérience réussie de plusieurs années… » |

### La lecture de l'expérience est volontairement stricte

1. Un **champ étiqueté** de la fiche passe avant tout : « Niveau minimum d'expérience : 3 - 5 ans », « Experience level: Mid-Senior », « Niveau : Confirmé ».
2. Si la fiche cite **plusieurs durées**, c'est la **plus exigeante** qui compte. Une offre qui dit « première expérience » puis « 5 ans en gestion de projet » est écartée.
3. Les formules sans chiffre (« solide expérience », « plusieurs années », « several years », « mehrjährige Erfahrung ») valent **3 ans**.
4. Les nombres écrits en lettres sont compris (« trois ans », « three years », « drei Jahre »).
5. L'ancienneté de l'entreprise (« fort de 40 ans d'expérience ») est ignorée.
6. Exception : un titre qui contient « Junior » ou « Jeune diplômé » passe quand même.

Ensuite, **l'IA relit chaque fiche retenue** (40 au maximum par passage). Elle doit recopier la phrase exacte de l'offre qui justifie sa réponse. Si cette phrase n'existe pas dans la fiche, son avis est ignoré. Le rejet affiche la citation, par exemple :
`expérience demandée ≥ 3 ans (lu par l'IA) « 3 à 5 ans d'expérience sur un poste similaire »`.

Quand les règles changent (constante `RULES_VERSION` dans `jobhunter/__main__.py`), les offres **déjà affichées sont revérifiées** : le robot rouvre leur fiche, 12 par entreprise et par passage, et retire celles qui ne passent plus.

### Annonces fantômes

Onglet **Fantômes** du site : les offres qui ressemblent à de fausses annonces sont sorties des listes et ne déclenchent plus de notif. Chaque liste garde l'historique des publications (`docs/data/history.json`, `docs/data/boards/history.json`) et compte des points :

| Signal | Points |
|---|---|
| republiée 2 fois ou plus sous une nouvelle adresse, après avoir disparu | 2 |
| republiée 1 fois | 1 |
| en ligne depuis plus de 90 jours (60 jours : 1 point) | 2 |
| date de publication rafraîchie sur la même annonce | 1 |
| texte de vivier (« vivier », « candidature spontanée », « talent pool », « future opportunities »…) | 2 |
| cabinet qui cache son client (« pour l'un de nos clients ») | 1 |
| même intitulé publié 3 fois ou plus en même temps | 1 |
| employeur de ta liste `ghost.employers` dans `config.yaml` | 2 |

À partir de 2 points (`ghost.min_score`), l'annonce passe en fantôme, avec ses raisons. Sur le site, **Signaler fantôme** range une offre à la main, **Ce n'est pas une fantôme** la remet dans la liste (choix gardés sur ton appareil).

### Catégories par pays

Chaque offre est rangée dans un pays : 🇫🇷 France, 🇨🇭 Suisse, 🇱🇺 Luxembourg. Le pays apparaît en boutons sur le site et en drapeau dans les notifs.


Avec `require_sponsor: true` dans `country_rules`, les employeurs non sponsors sont écartés.
Pour assouplir les règles dans un seul pays, utilise `country_rules` dans `config.yaml` :

```yaml
country_rules:
  Suisse:
    max_experience_years: 3
```

---

## 3. Utiliser le site

Adresse : https://jobhunter-docs.vercel.app/. Le navigateur demande l'identifiant et le mot de passe (voir [§ 9](#9-confidentialité)).

- **En haut** : ce qui est arrivé **depuis ta dernière visite** (une visite = une session ; après 30 min d'absence, la suivante commence), puis 4 compteurs : offres en ligne, nouvelles depuis ta visite, candidatures en cours, candidatures à relancer.
- **Offres** : boutons par pays, recherche, filtre par entreprise, tri « Plus récentes » ou « Meilleure correspondance », « Nouvelles », « Masquer suivies ».
- Chaque carte affiche :
  - le **score de correspondance** 🎯 : la part des compétences demandées dans la fiche que l'on retrouve dans ton CV de base (vert ≥ 70 %, orange 40-69 %, rouge < 40 %). En dépliant « Compétences demandées », tu vois celles que tu as (✓) et celles qui manquent (✗) ;
  - la date de publication sur le site d'origine et la date de récupération ;
  - le lieu, le contrat et l'expérience ;
  - les boutons **Voir et postuler**, **CV pour cette offre**, le menu **Suivi** et **Masquer**.
- **Mes candidatures** : les étapes À postuler → Postulé → Entretien → Refus / Offre, avec la date d'envoi (J+n), une note libre et le bouton **J'ai relancé**. Une candidature passe **⏰ À relancer** 7 jours après l'envoi ou après la dernière relance. Ce suivi est enregistré **sur l'appareil** (il n'est pas partagé entre ton PC et ton téléphone).
- **Écartées** : les offres rejetées et la raison. Utile pour vérifier que le tri ne jette rien de bon.
- **Sources** : l'état de chaque entreprise (ok / vide / erreur), le nombre de liens trouvés et le dernier succès.

### Installer le site comme une appli

- **Android (Chrome)** : bouton **📲 Installer l'appli** en haut de la page, ou menu ⋮ → *Installer l'application*.
- **iPhone (Safari)** : bouton *Partager* → *Sur l'écran d'accueil* (un bandeau le rappelle).

L'icône JobHunter apparaît sur l'écran d'accueil et le site s'ouvre en plein écran.

### Le CV par offre

Le CV n'est **plus généré pour chaque offre** (trop d'appels à l'IA) : sur une offre, **CV pour cette offre** puis **Générer mon CV**. Le workflow « JobHunter CV » rouvre la fiche, adapte le CV (1 appel IA) et l'enregistre ; la page l'affiche dès qu'il est prêt (1 à 3 min), sans attendre la mise à jour du site. « Partir de mon CV de base » évite l'attente.

`cv.html?id=…` ouvre un éditeur avec un aperçu A4. Tout est modifiable et les changements restent enregistrés sur ton appareil. Deux boutons : **Télécharger en Word** et **Télécharger en PDF**.
Le CV de base est dans `cv/base_cv.json`. Le téléphone et l'email ne sont **pas** dans le dépôt : saisis-les une fois dans l'éditeur, ils sont gardés sur ton appareil.

---

## 4. Modifier les critères

Tout se règle dans **`config.yaml`**. Tu peux le modifier directement sur GitHub (icône crayon, puis *Commit*). Le passage suivant en tient compte.

| Réglage | Rôle |
|---|---|
| `keywords` | mots dont le titre doit contenir au moins un (ex. `data`, `analyst`, `daten`) |
| `exclude_title` | mots qui écartent un titre d'office |
| `contracts` | `[CDI, CDD]` |
| `max_experience_years` | expérience maximum demandée (2) |
| `zones` | `ile-de-france`, `luxembourg`, `suisse`, `malaisie`, `oman` |
| `country_rules` | réglages propres à un pays |
| `unknown_contract` / `unknown_experience` / `unknown_location` | `keep` ou `drop` quand l'info manque |
| `experience_ai`, `experience_ai_per_run` | contrôle IA de l'expérience |
| `notify.max_per_run` | au-delà, une seule notif récapitulative |
| `time_budget_minutes` | durée maximum d'un passage |
| `match_backfill_per_company` | offres déjà affichées dont le score est calculé par passage (8) |

---

## 5. Ajouter une entreprise

1. Copie un bloc dans `companies:` de `config.yaml`, en choisissant le type de site le plus proche :

| `source` | Pour quel site | Exemple déjà en place |
|---|---|---|
| `rss` | flux RSS (le plus fiable) | Air France, Bouygues Telecom |
| `workday` | sites `*.myworkdayjobs.com` | Eiffage, Julius Baer |
| `json` | API JSON publique | AXA |
| `sequence` | fiches à numéro croissant | EDF / Enedis |
| `wttj` + `org_names` | une ou plusieurs entreprises cherchées par leur nom sur Welcome to the Jungle | Keolis, Compagnies aériennes |
| `html` | page de résultats ; `render: true` si le site est en JavaScript | SNCF, VINCI, L'Oréal… |

Options utiles pour `html` :
- `{q}` dans l'URL est remplacé par chaque mot-clé, `{page}` par `pages`, `{offset}` par `offsets` ;
- `link_pattern` est le morceau d'URL propre aux fiches (ex. `/job/`) ;
- `default_location` sert de lieu si la fiche n'en donne pas ;
- `enabled: false` désactive une entreprise sans supprimer son bloc ;
- `aggregator: true` pour un site d'annonces (jobs.ch, HelloWork, StepStone…) : la carte affiche le vrai employeur (« via jobs.ch »), et une annonce déjà vue ailleurs n'est pas ajoutée deux fois.

2. Lance le workflow en mode **diagnose** (voir § 6), avec le nom de l'entreprise dans *only*. Le log montre les liens et les titres trouvés.
3. Si rien ne remonte, envoie le log à Claude pour ajuster l'URL ou le `link_pattern`.

---

### France Travail (facultatif, gratuit)

L'API officielle de France Travail donne ses offres et celles de ses sites partenaires, avec la description complète.
1. Crée un compte sur francetravail.io, puis une application avec l'API **Offres d'emploi v2**.
2. Dans GitHub → Settings → Secrets and variables → Actions, ajoute `FT_CLIENT_ID` et `FT_CLIENT_SECRET`.
3. Dans `config_boards.yaml`, passe `enabled: false` à `true` dans le bloc France Travail.

Pour suivre un employeur sur Workday, SmartRecruiters, Greenhouse…, copie un bloc existant du même type dans `config.yaml` ou `config_canada.yaml`.

## 6. Vérifier que tout tourne

- **GitHub → Actions → JobHunter** : un passage vert toutes les 30 min environ. En pratique, GitHub en saute beaucoup et il en reste 5 à 7 par jour.
- **Lancer à la main** : *Run workflow*, puis `mode` :
  - `run` = veille normale ;
  - `diagnose` = test des sources sans notif ni enregistrement d'offres (résultat dans `docs/data/diagnose.json`).
- **Commits « Offres … »** du bot dans l'historique : chaque passage qui trouve du nouveau en crée un.
- **Onglet Sources** du site : une entreprise en *erreur* ou *vide* plusieurs fois de suite a sans doute changé son site. Une notif « ⚠ Source en panne » part après 6 échecs.

### Mettre à jour le code depuis ton PC (PowerShell)

```powershell
git add -A
git commit -m "message"
git pull --rebase
git push
```

Le bot commite souvent : il faut donc **commiter avant** le `pull --rebase`. En cas de conflit dans `docs/data` ou `state`, garde la version du bot :

```powershell
git checkout --ours docs/data state
git add docs/data state
git rebase --continue
git push
```

---

## 7. Installation (depuis zéro)

1. **ntfy** : installe l'app et abonne-toi à un topic difficile à deviner.
2. **GitHub** : dépôt `jobhunter` contenant ce dossier.
   Dans *Settings → Secrets and variables → Actions*, ajoute :
   - `NTFY_TOPIC` : le nom du topic (obligatoire) ;
   - `GROQ_API_KEY` : clé gratuite sur console.groq.com, pour les CV reformulés et le contrôle IA de l'expérience (recommandé) ;
   - `NTFY_TOKEN` : facultatif, seulement pour un serveur ntfy protégé.
3. **Actions** : onglet Actions, activer les workflows, puis *Run workflow* une première fois.
4. **Vercel** : *Add New Project* et importer le dépôt, avec :
   - Root Directory : `docs` ;
   - Framework : **Other** ;
   - Build et Install Command : vides.
5. **Mot de passe du site** : dans Vercel, *Settings → Environment Variables* :
   - `SITE_PASSWORD` : ton mot de passe ;
   - `SITE_USER` : facultatif, `heykel` par défaut.

   Puis *Deployments → … → Redeploy*.
6. **Bouton « Lancer une recherche maintenant »** (facultatif) :
   - sur GitHub, *Settings* (de ton compte) → *Developer settings* → *Personal access tokens* → *Fine-grained tokens* → *Generate new token* : accès au seul dépôt `jobhunter`, permissions **Actions : Read and write** et **Contents : Read-only** (pour lire le CV dès qu'il est prêt) ;
   - dans Vercel, *Settings → Environment Variables* : `GH_TOKEN` = ce jeton, et `NTFY_TOPIC` = le même nom de topic que dans les secrets GitHub (il sert à lire l'avancement) ;
   - *Redeploy*. Le bouton lance alors le robot et affiche, source par source, ce qu'il est en train de lire. L'avancement passe par un canal ntfy séparé (`<topic>-live`) auquel ton téléphone n'est pas abonné.
7. **Test local** (facultatif) :
   ```powershell
   pip install requests beautifulsoup4 lxml PyYAML pytest
   python -m pytest -q
   ```

---

## 8. Organisation du code

```
jobhunter/                     ← racine du dépôt
├─ config.yaml                 critères + liste des entreprises
├─ config_boards.yaml          sites d'emploi FR/CH/LU (mêmes critères)
├─ config_canada.yaml          Canada : offres ouvertes sans permis de travail
├─ requirements.txt
├─ .github/workflows/jobhunter.yml   robot des sites carrière
├─ .github/workflows/boards.yml      robot des sites d'emploi
├─ .github/workflows/canada.yml      robot Canada
├─ .github/workflows/cv.yml          CV d'une offre, à la demande
├─ jobhunter/                  le robot (Python)
│  ├─ __main__.py              déroulé d'un passage (tri, revérification, notifs)
│  ├─ cv_ondemand.py           CV d'une seule offre (bouton du site)
│  ├─ ghost.py                 détection des annonces fantômes
│  ├─ sources.py               lecture des sites : RSS, HTML, JSON, Workday, navigateur, fiches
│  ├─ filters.py               mots-clés, contrat, expérience, lieu → pays
│  ├─ ai_check.py              contrôle IA de l'expérience (avec citation vérifiée)
│  ├─ match.py                 score de correspondance offre / CV
│  ├─ sponsors.py              registre britannique des sponsors de visa
│  ├─ llm.py                   appel à l'IA Groq (erreur exacte affichée, modèle de secours)
│  ├─ cv.py                    adaptation du CV à une offre
│  ├─ notify.py                notifications ntfy
│  └─ store.py                 fichiers JSON (offres, écartées, état des sources)
├─ cv/base_cv.json             CV de référence (sans téléphone ni email)
├─ docs/                       le site publié par Vercel
│  ├─ index.html               liste des offres
│  ├─ cv.html, cv-docx.js, cv-pdf.js   éditeur et export du CV
│  ├─ middleware.js, package.json      mot de passe du site
│  ├─ api/run.js               bouton « Lancer une recherche » (lance GitHub Actions, lit l'avancement)
│  ├─ manifest.webmanifest, sw.js, icon-*.png, apple-touch-icon.png   appli installable
│  ├─ kanit.css                police Kanit intégrée (licence SIL OFL) ; les drapeaux sont intégrés à index.html
│  └─ data/                    écrit par le robot : jobs.json, rejected.json, health.json, cv/…
├─ state/state.json            mémoire du robot (entreprises déjà initialisées, curseurs)
└─ tests/test_filters.py       tests des filtres (python -m pytest -q)
```

---

## 9. Confidentialité

- **Le site** est protégé par mot de passe (`docs/middleware.js`, variable `SITE_PASSWORD` dans Vercel). Sans la variable, le site affiche « Site verrouillé » au lieu de s'ouvrir.
- **Le dépôt GitHub** : s'il est public, les fichiers `docs/data/` (offres et CV générés) restent lisibles sur GitHub, même avec le site protégé. Pour tout cacher, passe le dépôt en **privé** (*Settings → General → Danger Zone → Change visibility*). Vercel continue de fonctionner avec un dépôt privé.
  - Attention : en privé, GitHub Actions est limité à **2 000 minutes par mois** gratuites. Vérifie la durée moyenne d'un passage dans l'onglet Actions. Il faut que *durée × passages par jour × 30* reste sous 2 000. Sinon, espace les passages dans le `cron` du workflow (ex. `"7 6-20/2 * * *"` = toutes les 2 h).
- Le topic ntfy est dans les **secrets** GitHub, jamais dans le code.
- Le téléphone et l'email du CV ne sont jamais envoyés sur GitHub.

---

## 10. Dépannage

| Symptôme | Cause probable | Solution |
|---|---|---|
| `git push` refusé (*fetch first*) | le bot a commité entre-temps | `git pull --rebase` puis `git push` |
| *cannot pull with rebase: You have unstaged changes* | modifs pas encore commitées | commiter d'abord (voir § 6) |
| Une entreprise reste à 0 offre | site modifié ou bloqué | mode `diagnose`, puis ajuster l'URL ou le `link_pattern` |
| Offre retenue alors qu'elle demande trop d'expérience | formulation non reconnue | envoyer l'URL de l'offre à Claude pour ajouter la formule |
| Bonne offre dans « Écartées » | règle trop stricte | lire la raison et la citation, puis ajuster `exclude_title`, `max_experience_years` ou `country_rules` |
| Page « Site verrouillé » | `SITE_PASSWORD` absent | l'ajouter dans Vercel puis *Redeploy* |
| Peu de passages par jour | limitation de GitHub sur les tâches planifiées | normal ; *Run workflow* à la main si besoin |
| Passage coupé (*timeout*) | trop d'entreprises lentes | le robot reprend au même endroit ; baisser `max_details_per_company` si ça se répète |
