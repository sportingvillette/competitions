# ffhb_json.py
# Lecture des pages ffhandball.fr SANS navigateur : chaque page contient ses données en JSON
# dans ses balises <smartfire-component name="..." attributes="...">.
#   competitions---rencontre-list          matchs d'une journée
#   competitions---mini-classement-or-ads  classement de la poule
#   competitions---poule-selector          poule et liste des journées (NE PAS confondre avec
#                                          calendar-button, qui liste toute la compétition)
#   competitions---rencontre-salle         gymnase, sur la page d'un match
# Ne garder que ces champs : les pages de match contiennent aussi des noms de joueurs et
# d'arbitres, qui ne doivent jamais être enregistrés (dépôt public).
import datetime
import json
import re
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

import pandas as pd
from bs4 import BeautifulSoup, SoupStrainer

from scrape_ffhb import clean_text, strip_postal_code, title_case_fr

USER_AGENT = "sv-scraper-ffhb/1.0"
MAX_PARALLEL = 4          # requêtes simultanées au maximum, pour rester raisonnable avec le site
RETRY_DELAYS = (3, 10, 30)  # secondes entre les tentatives
SALLE_REVERIF_JOURS = 14  # un match à venir peut changer de salle

FR_MONTHS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
             "septembre", "octobre", "novembre", "décembre"]
FR_WEEKDAYS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]

_page_cache = {}  # url -> composants, le temps d'un run


def _download(url: str) -> str:
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            # Refus ou page absente : insister ne sert à rien (et on ne contourne pas un refus).
            if e.code in (401, 403, 404, 410) or attempt == len(RETRY_DELAYS):
                print(f"  ⚠ HTTP {e.code} : {url}")
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == len(RETRY_DELAYS):
                raise
        time.sleep(RETRY_DELAYS[attempt])


def parse_components(html: str) -> dict:
    """{nom du composant: données}."""
    soup = BeautifulSoup(html, "lxml", parse_only=SoupStrainer("smartfire-component"))
    result = {}
    for tag in soup.find_all("smartfire-component"):
        try:
            result[tag.get("name")] = json.loads(tag.get("attributes") or "")
        except ValueError:
            pass
    return result


def get_page(url: str) -> dict:
    if url not in _page_cache:
        _page_cache[url] = parse_components(_download(url))
    return _page_cache[url]


def _component(components: dict, name: str, url: str) -> dict:
    """Composant obligatoire : son absence (page d'erreur, site modifié) est une erreur, jamais
    « pas de données », pour ne rien effacer."""
    if name not in components:
        raise ValueError(f"composant {name} absent de {url}")
    return components[name]


def _classement(components: dict) -> list:
    return components.get("competitions---mini-classement-or-ads", {}).get("classements") or []


def poule_teams(url: str) -> list:
    """Équipes d'une poule ([] si la page est illisible)."""
    try:
        components = get_page(url)
    except Exception as e:
        print(f"  ⚠ Lecture impossible ({e}) : {url}")
        return []
    return [clean_text(c["equipe_libelle"]) for c in _classement(components)]


def format_date(iso: str) -> str:
    """'2026-09-13T16:00:00+02:00' -> 'dimanche 13 septembre 2026 à 16H00' (heure française,
    déjà donnée par la FFHB)."""
    d = datetime.datetime.fromisoformat(iso)
    return (f"{FR_WEEKDAYS[d.weekday()]} {d.day} {FR_MONTHS[d.month - 1]} {d.year} "
            f"à {d.hour:02d}H{d.minute:02d}")


def format_range(debut: str, fin: str) -> str:
    """Plage d'une journée sans date fixée : '9 janvier 2027 au 10 janvier 2027'."""
    def one(s):
        d = datetime.date.fromisoformat(s[:10])
        return f"{d.day} {FR_MONTHS[d.month - 1]} {d.year}"
    return f"{one(debut)} au {one(fin)}" if debut and fin else ""


def match_rows(data: dict, base_url: str, journee: int, plage: str) -> list:
    """Lignes calendrier d'une journée, mêmes colonnes que scrape_ffhb.extract_matches."""
    rows = []
    for m in data.get("rencontres") or []:
        score_dom = clean_text(str(m.get("equipe1Score") or ""))
        score_ext = clean_text(str(m.get("equipe2Score") or ""))
        joue = score_dom.isdigit() and score_ext.isdigit()
        date = m.get("date")
        rows.append({
            "journée": journee,
            "date/heure": format_date(date) if date else plage,
            "date_confirmee": bool(date),
            "domicile": clean_text(m.get("equipe1Libelle")),
            "extérieur": clean_text(m.get("equipe2Libelle")),
            "score": f"{score_dom} - {score_ext}" if joue else "",
            "lien": f"{base_url}rencontre-{m['ext_rencontreId']}/",
        })
    return rows


def scrape_poule(base_url: str, on_journee=None):
    """Retourne (calendrier_df, classement_df, num_journees). Lève une exception si une seule
    page de la poule est illisible : l'appelant garde alors les données précédentes."""
    components = get_page(base_url)
    selector = _component(components, "competitions---poule-selector", base_url)
    poule = selector["selected_poule"]
    if not re.search(r"/poule-\d+/", base_url):
        base_url = f"{base_url.rstrip('/')}/poule-{poule['ext_pouleId']}/"
        print(f"  URL de poule résolue -> {base_url}")
    plages = {
        int(j["journee_numero"]): format_range(j.get("date_debut"), j.get("date_fin"))
        for j in json.loads(poule.get("journees") or "[]")
    }
    if not plages:
        raise ValueError(f"aucune journée dans {base_url}")
    print(f"{len(plages)} journée(s) détectée(s).")
    if on_journee:
        on_journee(0, max(plages))

    pages = {}
    with ThreadPoolExecutor(MAX_PARALLEL) as pool:
        futures = {pool.submit(get_page, f"{base_url}journee-{j}/"): j for j in plages}
        for done, future in enumerate(as_completed(futures), start=1):
            pages[futures[future]] = future.result()
            if on_journee:
                on_journee(done, len(plages))

    rows = []
    for j in sorted(plages):
        url = f"{base_url}journee-{j}/"
        data = _component(pages[j], "competitions---rencontre-list", url)
        rows += match_rows(data, base_url, j, plages[j])

    classement = [
        {"Pos.": c["place"], "Club": clean_text(c["equipe_libelle"]), "Points": c["point"]}
        for c in _classement(pages[min(plages)])
    ]
    return pd.DataFrame(rows), (pd.DataFrame(classement) if classement else None), max(plages)


def parse_salle(components: dict) -> dict:
    e = components.get("competitions---rencontre-salle", {}).get("equipement") or {}
    gymnase = title_case_fr(clean_text(e.get("libelle")))
    rue = clean_text(e.get("rue"))
    ville = title_case_fr(strip_postal_code(clean_text(e.get("ville"))))
    return {"gymnase": gymnase, "ville": ville,
            "adresse_complete": ", ".join(t for t in [gymnase, rue, ville] if t)}


def needs_salle(row, cached, today: datetime.date) -> bool:
    """Ouvrir la page d'un match seulement s'il a une date confirmée et pas encore de gymnase,
    ou s'il se joue dans les 14 prochains jours."""
    if not row["date_confirmee"]:
        return False
    if not cached:
        return True
    m = re.search(r"(\d{1,2}) (\S+) (\d{4})", row["date/heure"])
    if not m or m.group(2) not in FR_MONTHS:
        return False
    day = datetime.date(int(m.group(3)), FR_MONTHS.index(m.group(2)) + 1, int(m.group(1)))
    return not row["score"] and 0 <= (day - today).days <= SALLE_REVERIF_JOURS


def enrich_salle(team_df: pd.DataFrame, salle_cache: dict, on_match=None, today=None) -> pd.DataFrame:
    """Équivalent de scrape_ffhb.enrich_salle. Une page en erreur, ou sans gymnase, garde la
    salle déjà connue."""
    today = today or datetime.date.today()
    rows = team_df.to_dict("records")
    empty = {"gymnase": "", "ville": "", "adresse_complete": ""}
    salles = [salle_cache.get(r["lien"]) or empty for r in rows]
    wanted = [i for i, r in enumerate(rows) if needs_salle(r, salle_cache.get(r["lien"]), today)]
    with ThreadPoolExecutor(MAX_PARALLEL) as pool:
        futures = {pool.submit(get_page, rows[i]["lien"]): i for i in wanted}
        for done, future in enumerate(as_completed(futures), start=1):
            i = futures[future]
            try:
                salle = parse_salle(future.result())
                if salle["gymnase"]:
                    salles[i] = salle
            except Exception as e:
                print(f"  ⚠ Page du match illisible ({e}) : {rows[i]['lien']}")
            if on_match:
                on_match(done, len(wanted), False)
    print(f"  {len(wanted)} page(s) de match ouverte(s) sur {len(rows)}.")
    team_df = team_df.copy()
    for col in ("gymnase", "ville", "adresse_complete"):
        team_df[col] = [s[col] for s in salles]
    ordered = [c for c in team_df.columns if c not in ("lien", "adresse_complete")]
    return team_df[ordered + ["lien", "adresse_complete"]]
