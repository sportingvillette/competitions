# scrape_ffhb_club.py
# Scrape le calendrier/classement de toutes les equipes du club listees dans le Google Sheet.
#
# Usage interactif (local, comme avant) :
#   python scrape_ffhb_club.py
#
# Usage CI (non interactif, utilise par le workflow GitHub Actions) :
#   python scrape_ffhb_club.py sync-mapping --mapping-dir scraper
#   python scrape_ffhb_club.py scrape --mapping-dir scraper --outdir data [--teams id1,id2]
#
# team_mapping.csv est le rapprochement approximatif nom sheet <-> nom FFHB. Il est
# versionne dans le repo et NE DOIT PAS etre ecrase aveuglement a chaque run : une fois
# une ligne corrigee a la main (cas "club porteur" d'une entente, cf CLAUDE.md), elle doit
# etre preservee. sync-mapping n'ajoute que les lignes nouvelles (nouvelles equipes/phases
# apparues dans le sheet), sans toucher aux lignes existantes.
import argparse
import contextlib
import datetime
import functools
import json
import os
import re
import sys
import time
import urllib.request
from difflib import SequenceMatcher

import pandas as pd
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

import ffhb_json

from scrape_ffhb import (
    clean_text,
    slugify,
    parse_table_by_heading,
    scrape_poule_journees,
    normalize_poule_base_url,
    enrich_salle,
    strip_postal_code,
    strip_genre_suffix,
    strip_category_prefix,
    title_case_fr,
    save_if,
    format_score,
    PENALITE,
)

SHEET_CSV_URL = (
    "https://docs.google.com/spreadsheets/d/e/"
    "2PACX-1vT3RqA-z8ANNaXXsYMgh4ynk8LV4EjOnkAqyThzFQ4TcxIUofmVlWg20wyfw-ZmeDettPCjkCgank_3"
    "/pub?output=csv"
)

MAPPING_COLUMNS = [
    "id", "section", "indice", "categorie", "genre", "phase", "niveau", "poule_num",
    "poule_url", "equipe_ffhb_proposee", "confiance", "a_verifier", "candidats_poule",
]

# "json" (défaut) : lit les données des pages sans navigateur (ffhb_json.py).
# "navigateur" : ancien mode Playwright, gardé le temps de la bascule (--mode navigateur).
MODES = ("json", "navigateur")


@contextlib.contextmanager
def ouvrir_page(mode: str):
    """Page Playwright en mode navigateur, None en mode json."""
    if mode == "json":
        yield None
        return
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            yield browser.new_page()
        finally:
            browser.close()


RETRY_TEAM_PAUSE = 30  # secondes avant de retenter une équipe en échec

STOPWORDS = {"entente", "handball", "hb", "club", "association", "asc", "as", "sporting"}

def team_keywords(section: str) -> list:
    section = re.sub(r"\(.*?\)", " ", section)
    tokens = re.findall(r"[A-Za-zÀ-ÿ0-9]+", section.upper())
    return [t for t in tokens if t.lower() not in STOPWORDS and len(t) > 1]

def match_team_name(section: str, candidates: list):
    keywords = team_keywords(section)
    if not keywords or not candidates:
        return None, 0.0, []
    scored = []
    for cand in candidates:
        cand_up = cand.upper()
        # \b sur mot entier : "EST" ne doit pas matcher dans "OUEST"
        hits = sum(1 for k in keywords if re.search(rf"\b{re.escape(k)}\b", cand_up))
        coverage = hits / len(keywords)
        sim = SequenceMatcher(None, " ".join(keywords), cand_up).ratio()
        score = 0.7 * coverage + 0.3 * sim
        scored.append((cand, score))
    scored.sort(key=lambda x: x[1], reverse=True)
    best_name, best_score = scored[0]
    return best_name, best_score, scored

def norm_name(name: str) -> str:
    """Nom d'équipe FFHB pour une comparaison d'égalité : casse et espaces normalisés."""
    return " ".join(str(name or "").split()).casefold()

# Numéro (ou lettre) d'équipe : "11F2 ENTENTE ..." en tête, sinon en fin de nom ("... 3",
# "... - 2", "... (3)", "... B"). Le "(U18)" final n'est pas un numéro.
_TEAM_PREFIX_NUM_RE = re.compile(r"^(11[fm])(\d)\b")
_TEAM_SUFFIX_NUM_RE = re.compile(r"(?:\s*\((\d{1,2})\)|[\s-]+(\d{1,2}|[b-d]))$")

def split_team_number(name: str):
    """Retourne (nom sans numéro, numéro ou "")."""
    n = re.sub(r"\s*\(u\d{2}\)$", "", norm_name(name))
    m = _TEAM_PREFIX_NUM_RE.match(n)
    if m:
        base, number = m.group(1) + n[m.end():], m.group(2)
    else:
        m = _TEAM_SUFFIX_NUM_RE.search(n)
        base, number = (n[:m.start()], m.group(1) or m.group(2)) if m else (n, "")
    return " ".join(base.replace("-", " ").split()), number

def choose_team_name(section: str, candidates: list, p1_name: str = ""):
    """Retourne (nom, confiance, a_verifier). Au moindre doute : nom vide et a_verifier=True.
    Le numéro d'équipe ne se déduit PAS de l'indice (E = 4, F = 3) : seul le nom FFHB de la
    même équipe en phase 1 (p1_name) permet de départager "X 3" et "X 4"."""
    best, score, scored = match_team_name(section, candidates)
    if not best or score < 0.5:
        return "", score, True
    base = split_team_number(best)[0]
    siblings = [c for c in candidates if split_team_number(c)[0] == base]
    close_others = [c for c, sc in scored if score - sc < 0.1 and c not in siblings]
    if close_others:
        return "", score, True
    number = split_team_number(p1_name)[1] if p1_name else ""
    if len(siblings) > 1:
        same = [c for c in siblings if split_team_number(c)[1] == number] if p1_name else []
        return (same[0], score, False) if len(same) == 1 else ("", score, True)
    best_number = split_team_number(best)[1]
    if number and best_number and number != best_number:
        return "", score, True
    return best, score, False

def team_row_id(section: str, indice: str, categorie: str, phase: str) -> str:
    return slugify(f"{section}_{indice}_{categorie}_{phase}")

def load_sheet_teams() -> pd.DataFrame:
    df = pd.read_csv(SHEET_CSV_URL, encoding="utf-8")
    df.columns = [c.strip() for c in df.columns]
    rows = []
    for _, r in df.iterrows():
        # strip_genre_suffix : la colonne Section du Sheet garde légitimement "(F)"/"(G)"
        # (2 sous-sections filles/garçons distinctes), mais team_mapping.csv utilise partout le
        # nom SANS suffixe comme clé de rapprochement — voir sa docstring pour le bug que ça a
        # causé (2026-09-27) quand ce n'était pas encore fait ici.
        section = strip_genre_suffix(clean_text(str(r.get("Section", "") or "")))
        if not section:
            continue
        indice = clean_text(str(r.get("Indice équipe", "") or "")) if pd.notna(r.get("Indice équipe")) else ""
        categorie = clean_val(r.get("Categorie"))
        genre = clean_val(r.get("Genre"))
        for phase, lien_col, niveau_col, poule_col in [
            ("P1", "P1.Lien", "P1.Niveau", "P1.Poule"),
            ("P2", "P2.Lien", "P2.Niveau", "P2.Poule"),
        ]:
            lien = clean_val(r.get(lien_col))
            if not lien.startswith("http"):
                continue
            rows.append({
                "id": team_row_id(section, indice, categorie, phase),
                "section": section,
                "indice": indice,
                "categorie": categorie,
                "genre": genre,
                "phase": phase,
                "niveau": clean_text(clean_val(r.get(niveau_col))),
                "poule_num": clean_val(r.get(poule_col)),
                "lien": lien,
            })
    return pd.DataFrame(rows)

def get_poule_candidates(page, base_url: str) -> list:
    try:
        page.goto(base_url, wait_until="domcontentloaded", timeout=90000)
        page.wait_for_selector("table", timeout=20000)
    except Exception:
        pass
    soup = BeautifulSoup(page.content(), "lxml")
    classement = parse_table_by_heading(soup, ["Classement", "Classement général", "Tableau"])
    if classement is None or classement.empty:
        return []
    club_col = next(
        (c for c in classement.columns if "club" in str(c).lower() or "équipe" in str(c).lower()),
        classement.columns[1] if len(classement.columns) > 1 else classement.columns[0],
    )
    return [clean_text(str(v)) for v in classement[club_col].tolist()]

def fetch_candidates(urls, mode: str = "json") -> dict:
    """{url de poule: [équipes du classement]} (liste vide si la page n'a pas pu être lue)."""
    urls = list(dict.fromkeys(urls))
    if not urls:
        return {}
    candidates = {}
    with ouvrir_page(mode) as page:
        for url in urls:
            print(f"Lecture du classement -> {url}")
            candidates[url] = ffhb_json.poule_teams(url) if page is None else get_poule_candidates(page, url)
    return candidates

def _team_key(t) -> tuple:
    return (clean_val(t.get("section")), clean_val(t.get("indice")), clean_val(t.get("categorie")))

def _poule_id(url: str) -> str:
    m = re.search(r"poule-(\d+)", url or "")
    return m.group(1) if m else ""

def _propose(t, candidates: list, p1_names: dict) -> dict:
    """Champs de rapprochement d'une ligne ; mémorise le nom retenu en phase 1 dans p1_names."""
    p1_name = p1_names.get(_team_key(t), "") if t["phase"] != "P1" else ""
    name, score, a_verifier = choose_team_name(t["section"], candidates, p1_name)
    if t["phase"] == "P1" and name:
        p1_names[_team_key(t)] = name
    label = " ".join(x for x in [t["section"], t["indice"], t["categorie"], f"({t['phase']})"] if x)
    flag = " ⚠ A VERIFIER" if a_verifier else ""
    print(f"  {label} -> {name or '(aucun nom sûr)'}  [confiance {score:.2f}]{flag}")
    return {
        "equipe_ffhb_proposee": name,
        "confiance": str(round(score, 2)),
        "a_verifier": str(a_verifier),
        "candidats_poule": " | ".join(candidates),
    }

def resolve_new_teams(teams: pd.DataFrame, candidates_by_poule: dict, p1_names: dict) -> list:
    """Rapproche chaque ligne de `teams` avec les équipes de sa poule."""
    results = []
    for _, t in teams.iterrows():
        base_url = normalize_poule_base_url(t["lien"])
        row = {k: t[k] for k in ("id", "section", "indice", "categorie", "genre", "phase", "niveau", "poule_num")}
        row["poule_url"] = base_url
        row.update(_propose(t, candidates_by_poule.get(base_url, []), p1_names))
        results.append(row)
    return results

def drop_duplicate_names(mapping: pd.DataFrame, proposed_ids: set) -> None:
    """Deux équipes du club ne reçoivent jamais le même nom dans une même poule et une même
    phase : en cas de collision, les noms proposés pendant ce run sont vidés (les lignes
    existantes, éventuellement corrigées à la main, restent intactes)."""
    seen = {}
    for idx, r in mapping.iterrows():
        if r["equipe_ffhb_proposee"] and r["poule_url"]:
            poule = _poule_id(r["poule_url"]) or r["poule_url"]
            seen.setdefault((poule, r["phase"], norm_name(r["equipe_ffhb_proposee"])), []).append(idx)
    for (_, _, name), indexes in seen.items():
        if len(indexes) < 2:
            continue
        for idx in indexes:
            if mapping.at[idx, "id"] in proposed_ids:
                print(f"  ⚠ {mapping.at[idx, 'id']} : nom « {name} » déjà pris dans la poule, à vérifier.")
                mapping.at[idx, "equipe_ffhb_proposee"] = ""
                mapping.at[idx, "a_verifier"] = "True"

def build_mapping(outdir: str):
    """Régénère team_mapping.csv en entier (usage local/manuel — écrase les corrections)."""
    teams = load_sheet_teams()
    print(f"{len(teams)} entrées équipe x phase avec lien trouvées dans le Google Sheet.\n")
    if teams.empty:
        print("Aucune équipe avec lien à traiter.")
        return

    candidates = fetch_candidates(normalize_poule_base_url(u) for u in teams["lien"])
    mapping_df = pd.DataFrame(resolve_new_teams(teams, candidates, {}))
    drop_duplicate_names(mapping_df, set(mapping_df["id"]))
    path = os.path.join(outdir, "team_mapping.csv")
    mapping_df.to_csv(path, index=False, encoding="utf-8-sig")
    print(f"\n✔ Mapping proposé -> {path}")
    n_verif = int((mapping_df["a_verifier"] == "True").sum())
    print(f"{n_verif} ligne(s) à vérifier manuellement (colonne 'a_verifier').")
    print("Corrigez au besoin la colonne 'equipe_ffhb_proposee' avant de lancer l'option 2.")

def apply_sheet_to_mapping(existing: pd.DataFrame, teams: pd.DataFrame, get_candidates):
    """Reporte la feuille équipes sur le mapping (toutes les colonnes en texte). Retourne
    (mapping, ids ajoutés, ids modifiés). Sur une ligne existante :
    - niveau et poule_num suivent la feuille ;
    - le lien n'est remplacé que si la feuille contient un identifiant poule-NNN différent, et
      le nom est alors recalculé. Sinon un nom corrigé à la main reste intouché ;
    - un nom vide est retenté (poule pas encore publiée au premier passage, par exemple)."""
    mapping = existing.copy()
    rows_by_id = {r["id"]: idx for idx, r in mapping.iterrows()}
    changed, proposed = set(), set()
    to_name = []  # (index, ligne de la feuille, url, changement de poule)
    for _, t in teams.iterrows():
        idx = rows_by_id.get(t["id"])
        if idx is None:
            continue
        if t["niveau"] and t["niveau"] != mapping.at[idx, "niveau"]:
            mapping.at[idx, "niveau"] = t["niveau"]
            changed.add(t["id"])
        if t["poule_num"] and t["poule_num"] != clean_val(mapping.at[idx, "poule_num"]):
            mapping.at[idx, "poule_num"] = t["poule_num"]
            changed.add(t["id"])
        sheet_pid = _poule_id(t["lien"])
        if sheet_pid and sheet_pid != _poule_id(mapping.at[idx, "poule_url"]):
            to_name.append((idx, t, normalize_poule_base_url(t["lien"]), True))
        elif not mapping.at[idx, "equipe_ffhb_proposee"] and mapping.at[idx, "poule_url"]:
            to_name.append((idx, t, mapping.at[idx, "poule_url"], False))

    new_teams = teams[~teams["id"].isin(rows_by_id)]
    candidates = get_candidates(
        [url for _, _, url, _ in to_name] + [normalize_poule_base_url(u) for u in new_teams.get("lien", [])]
    )

    # Noms de phase 1 connus et fiables : servent à départager les numéros d'équipe.
    p1_names = {
        _team_key(r): r["equipe_ffhb_proposee"]
        for _, r in mapping.iterrows()
        if r["phase"] == "P1" and r["equipe_ffhb_proposee"] and r["a_verifier"] != "True"
    }
    for idx, t, url, new_poule in sorted(to_name, key=lambda x: x[1]["phase"]):
        names = candidates.get(url, [])
        if not names:
            print(f"  ⚠ {t['id']} : poule illisible ({url}), ligne inchangée, nouvel essai au prochain run.")
            continue
        old_url, old_name = mapping.at[idx, "poule_url"], mapping.at[idx, "equipe_ffhb_proposee"]
        # Lien sans identifiant remplacé par un lien avec : si le nom y est, c'était la même poule.
        if new_poule and not _poule_id(old_url) and norm_name(old_name) in map(norm_name, names):
            mapping.at[idx, "poule_url"] = url
            changed.add(t["id"])
            continue
        fields = _propose(t, names, p1_names)
        if not new_poule and not fields["equipe_ffhb_proposee"]:
            continue
        mapping.at[idx, "poule_url"] = url
        for col, value in fields.items():
            mapping.at[idx, col] = value
        changed.add(t["id"])
        proposed.add(t["id"])

    new_rows = resolve_new_teams(new_teams, candidates, p1_names)
    if new_rows:
        mapping = pd.concat([mapping, pd.DataFrame(new_rows)], ignore_index=True)
    added = [r["id"] for r in new_rows]
    drop_duplicate_names(mapping, proposed | set(added))
    return mapping, added, sorted(changed)

def sync_mapping(mapping_dir: str, mode: str = "json") -> int:
    """Ajoute au team_mapping.csv les lignes nouvelles de la feuille et reporte sur les lignes
    existantes les changements de niveau, de numéro de poule et de poule (voir
    apply_sheet_to_mapping). N'écrit rien si rien ne change. Retourne le nombre de lignes
    ajoutées ou modifiées."""
    mapping_path = os.path.join(mapping_dir, "team_mapping.csv")
    if os.path.exists(mapping_path):
        existing = pd.read_csv(mapping_path, encoding="utf-8-sig", dtype=str, keep_default_na=False)
    else:
        existing = pd.DataFrame(columns=MAPPING_COLUMNS)

    teams = load_sheet_teams()
    updated, added, changed = apply_sheet_to_mapping(
        existing, teams, functools.partial(fetch_candidates, mode=mode)
    )
    print(f"{len(teams)} entrées équipe x phase dans le sheet.")
    if added or changed:
        os.makedirs(mapping_dir, exist_ok=True)
        updated.to_csv(mapping_path, index=False, encoding="utf-8-sig")
    print(f"✔ team_mapping.csv : {len(added)} ligne(s) ajoutée(s), {len(changed)} modifiée(s) {changed or ''}")
    return len(added) + len(changed)

def load_club_salle_cache(outdir: str, played_only: bool = True) -> dict:
    """Salles connues par lien de match. played_only (mode navigateur) : matchs avec score
    seulement ; le mode json reprend toutes les salles connues."""
    path = os.path.join(outdir, "calendrier_club.csv")
    if not os.path.exists(path):
        return {}
    try:
        prev = pd.read_csv(path, encoding="utf-8-sig")
    except Exception:
        return {}
    cache = {}
    for _, row in prev.iterrows():
        score = str(row.get("score", "") or "").strip()
        gymnase = clean_val(row.get("gymnase"))  # NaN -> "", jamais "nan"
        lien = clean_val(row.get("lien"))
        if lien and gymnase and (score or not played_only):
            # Réapplique la mise en forme (casse de titre + retrait code postal) sur les
            # valeurs relues du cache : les rattrape automatiquement au run suivant si elles
            # avaient été scrapées avant l'ajout/la correction de ce nettoyage, sans script de
            # migration à part (même mécanisme qui a permis de corriger tout l'historique quand
            # sentence_case -> title_case_fr, 2026-09-27).
            gymnase = title_case_fr(gymnase)
            ville = title_case_fr(strip_postal_code(clean_val(row.get("ville"))))
            cache[lien] = {
                "gymnase": gymnase,
                "ville": ville,
                "adresse_complete": clean_val(row.get("adresse_complete")),
            }
    return cache

FR_MONTHS = {
    "janvier": 1, "février": 2, "fevrier": 2, "mars": 3, "avril": 4, "mai": 5, "juin": 6,
    "juillet": 7, "août": 8, "aout": 8, "septembre": 9, "octobre": 10, "novembre": 11,
    "décembre": 12, "decembre": 12,
}
FR_MONTHS_FULL = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
                   "septembre", "octobre", "novembre", "décembre"]
FR_WEEKDAYS_FULL = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]

MATCHS_CSV_URL = (
    "https://docs.google.com/spreadsheets/d/e/"
    "2PACX-1vQvskuueB25qKj0hbDWjFPomFdhfWRduUsNLp6Kv-za4t4oXcbbLsLrNsjwIt0ZH7C9B75pYBGDJfQu/"
    "pub?output=csv"
)

def format_confirmed_date(date_ddmmyyyy: str, heure_hhmm: str) -> str:
    """Inverse de parse_confirmed_date : (DD/MM/YYYY, HH:MM) -> "jour DD mois AAAA à HHhMM",
    même format que celui écrit par le scraper FFHB dans data/calendrier_club.csv."""
    d = datetime.datetime.strptime(date_ddmmyyyy.strip(), "%d/%m/%Y").date()
    h, m = heure_hhmm.strip().split(":")
    return f"{FR_WEEKDAYS_FULL[d.weekday()]} {d.day} {FR_MONTHS_FULL[d.month - 1]} {d.year} à {int(h):02d}H{m}"

def clean_val(v) -> str:
    """Convertit une valeur pandas en chaîne propre : "" pour NaN (piège fréquent — `v or ""`
    NE catche PAS NaN, qui est "truthy" en Python, d'où des "nan" littéraux constatés en test),
    sans le ".0" que pandas ajoute aux entiers d'une colonne à valeurs manquantes (dtype
    float64, ex. un score '28.0' au lieu de '28')."""
    if pd.isna(v):
        return ""
    s = str(v).strip()
    return s[:-2] if re.match(r"^\d+\.0$", s) else s

def sync_amicaux(mapping_dir: str, outdir: str) -> int:
    """Synchronise vers data/calendrier_club.csv les matchs marqués journée="Amical" saisis à
    la main par Julien dans la sheet "Matchs" — jamais scrapés depuis FFHB (ce ne sont pas des
    matchs officiels), donc jamais ajoutés autrement à ce fichier, qui alimente pourtant le post
    Instagram hebdo, la page "Calendrier & résultats" du site et la news hebdomadaire. Piège
    "club porteur" oblige (voir CLAUDE.md), la section d'un match n'est jamais déduite du nom de
    l'adversaire : jointure Catégorie/Genre/Index contre la sheet équipes (colonne Section),
    même logique que le filtre par périmètre de form-score-club-2-. `phase` retrouvée via
    team_mapping.csv si l'équipe y est déjà connue, vide sinon (non bloquant, cosmétique).

    UPSERT, pas juste "ajoute si absent" : la clé de recherche (indice, categorie,
    date/heure) exclut délibérément `section` — bug trouvé en conditions réelles (2026-09-04) :
    si la sheet équipes change entre 2 runs (ex. suffixe genre retiré de la colonne Section),
    une ligne déjà présente avec l'ANCIENNE section n'était plus reconnue et se faisait
    dupliquer plutôt que mise à jour. Ici, une correspondance trouvée met à jour TOUTE la ligne
    (section, phase, domicile, extérieur, score...) au lieu d'être ignorée — auto-corrige toute
    incohérence de section au run suivant plutôt que de la figer en doublon.

    domicile/extérieur nettoyés via _format_clean_opponent (même fonction que pour les vrais
    matchs FFHB scrapés, voir scrape_one_mapping_row) — sans ça, un nom "sale" tapé tel quel
    par Julien dans la sheet Matchs (ex. copié depuis Gesthand avec le préfixe de poule) reste
    sale indéfiniment, ce nettoyage n'ayant jamais lieu pour les lignes amicales autrement."""
    matchs = pd.read_csv(MATCHS_CSV_URL, encoding="utf-8")
    matchs.columns = [c.strip() for c in matchs.columns]
    amicaux = matchs[matchs["Journée"].fillna("").astype(str).str.strip().str.casefold() == "amical"]
    if amicaux.empty:
        print("Aucun match amical dans la sheet Matchs.")
        return 0

    equipes = pd.read_csv(SHEET_CSV_URL, encoding="utf-8")
    equipes.columns = [c.strip() for c in equipes.columns]
    section_index = {}
    for _, r in equipes.iterrows():
        key = (clean_val(r.get("Categorie")), clean_val(r.get("Genre")), clean_val(r.get("Indice équipe")))
        section = clean_val(r.get("Section"))
        if section:
            section_index[key] = section

    mapping_path = os.path.join(mapping_dir, "team_mapping.csv")
    mapping = pd.read_csv(mapping_path, encoding="utf-8-sig") if os.path.exists(mapping_path) else pd.DataFrame()
    phase_index = {}
    for _, r in mapping.iterrows():
        key = (clean_val(r.get("section")), clean_val(r.get("indice")), clean_val(r.get("categorie")))
        phase_index[key] = clean_val(r.get("phase"))

    cal_path = os.path.join(outdir, "calendrier_club.csv")
    existing = pd.read_csv(cal_path, encoding="utf-8-sig") if os.path.exists(cal_path) else pd.DataFrame()
    if not existing.empty:
        # dtype=str ne suffit pas à l'écriture : pandas déduit quand même un dtype par colonne
        # à la lecture (ex. "True"/"False" partout -> bool), qui refuse ensuite une
        # assignation .at[...] avec une chaîne (LossySetitemError). Toutes les colonnes
        # forcées en texte pour permettre n'importe quelle mise à jour cellule par cellule.
        existing = existing.astype(str).replace("nan", "")
    row_index_by_key = {}
    if not existing.empty:
        for idx, r in existing.iterrows():
            key = (clean_val(r.get("indice")), clean_val(r.get("categorie")), clean_val(r.get("date/heure")))
            row_index_by_key.setdefault(key, idx)  # 1re occurrence seulement, pas les doublons résiduels

    new_rows, updated_count, skipped = [], 0, []
    for _, r in amicaux.iterrows():
        code = clean_val(r.get("Code Gesthand"))
        categorie = clean_val(r.get("Catégorie"))
        genre = clean_val(r.get("Genre"))
        indice = clean_val(r.get("Index"))
        section = section_index.get((categorie, genre, indice), "")
        date_str = clean_val(r.get("Date"))
        heure_str = clean_val(r.get("Heure"))
        if not section or not date_str or not heure_str:
            skipped.append(code)
            continue
        try:
            date_heure = format_confirmed_date(date_str, heure_str)
        except ValueError:
            skipped.append(code)
            continue

        eq1s, eq2s = clean_val(r.get("Eq1Score")), clean_val(r.get("Eq2Score"))
        values = {
            "section": section, "indice": indice, "categorie": categorie,
            "phase": phase_index.get((section, indice, categorie), ""),
            "journée": "Amical", "date/heure": date_heure, "date_confirmee": "True",
            "domicile": _format_clean_opponent(clean_val(r.get("Eq1"))),
            "extérieur": _format_clean_opponent(clean_val(r.get("Eq2"))),
            "score": f"{eq1s} - {eq2s}" if eq1s and eq2s else "",
            "gymnase": clean_val(r.get("Gymnase")), "ville": clean_val(r.get("Ville")),
            "lien": "", "adresse_complete": "",
        }

        search_key = (indice, categorie, date_heure)
        row_idx = row_index_by_key.get(search_key)
        if row_idx is not None:
            changed = any(str(existing.at[row_idx, col]) != str(val) for col, val in values.items())
            if changed:
                for col, val in values.items():
                    existing.at[row_idx, col] = val
                updated_count += 1
        else:
            new_rows.append(values)
            row_index_by_key[search_key] = None  # évite un doublon si 2 lignes du Sheet partagent la même clé

    if skipped:
        print(f"  {len(skipped)} ligne(s) amicale(s) ignorée(s) (section ou date introuvable) : {skipped}")
    if not new_rows and not updated_count:
        print("Aucun amical à ajouter ou mettre à jour dans calendrier_club.csv.")
        return 0

    updated = pd.concat([existing, pd.DataFrame(new_rows)], ignore_index=True) if new_rows else existing
    os.makedirs(outdir, exist_ok=True)
    updated.to_csv(cal_path, index=False, encoding="utf-8-sig")
    print(f"{len(new_rows)} match(s) amical(aux) ajoute(s), {updated_count} mis a jour dans calendrier_club.csv.")
    return len(new_rows) + updated_count

def parse_confirmed_date(date_str: str):
    """Retourne (DD/MM/YYYY, HH:MM) uniquement si la date est confirmée (format complet
    avec heure, ex. 'dimanche 13 septembre 2026 à 16H00'). Sinon (None, None) — on
    n'écrit jamais une date approximative dans la sheet Matchs."""
    if not date_str:
        return None, None
    m = re.search(r"(\d{1,2})\s+([A-Za-zÀ-ÿ]+)\s+(\d{4})\s+à\s+(\d{1,2})[hH](\d{2})", date_str)
    if not m:
        return None, None
    day, month_name, year, hour, minute = m.groups()
    month = FR_MONTHS.get(month_name.lower())
    if not month:
        return None, None
    return f"{int(day):02d}/{month:02d}/{year}", f"{int(hour):02d}:{minute}"

def earliest_date_in_string(date_str: str):
    """Extrait la 1ère date "DD mois AAAA" trouvée dans une chaîne FFHB, confirmée ou non
    (ex. "samedi 19 septembre 2026 à 15H00" -> 19/09/2026 ; "19 septembre 2026 au 20 septembre
    2026" -> 19/09/2026, la borne basse de la plage). Retourne un datetime.date ou None."""
    if not date_str:
        return None
    m = re.search(r"(\d{1,2})\s+([A-Za-zÀ-ÿ]+)\s+(\d{4})", date_str)
    if not m:
        return None
    day, month_name, year = m.groups()
    month = FR_MONTHS.get(month_name.lower())
    if not month:
        return None
    try:
        return datetime.date(int(year), month, int(day))
    except ValueError:
        return None

def extract_ffhb_id(lien: str) -> str:
    m = re.search(r"(rencontre-\d+)", lien or "")
    return m.group(1) if m else ""

def split_trailing_index(name: str):
    """Sépare un éventuel indice en suffixe du nom FFHB adverse, ex.
    'M18F EXC - ENTENTE LYON EST HANDBALL - 1' -> (base, '1'),
    'ST GENIS LAVAL AL HANDBALL 2' -> (base, '2'). Pas d'indice détecté -> ('', nom entier)."""
    name = (name or "").strip()
    m = re.match(r"^(.*\S)[\s-]+([A-Za-z]|\d{1,2})$", name)
    if m and len(m.group(1)) > 3:
        return m.group(1).strip(" -"), m.group(2)
    return name, ""

def _clean_opponent(raw: str):
    """Prépare le nom de l'équipe adverse pour la sheet : retire un éventuel
    préfixe de poule FFHB (ex. 'M16F EXC - '), isole un indice d'équipe en
    suffixe (split_trailing_index ci-dessus), puis met le nom de base en
    casse de titre (title_case_fr) plutôt que de garder la casse brute FFHB,
    souvent tout en majuscules."""
    stripped = strip_category_prefix((raw or "").strip())
    base, idx = split_trailing_index(stripped)
    return title_case_fr(base), idx

def _format_clean_opponent(raw: str) -> str:
    """Comme _clean_opponent, mais renvoie la chaîne assemblée ("Base - Idx" si un indice
    est détecté, sinon juste "Base") — même format que clean_opponent_label()/
    cleanOpponentLabel() côté affichage (build_weekend_payload.py / index.html). Utilisée
    pour nettoyer domicile/extérieur juste avant l'écriture dans calendrier_club.csv (voir
    scrape_one_mapping_row) : jusqu'ici seule la sheet Matchs recevait ce nettoyage (via
    _clean_opponent, dans build_match_payload), calendrier_club.csv gardait le nom FFHB brut
    (préfixe de poule + majuscules) — visible en clair par Julien, signalé le 2026-09-02."""
    base, idx = _clean_opponent(raw)
    return f"{base} - {idx}" if idx else base

def _s(v) -> str:
    """Convertit en chaîne en traitant NaN/None comme une chaîne vide (pandas transforme
    sinon un NaN en la chaîne littérale 'nan' via str())."""
    if v is None:
        return ""
    try:
        if pd.isna(v):
            return ""
    except (TypeError, ValueError):
        pass
    return str(v).strip()

# Catégories jouées en tournois/plateaux (pas de match isolé, pas de score compté) : M7 et M9.
# Sur la FFHB, un plateau est listé comme un round-robin (chaque équipe du plateau affronte
# toutes les autres) — on le ramène à UNE ligne par tournoi : horaire du premier match + tous les
# adversaires dans la même cellule (demande de Julien, 2026-11-03).
TOURNOI_CATEGORIES = {"M7", "M9"}
TOURNOI_PREFIX = "tournoi"


def is_tournoi_team(t) -> bool:
    """True pour une ligne de mapping dont la catégorie se joue en tournois (M7/M9)."""
    return _s(t.get("categorie", "")).upper() in TOURNOI_CATEGORIES


def is_tournoi_row(row) -> bool:
    """True pour une ligne calendrier/sheet marquée journée="Tournoi N" (voir
    collapse_to_tournaments) — marqueur analogue à journée="Amical"."""
    return _s(row.get("journée", "")).casefold().startswith(TOURNOI_PREFIX)


def _earliest_sort_key(row):
    """Clé de tri chronologique d'une ligne calendrier : les matchs à date/heure confirmée
    d'abord (du plus tôt au plus tard), puis ceux sans horaire connu (ordre d'origine)."""
    d, h = parse_confirmed_date(_s(row.get("date/heure", "")))
    if not d:
        return (1, "")
    dd, mm, yy = d.split("/")
    return (0, f"{yy}-{mm}-{dd} {h}")


def collapse_to_tournaments(team_df, t):
    """Ramène les matchs d'une équipe M7/M9 à UNE ligne par tournoi (= par journée FFHB).

    Une journée = un plateau : l'équipe y rencontre tous les autres participants. On garde la
    ligne du premier match (date/heure, lien, gymnase/ville viennent de celle-là), le champ
    domicile devient la section du club, extérieur la liste de tous les adversaires séparés
    par ", " (noms nettoyés comme partout ailleurs) et score est vidé (on ne compte pas les
    scores). journée devient "Tournoi N" (N = numéro de journée FFHB, sert aussi à rendre la
    clé de la ligne dans la sheet Matchs stable, voir build_match_payload)."""
    if team_df is None or team_df.empty:
        return team_df
    team_name = norm_name(_s(t.get("equipe_ffhb_proposee", "")))
    rows = []
    for journee, group in team_df.groupby("journée", sort=True):
        opponents = []
        for _, r in group.iterrows():
            dom, ext = _s(r.get("domicile", "")), _s(r.get("extérieur", ""))
            raw_opp = ext if norm_name(dom) == team_name else dom
            # Préfixe de niveau FFHB propre aux plateaux M9 ("M9 Int - US MEYZIEU HANDBALL") : le
            # "M9" initial est retiré avec lui (strip_category_prefix ne gère pas ce cas, son 2e
            # mot doit être en majuscules).
            raw_opp = re.sub(r"^(?:M\d+\s+)?(?:INT|DEC|DÉC)\s*-\s*", "", raw_opp.strip(), flags=re.IGNORECASE)
            opp = _format_clean_opponent(raw_opp)
            if opp and opp not in opponents:
                opponents.append(opp)
        # Ordre alphabétique : la FFHB liste les rencontres d'un plateau dans un ordre qui change
        # d'une journée à l'autre, une liste triée est plus lisible et stable d'un scraping à l'autre.
        opponents.sort(key=str.casefold)
        first = min((r for _, r in group.iterrows()), key=_earliest_sort_key).copy()
        first["journée"] = f"Tournoi {journee}"
        first["domicile"] = _s(t.get("section", ""))
        first["extérieur"] = ", ".join(opponents)
        first["score"] = ""
        rows.append(first)
    return pd.DataFrame(rows).reset_index(drop=True)


def build_tournoi_payload(row, t) -> dict:
    """Payload sheet Matchs d'un tournoi (ligne issue de collapse_to_tournaments). Pas de score.
    Code Gesthand synthétique et STABLE (poule + équipe + numéro de journée) : le code d'un
    match FFHB (rencontre-XXXX) ne convient pas, le "premier match" du plateau peut changer
    quand la FFHB confirme les horaires, ce qui créerait un doublon dans la sheet."""
    lien = _s(row.get("lien", ""))
    m_poule = re.search(r"poule-(\d+)", lien)
    m_j = re.search(r"(\d+)\s*$", _s(row.get("journée", "")))
    if not m_poule or not m_j:
        return None
    date_ddmmyyyy, heure = parse_confirmed_date(_s(row.get("date/heure", "")))
    return {
        "code": f"tournoi-{m_poule.group(1)}-{_s(t.get('id', ''))}-J{m_j.group(1)}",
        "categorie": _s(t.get("categorie", "")),
        "genre": _s(t.get("genre", "")),
        "index": _s(t.get("indice", "")),
        "championnat": _s(t.get("niveau", "")),
        "poule": "" if _s(t.get("poule_num", "")).casefold() == "nan" else _s(t.get("poule_num", "")),
        "journee": _s(row.get("journée", "")),
        "eq1": _s(t.get("section", "")), "eq1x": _s(t.get("indice", "")),
        "eq2": _s(row.get("extérieur", "")), "eq2x": "",
        "date": date_ddmmyyyy or "",
        "heure": heure or "",
        "gymnase": _s(row.get("gymnase", "")),
        "ville": _s(row.get("ville", "")),
        "eq1score": "", "eq2score": "", "winlose": "",
    }


def _side_key(name: str) -> str:
    """Forme comparable d'un nom d'équipe, brut (FFHB) ou déjà nettoyé (calendrier_club.csv).
    "Ent." et "Entente" sont équivalents : la FFHB a renommé des équipes d'une forme à l'autre."""
    return re.sub(r"^ent\.\s*", "entente ", norm_name(_format_clean_opponent(name)))


def find_our_side(domicile: str, exterieur: str, us_name: str):
    """True si nous sommes à domicile, False à l'extérieur, None si on ne peut pas le savoir.

    L'égalité sur les noms bruts (cas du scrape) est testée d'abord. Sinon (resync-sheet, qui
    relit des noms nettoyés), on nettoie les deux côtés avant de comparer."""
    wanted = norm_name(us_name)
    if norm_name(domicile) == wanted:
        return True
    if norm_name(exterieur) == wanted:
        return False
    key = _side_key(us_name)
    is_dom, is_ext = _side_key(domicile) == key, _side_key(exterieur) == key
    return None if is_dom == is_ext else is_dom


def score_chiffre(score: str):
    """("30", "34") pour un score joué "30 - 34". None pour un vide, un « PE » ou un "0 - 0"
    (la page de saisie enregistre 0 - 0 quand on n'a touché qu'à l'état du match)."""
    m = re.match(r"^\s*(\d+)\s*-\s*(\d+)\s*$", score or "")
    if not m or (int(m.group(1)) == 0 and int(m.group(2)) == 0):
        return None
    return m.group(1), m.group(2)


def est_penalite(score: str) -> bool:
    return PENALITE in [part.strip() for part in (score or "").split(" - ")]


# Colonne de la feuille Matchs -> champ du payload, telles que les écrit upsertMatch (Code.gs).
# Les premières sont toujours écrites (un vide efface la cellule) ; les secondes sont
# ignorées quand elles sont vides.
COLONNES_TOUJOURS = {
    "Catégorie": "categorie", "Genre": "genre", "Index": "index", "Championnat": "championnat",
    "Poule": "poule", "Journée": "journee", "Eq1": "eq1", "Eq1X": "eq1x", "Eq2": "eq2", "Eq2X": "eq2x",
    "Gymnase": "gymnase", "Ville": "ville",
}
COLONNES_SI_REMPLIES = {
    "Date": "date", "Heure": "heure", "Eq1Score": "eq1score", "Eq2Score": "eq2score", "WinLose": "winlose",
}

# Compteurs et temps du passage, repris dans last_update.json.
STATS = {}


def reset_stats():
    STATS.clear()
    STATS.update(envoyes=0, inchanges=0, echecs=[], temps_ffhb=0.0, temps_feuille=0.0,
                 temps_envois=0.0, temps_progression=0.0, appels_envois=0, appels_progression=0)


reset_stats()


@functools.lru_cache(maxsize=1)
def load_sheet():
    """Feuille Matchs publiée, {code: ligne}, lue une seule fois par passage. None si elle est
    illisible, vide ou s'il manque des colonnes."""
    start = time.monotonic()
    try:
        sheet = pd.read_csv(MATCHS_CSV_URL, encoding="utf-8", dtype=str, keep_default_na=False)
        sheet.columns = [c.strip() for c in sheet.columns]
        wanted = ["Code Gesthand", "Score Source", *COLONNES_TOUJOURS, *COLONNES_SI_REMPLIES]
        missing = [c for c in wanted if c not in sheet.columns]
        if missing:
            raise ValueError(f"colonnes manquantes : {', '.join(missing)}")
        rows = {}
        for row in sheet.to_dict("records"):
            # Comme findRowByCode dans Code.gs : la première ligne d'un code fait foi.
            rows.setdefault(row["Code Gesthand"].strip(), row)
        rows.pop("", None)
        if not rows:
            raise ValueError("aucune ligne")
        return rows
    except Exception as e:
        print(f"  ⚠ Feuille Matchs inexploitable (tous les matchs seront envoyés, sans score « PE ») : {e}")
        return None
    finally:
        STATS["temps_feuille"] += time.monotonic() - start


def load_sheet_scores():
    """Scores chiffrés de la feuille, {code: (eq1, eq2)}, y compris ceux saisis à la main.
    None si la feuille est illisible : dans ce cas on n'y écrit aucun score « PE »."""
    rows = load_sheet()
    if rows is None:
        return None
    scores = {}
    for code, row in rows.items():
        found = score_chiffre(f"{row['Eq1Score']} - {row['Eq2Score']}")
        if found:
            scores[code] = found
    return scores


def _cell(value, column: str) -> str:
    """Forme comparable d'une valeur : Sheets réécrit "3" en "3,0", "09:00" en "9:00", etc."""
    text = " ".join(str("" if value is None else value).split())
    if column == "Date":
        m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", text)
        if m:
            return f"{int(m.group(1)):02d}/{int(m.group(2)):02d}/{m.group(3)}"
    if column == "Heure":
        m = re.match(r"^(\d{1,2})[:hH](\d{2})(:\d{2})?$", text)
        if m:
            return f"{int(m.group(1)):02d}:{m.group(2)}"
    if re.match(r"^-?\d+([.,]\d+)?$", text):
        return f"{float(text.replace(',', '.')):g}"
    return text


def match_differs(payload: dict, row) -> bool:
    """True si upsertMatch changerait quelque chose à la ligne `row` de la feuille (None :
    match absent)."""
    if row is None:
        return True
    for column, field in COLONNES_TOUJOURS.items():
        if _cell(payload.get(field), column) != _cell(row.get(column), column):
            return True
    for column, field in COLONNES_SI_REMPLIES.items():
        value = _cell(payload.get(field), column)
        if value and value != _cell(row.get(column), column):
            return True
    has_score = _cell(payload.get("eq1score"), "Eq1Score") or _cell(payload.get("eq2score"), "Eq2Score")
    return bool(has_score) and str(row.get("Score Source", "")).strip() != "ffhb"


def load_score_history(calendrier: pd.DataFrame) -> dict:
    """Dernier score joué connu par rencontre, d'après le calendrier du run précédent."""
    history = {}
    if calendrier is None or calendrier.empty:
        return history
    for _, row in calendrier.iterrows():
        code = extract_ffhb_id(_s(row.get("lien", "")))
        found = score_chiffre(_s(row.get("score_terrain", ""))) or score_chiffre(_s(row.get("score", "")))
        if code and found:
            history[code] = found
    return history


def add_score_terrain(team_df: pd.DataFrame, history: dict) -> pd.DataFrame:
    """Colonne score_terrain : remplie seulement quand le score officiel est « PE ». La feuille
    Matchs passe avant l'historique du calendrier (score saisi ou corrigé à la main)."""
    values = []
    for _, row in team_df.iterrows():
        found = None
        code = extract_ffhb_id(_s(row.get("lien", "")))
        if code and est_penalite(_s(row.get("score", ""))):
            found = (load_sheet_scores() or {}).get(code) or history.get(code)
        values.append(f"{found[0]} - {found[1]}" if found else "")
    team_df["score_terrain"] = values
    return team_df


def build_match_payload(row, t, feuille=None, feuille_lue=True) -> dict:
    """Construit le payload JSON pour un match scrapé, prêt à envoyer au Web App.

    feuille : scores de la feuille Matchs (load_sheet_scores), utiles pour les seuls « PE »."""
    if is_tournoi_row(row):
        return build_tournoi_payload(row, t)

    ffhb_id = extract_ffhb_id(_s(row.get("lien", "")))
    if not ffhb_id:
        return None

    domicile = _s(row.get("domicile", ""))
    exterieur = _s(row.get("extérieur", ""))
    us_name = _s(t.get("equipe_ffhb_proposee", ""))
    us_is_domicile = find_our_side(domicile, exterieur, us_name)
    if us_is_domicile is None:
        print(f"    ⚠ Côté domicile/extérieur introuvable pour '{us_name}' "
              f"({domicile} / {exterieur}) — match non envoyé ({ffhb_id}).")
        return None

    our_indice = _s(t.get("indice", ""))
    if us_is_domicile:
        eq1, eq1x = t["section"], our_indice
        eq2, eq2x = _clean_opponent(exterieur)
    else:
        eq2, eq2x = t["section"], our_indice
        eq1, eq1x = _clean_opponent(domicile)

    date_ddmmyyyy, heure = parse_confirmed_date(_s(row.get("date/heure", "")))

    score = _s(row.get("score", ""))
    eq1score = eq2score = winlose = ""
    if " - " in score:
        s_dom, s_ext = [s.strip() for s in score.split(" - ", 1)]
        if format_score(s_dom, s_ext):
            eq1score, eq2score = s_dom, s_ext
            us_score, other_score = (s_dom, s_ext) if us_is_domicile else (s_ext, s_dom)
            if PENALITE in (us_score, other_score):
                winlose = "Défaite (pénalité)" if us_score == PENALITE else "Victoire (pénalité)"
                # La feuille garde le score joué. Renvoyer ses propres chiffres ne change rien
                # mais verrouille la saisie manuelle. Feuille illisible : aucun score envoyé.
                terrain = (feuille or {}).get(ffhb_id) or score_chiffre(_s(row.get("score_terrain", "")))
                if not feuille_lue:
                    eq1score = eq2score = ""
                elif terrain:
                    eq1score, eq2score = terrain
            else:
                diff = int(us_score) - int(other_score)
                winlose = "Victoire" if diff > 0 else ("Défaite" if diff < 0 else "Match Nul")

    return {
        "code": ffhb_id,
        "categorie": _s(t.get("categorie", "")),
        "genre": _s(t.get("genre", "")),
        "index": our_indice,
        "championnat": _s(t.get("niveau", "")),
        "poule": _s(t.get("poule_num", "")),
        "journee": _s(row.get("journée", "")),
        "eq1": eq1, "eq1x": eq1x,
        "eq2": eq2, "eq2x": eq2x,
        "date": date_ddmmyyyy or "",
        "heure": heure or "",
        "gymnase": _s(row.get("gymnase", "")),
        "ville": _s(row.get("ville", "")),
        "eq1score": eq1score,
        "eq2score": eq2score,
        "winlose": winlose,
    }

def webapp_configured() -> bool:
    return bool(os.environ.get("SHEET_WEBAPP_URL", "").strip()
                and os.environ.get("SHEET_WEBAPP_SECRET", "").strip())


def post_match_to_sheet(payload: dict) -> bool:
    """Envoie un match au Web App Apps Script (upsert). No-op silencieux si
    SHEET_WEBAPP_URL / SHEET_WEBAPP_SECRET ne sont pas configurées (ex. en local)."""
    if not payload:
        return False
    url = os.environ.get("SHEET_WEBAPP_URL", "").strip()
    secret = os.environ.get("SHEET_WEBAPP_SECRET", "").strip()
    if not url or not secret:
        return False
    body = json.dumps({"secret": secret, "action": "add_match", "match": payload}).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read().decode("utf-8"))
            if result.get("ok"):
                print(f"    -> Sheet Matchs: {result.get('action')} ({payload['code']})")
                return True
            print(f"    -> Sheet Matchs ERREUR ({payload['code']}): {result.get('error')}")
            return False
    except Exception as e:
        print(f"    -> Sheet Matchs ERREUR réseau ({payload['code']}): {e}")
        return False

def sync_matches_to_sheet(team_calendrier, t, differentiel: bool = False) -> int:
    """Envoie les matchs de team_calendrier au Web App. differentiel : seulement ceux absents
    de la feuille ou différents. Retourne le nombre de succès."""
    if team_calendrier is None or team_calendrier.empty:
        return 0
    n_ok = 0
    for _, row in team_calendrier.iterrows():
        feuille = load_sheet_scores() if est_penalite(_s(row.get("score", ""))) else {}
        payload = build_match_payload(row, t, feuille=feuille, feuille_lue=feuille is not None)
        if not payload:
            continue
        sheet = load_sheet() if differentiel else None
        if sheet is not None and not match_differs(payload, sheet.get(payload["code"])):
            STATS["inchanges"] += 1
            continue
        start = time.monotonic()
        ok = post_match_to_sheet(payload)
        STATS["temps_envois"] += time.monotonic() - start
        if ok:
            n_ok += 1
            STATS["envoyes"] += 1
        if webapp_configured():
            STATS["appels_envois"] += 1
            if not ok:
                STATS["echecs"].append(payload["code"])
    return n_ok

_RUN_STARTED_AT = None
_LAST_PROGRESS = 0.0
PROGRESS_INTERVAL = 5  # secondes entre deux avancements à l'intérieur d'une même équipe

def post_progress(team_index=0, team_total=0, team_label="", phase=None,
                   journee=None, journee_total=None, match=None, match_total=None,
                   done=False, error=None):
    """Remonte une progression au Web App (best-effort — ne doit jamais faire échouer
    le scraping). Sans effet si SHEET_WEBAPP_URL/SECRET absentes ou hors d'un run CI.
    phase distingue les 2 étapes d'une équipe : "journees" (parcours des journées de
    la poule, toujours fait en entier) et "details" (gymnase/ville par match, qui saute
    les matchs déjà joués et connus — sans cette distinction la barre semblerait geler
    sur ces équipes-là)."""
    url = os.environ.get("SHEET_WEBAPP_URL", "").strip()
    secret = os.environ.get("SHEET_WEBAPP_SECRET", "").strip()
    if not url or not secret or not _RUN_STARTED_AT:
        return
    # Sans phase : début, changement d'équipe et fin, toujours envoyés.
    global _LAST_PROGRESS
    start = time.monotonic()
    if phase is not None and start - _LAST_PROGRESS < PROGRESS_INTERVAL:
        return
    _LAST_PROGRESS = start
    payload = {
        "secret": secret,
        "action": "progress",
        "progress": {
            "started_at": _RUN_STARTED_AT,
            "team_index": team_index,
            "team_total": team_total,
            "team_label": team_label,
            "phase": phase,
            "journee": journee,
            "journee_total": journee_total,
            "match": match,
            "match_total": match_total,
            "done": done,
            "error": error,
        },
    }
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    try:
        urllib.request.urlopen(req, timeout=15)
    except Exception:
        pass
    STATS["appels_progression"] += 1
    STATS["temps_progression"] += time.monotonic() - start


@contextlib.contextmanager
def mesure_ffhb():
    """Temps de lecture FFHB, hors envois de progression faits pendant la lecture."""
    start, progress = time.monotonic(), STATS["temps_progression"]
    try:
        yield
    finally:
        STATS["temps_ffhb"] += time.monotonic() - start - (STATS["temps_progression"] - progress)

def scrape_one_mapping_row(page, poule_cache: dict, salle_cache: dict, t: dict, on_journee=None, on_match=None,
                           score_history: dict = None, tout_envoyer: bool = False):
    """Scrape la poule d'une ligne de mapping (avec cache par poule) et retourne
    (lignes_calendrier_ou_None, ligne_classement_ou_None) pour cette équipe."""
    base_url = t["poule_url"]
    label = " ".join(str(x) for x in [t["section"], t["indice"], t["categorie"], f"({t['phase']})"] if str(x) and str(x) != "nan")
    print(f"\n=== {label} -> {t['equipe_ffhb_proposee']} ===\n{base_url}")

    if base_url not in poule_cache:
        with mesure_ffhb():
            if page is None:
                calendrier, classement, _ = ffhb_json.scrape_poule(base_url, on_journee=on_journee)
            else:
                calendrier, classement, _ = scrape_poule_journees(page, base_url, on_journee=on_journee)
        poule_cache[base_url] = (calendrier, classement)
    calendrier, classement = poule_cache[base_url]

    team_name = t["equipe_ffhb_proposee"]
    team_calendrier = None
    if calendrier is not None and not calendrier.empty:
        # Égalité et non "contient" : "... HANDBALL" ne doit pas ramasser "... HANDBALL (2)".
        wanted = norm_name(team_name)
        mask = (calendrier["domicile"].map(norm_name) == wanted) | (calendrier["extérieur"].map(norm_name) == wanted)
        team_df = calendrier[mask].reset_index(drop=True)
        if not team_df.empty:
            if is_tournoi_team(t):
                # M7/M9 : une ligne par tournoi AVANT enrich_salle, qui visite la page détail de
                # chaque ligne (1 seule visite par tournoi au lieu d'une par match du plateau).
                team_df = collapse_to_tournaments(team_df, t)
            with mesure_ffhb():
                if page is None:
                    team_df = ffhb_json.enrich_salle(team_df, salle_cache, on_match=on_match)
                else:
                    team_df = enrich_salle(page, team_df, salle_cache, on_match=on_match)
            team_df = add_score_terrain(team_df, score_history or {})
            team_df.insert(0, "phase", t["phase"])
            team_df.insert(0, "categorie", t["categorie"])
            team_df.insert(0, "indice", t["indice"])
            team_df.insert(0, "section", t["section"])
            n_synced = sync_matches_to_sheet(team_df, t, differentiel=not tout_envoyer)
            if n_synced:
                print(f"  ✔ {n_synced} match(s) synchronisé(s) vers la sheet Matchs.")
            # Nettoyage domicile/extérieur (préfixe de poule FFHB + casse) APRÈS la synchro
            # sheet, jamais avant : build_match_payload() compare domicile/extérieur BRUTS à
            # equipe_ffhb_proposee (égalité stricte) pour savoir quel côté est nous — nettoyer
            # plus tôt casserait cette comparaison pour CHAQUE match du club.
            if not is_tournoi_team(t):
                # Un tournoi (M7/M9) est déjà propre : extérieur = liste d'adversaires nettoyés,
                # une 2e passe de nettoyage ne ferait que l'abîmer (indice en suffixe, etc.).
                team_df["domicile"] = team_df["domicile"].apply(_format_clean_opponent)
                team_df["extérieur"] = team_df["extérieur"].apply(_format_clean_opponent)
            team_calendrier = team_df
        else:
            print("  ⚠ Aucun match trouvé pour ce nom d'équipe dans la poule (mapping probablement faux).")

    team_classement = None
    if classement is not None and not classement.empty:
        cl = classement.copy()
        cl.insert(0, "phase", t["phase"])
        cl.insert(0, "categorie", t["categorie"])
        cl.insert(0, "indice", t["indice"])
        cl.insert(0, "section", t["section"])
        team_classement = cl

    return team_calendrier, team_classement

def run_club_scrape(outdir: str):
    """Scrape complet, usage local/interactif. Écrase entièrement les fichiers de sortie."""
    mapping_path = os.path.join(outdir, "team_mapping.csv")
    if not os.path.exists(mapping_path):
        print("⚠ Aucun team_mapping.csv trouvé. Lancez d'abord l'option 1 (génération du mapping).")
        return
    mapping = pd.read_csv(mapping_path, encoding="utf-8-sig")
    mapping["equipe_ffhb_proposee"] = mapping["equipe_ffhb_proposee"].fillna("").astype(str).str.strip()
    mapping["poule_url"] = mapping["poule_url"].fillna("").astype(str).str.strip()
    # poule_url != "" exclut les équipes sans championnat FFHB (ex. Loisirs, ajoutées à la
    # main dans team_mapping.csv juste pour le rapprochement domicile/extérieur des matchs
    # saisis manuellement — voir build_weekend_payload.py) : rien à scraper pour elles.
    mapping = mapping[(mapping["equipe_ffhb_proposee"] != "") & (mapping["poule_url"] != "")]
    if mapping.empty:
        print("⚠ Aucune équipe avec un nom FFHB validé dans team_mapping.csv.")
        return

    salle_cache = load_club_salle_cache(outdir)
    previous = os.path.join(outdir, "calendrier_club.csv")
    score_history = load_score_history(pd.read_csv(previous, encoding="utf-8-sig") if os.path.exists(previous) else None)
    poule_cache = {}
    calendrier_rows = []
    classement_rows = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        for _, t in mapping.iterrows():
            cal, cls = scrape_one_mapping_row(page, poule_cache, salle_cache, t, score_history=score_history)
            if cal is not None:
                calendrier_rows.append(cal)
            if cls is not None:
                classement_rows.append(cls)
        browser.close()

    calendrier_club = pd.concat(calendrier_rows, ignore_index=True) if calendrier_rows else pd.DataFrame()
    classements_club = pd.concat(classement_rows, ignore_index=True) if classement_rows else pd.DataFrame()

    save_if(calendrier_club, os.path.join(outdir, "calendrier_club.csv"), "Calendrier club (toutes équipes)")
    save_if(classements_club, os.path.join(outdir, "classements_club.csv"), "Classements club (toutes équipes)")

def find_teams_without_match(full_mapping: pd.DataFrame, final_calendrier: pd.DataFrame, key_cols: list) -> list:
    """Sécurité demandée par Julien (2026-09-10, suite aux mappings cassés M18G B puis M18G D,
    tous deux invisibles en silence pendant des jours) : toute équipe de team_mapping.csv qui a
    un poule_url (donc un vrai championnat FFHB) DOIT avoir au moins 1 ligne dans
    calendrier_club.csv — si ce n'est pas le cas, c'est très probablement le même piège "club
    porteur" (equipe_ffhb_proposee qui ne correspond plus au nom affiché par la FFHB, cf
    CLAUDE.md), pas une absence légitime de match. Porte sur `full_mapping` (TOUTES les équipes
    mappées, pas seulement celles filtrées par --teams sur ce run précis) et sur
    `final_calendrier` (déjà fusionné avec les données des runs précédents) — sinon un run
    partiel masquerait une équipe cassée hors de son périmètre, ou un run qui vient de rescraper
    une équipe donnée verrait sa propre correction non reflétée avant fusion."""
    if full_mapping.empty:
        return []
    if final_calendrier is None or final_calendrier.empty:
        return list(full_mapping["id"])
    # fillna("") AVANT astype(str) des deux côtés — piège déjà documenté ailleurs dans ce
    # fichier (sync_amicaux) : `v or ""` ne catche PAS NaN (truthy en Python, donne le texte
    # littéral "nan"), et une colonne vide pour toutes les lignes d'un CSV (ex. "indice" pour
    # M16/M17, sans indice) est lue par pandas comme NaN, pas "". Première version de cette
    # fonction utilisait `t.get(c, "") or ""` ligne par ligne — retombait exactement dans ce
    # piège (indice="nan" côté mapping vs indice="" côté calendrier, aucune équipe sans indice
    # ne matchait jamais, 2 faux positifs constatés en testant : M16/M17).
    cal_keys = set(
        tuple(x) for x in final_calendrier[key_cols].fillna("").astype(str).itertuples(index=False, name=None)
    )
    mapping_keys = full_mapping[["id"] + key_cols].fillna("")
    for c in key_cols:
        mapping_keys[c] = mapping_keys[c].astype(str)
    missing = []
    for _, t in mapping_keys.iterrows():
        key = tuple(t[c] for c in key_cols)
        if key not in cal_keys:
            missing.append(t["id"])
    return missing


def poule_team_names(calendrier, classement) -> list:
    """Noms d'équipe d'une poule : ceux des matchs, plus ceux du classement."""
    names = []
    if calendrier is not None and not calendrier.empty:
        names += list(calendrier["domicile"]) + list(calendrier["extérieur"])
    if classement is not None and not classement.empty:
        col = next((c for c in classement.columns if "club" in str(c).lower() or "équipe" in str(c).lower()), None)
        if col is not None:
            names += [clean_text(str(v)) for v in classement[col]]
    return sorted({n for n in names if n and str(n) != "nan"})


def find_unconfirmed_matches_needing_attention(final_calendrier: pd.DataFrame, today: datetime.date, threshold_days: int = 7) -> list:
    """2e sécurité demandée par Julien (2026-09-17), suite à 2 mappings cassés coup sur coup
    (M15G Rés. puis Seniors F A, Entente Lyon Est Handball) : dans les 2 cas, l'équipe avait
    déjà des lignes historiques dans calendrier_club.csv (scrapées avant que la FFHB ne change
    son nom d'affichage), donc invisible pour find_teams_without_match ci-dessus — seul le
    SYMPTÔME était visible : un match du week-end encore marqué non confirmé alors que la FFHB
    avait bel et bien publié un horaire précis depuis plusieurs jours.

    Julien : "il est impossible qu'un match ne soit pas à jour dans la semaine précédant la
    rencontre, donc si on a un match à confirmer il faut s'inquiéter et chercher la cause" —
    donc, indépendamment de toute logique de mapping, toute ligne encore `date_confirmee` !=
    True dont la date estimée (borne basse de la plage FFHB) tombe à moins de `threshold_days`
    jours d'aujourd'hui (passée OU à venir — un match déjà passé et toujours non confirmé est
    au moins aussi suspect) est un signal à remonter tel quel, à charge pour Julien/nous de
    creuser la cause (mapping cassé, format FFHB changé, ou simplement pas encore publié)."""
    if final_calendrier is None or final_calendrier.empty:
        return []
    if "date_confirmee" not in final_calendrier.columns or "date/heure" not in final_calendrier.columns:
        return []
    confirmee = final_calendrier["date_confirmee"].fillna("").astype(str).str.strip().str.lower()
    unconfirmed = final_calendrier[confirmee != "true"]
    flagged = []
    for _, row in unconfirmed.iterrows():
        d = earliest_date_in_string(str(row.get("date/heure", "") or ""))
        if d is None or (d - today).days > threshold_days:
            continue
        label = " ".join(
            str(x) for x in [row.get("section", ""), row.get("indice", ""), row.get("categorie", "")]
            if str(x) and str(x) != "nan"
        )
        flagged.append(f"{label} (journée {row.get('journée', '?')}, {row.get('date/heure', '')})")
    return flagged


def _merge_by_key(prev: pd.DataFrame, new: pd.DataFrame, key_cols: list, preserve_col: str = None) -> pd.DataFrame:
    """Remplace dans `prev` les lignes des équipes présentes dans `new` (par key_cols),
    garde le reste de `prev` intact, ajoute les lignes de `new`.

    `preserve_col`, si fourni (ex. "journée"), protège de ce remplacement les lignes de
    `prev` dont cette colonne vaut "Amical" (insensible à la casse), même si leur clé
    d'équipe est aussi présente dans `new` — sinon un match amical/tournoi ajouté à la
    main (même équipe+phase que des matchs FFHB réels) se fait silencieusement effacer au
    prochain scraping de cette équipe (constaté le 2026-08-19 : 2 matchs du tournoi de
    Blavozy ajoutés le 2026-08-17 disparus après le cron nocturne suivant)."""
    if prev is None or prev.empty:
        return new
    if new is None or new.empty:
        return prev
    # fillna("") est indispensable : NaN != NaN en Python/pandas, donc sans ça les
    # équipes sans indice (ex. M16, M17 — colonne "indice" vide) ne se dédoublonnaient
    # jamais d'un run à l'autre, accumulant des lignes en double à chaque scraping.
    prev_keys = prev[key_cols].fillna("")
    new_keys = set(tuple(x) for x in new[key_cols].fillna("").itertuples(index=False, name=None))
    keep_mask = ~prev_keys.apply(lambda r: tuple(r) in new_keys, axis=1)
    if preserve_col and preserve_col in prev.columns:
        is_amical = prev[preserve_col].fillna("").astype(str).str.strip().str.casefold() == "amical"
        keep_mask = keep_mask | is_amical
    return pd.concat([prev[keep_mask], new], ignore_index=True)

def run_resync_sheet(mapping_dir: str, outdir: str, teams_filter: str):
    """Renvoie vers la sheet 'Matchs' (upsert add_match, par code FFHB) tous les
    matchs déjà présents dans data/calendrier_club.csv, SANS re-scraper FFHB —
    juste une relecture des CSV locaux + build_match_payload() + post. Sert à
    corriger rétroactivement des lignes déjà écrites dans la sheet après une
    évolution de build_match_payload() (ex. casse des noms d'adversaires,
    2026-08-17) : les futurs scrapes auraient la bonne casse de toute façon,
    ceci corrige l'historique déjà écrit sans attendre que chaque match soit
    re-scrapé naturellement. Idempotent (re-lancer plusieurs fois ne fait que
    ré-écraser les mêmes valeurs)."""
    mapping_path = os.path.join(mapping_dir, "team_mapping.csv")
    calendrier_path = os.path.join(outdir, "calendrier_club.csv")
    if not os.path.exists(mapping_path):
        print("⚠ Aucun team_mapping.csv trouvé.")
        sys.exit(1)
    if not os.path.exists(calendrier_path):
        print("⚠ Aucun calendrier_club.csv trouvé — rien à resynchroniser.")
        sys.exit(1)

    mapping = pd.read_csv(mapping_path, encoding="utf-8-sig")
    mapping["equipe_ffhb_proposee"] = mapping["equipe_ffhb_proposee"].fillna("").astype(str).str.strip()
    mapping = mapping[mapping["equipe_ffhb_proposee"] != ""]

    ids_filter = [s.strip() for s in teams_filter.split(",") if s.strip()] if teams_filter else []
    if ids_filter:
        mapping = mapping[mapping["id"].isin(ids_filter)]
    if mapping.empty:
        print("⚠ Aucune équipe à traiter (mapping vide ou filtre sans correspondance).")
        sys.exit(1)

    calendrier = pd.read_csv(calendrier_path, encoding="utf-8-sig")
    for col in ("section", "indice", "categorie", "phase"):
        calendrier[col] = calendrier[col].fillna("").astype(str)

    total_ok = 0
    for _, t in mapping.iterrows():
        t_indice = "" if pd.isna(t["indice"]) else str(t["indice"])
        mask = (
            (calendrier["section"] == str(t["section"]))
            & (calendrier["indice"] == t_indice)
            & (calendrier["categorie"] == str(t["categorie"]))
            & (calendrier["phase"] == str(t["phase"]))
        )
        team_calendrier = calendrier[mask]
        n_ok = sync_matches_to_sheet(team_calendrier, t)
        if n_ok:
            print(f"  ✔ {t['id']}: {n_ok} match(s) resynchronisé(s).")
        total_ok += n_ok
    print(f"Total : {total_ok} match(s) resynchronisé(s) vers la sheet Matchs.")

def run_club_scrape_ci(mapping_dir: str, outdir: str, teams_filter: str, mode: str = "json",
                       tout_envoyer: bool = False):
    """Scrape non interactif pour CI. Ne remplace que les équipes concernées dans les
    fichiers de sortie (les autres équipes gardent leurs données du run précédent) et
    écrit data/last_update.json avec le statut du run."""
    mapping_path = os.path.join(mapping_dir, "team_mapping.csv")
    if not os.path.exists(mapping_path):
        print("⚠ Aucun team_mapping.csv trouvé — lancez d'abord sync-mapping.")
        sys.exit(1)

    mapping = pd.read_csv(mapping_path, encoding="utf-8-sig")
    mapping["equipe_ffhb_proposee"] = mapping["equipe_ffhb_proposee"].fillna("").astype(str).str.strip()
    mapping["poule_url"] = mapping["poule_url"].fillna("").astype(str).str.strip()
    # poule_url != "" exclut les équipes sans championnat FFHB (ex. Loisirs, ajoutées à la
    # main dans team_mapping.csv juste pour le rapprochement domicile/extérieur des matchs
    # saisis manuellement — voir build_weekend_payload.py) : rien à scraper pour elles, sans
    # ce filtre le run nocturne échouerait dessus (URL vide) à chaque passage.
    # Signalements sur les lignes avec un lien, y compris celles sans nom (jamais scrapées).
    equipes_sans_nom = [
        t["id"] for _, t in mapping.iterrows() if t["poule_url"] and not t["equipe_ffhb_proposee"]
    ]
    liens_sans_poule = [
        t["id"] for _, t in mapping.iterrows() if t["poule_url"] and not _poule_id(t["poule_url"])
    ]
    mapping = mapping[(mapping["equipe_ffhb_proposee"] != "") & (mapping["poule_url"] != "")]
    # Copie AVANT le filtre --teams (qui suit) : sert à la vérification finale "toute équipe
    # avec un lien de poule doit avoir au moins 1 match dans calendrier_club.csv", qui doit
    # porter sur TOUTES les équipes mappées, même sur un run partiel qui n'en re-scrape que
    # certaines — sinon un run partiel masquerait les équipes cassées hors de son périmètre.
    full_mapping = mapping.copy()

    ids_filter = [s.strip() for s in teams_filter.split(",") if s.strip()] if teams_filter else []
    if ids_filter:
        mapping = mapping[mapping["id"].isin(ids_filter)]
    if mapping.empty:
        print("⚠ Aucune équipe à traiter (mapping vide ou filtre sans correspondance).")
        sys.exit(1)

    os.makedirs(outdir, exist_ok=True)
    calendrier_path = os.path.join(outdir, "calendrier_club.csv")
    classements_path = os.path.join(outdir, "classements_club.csv")
    prev_calendrier = pd.read_csv(calendrier_path, encoding="utf-8-sig") if os.path.exists(calendrier_path) else pd.DataFrame()
    prev_classements = pd.read_csv(classements_path, encoding="utf-8-sig") if os.path.exists(classements_path) else pd.DataFrame()

    salle_cache = load_club_salle_cache(outdir, played_only=(mode != "json"))
    score_history = load_score_history(prev_calendrier)
    poule_cache = {}
    calendrier_rows = []
    classement_rows = []
    refreshed_ids = []
    refreshed_no_match_ids = []
    erreurs = []
    noms_introuvables = []

    global _RUN_STARTED_AT
    reset_stats()
    load_sheet.cache_clear()
    load_sheet()  # une seule lecture, au début du passage
    _RUN_STARTED_AT = datetime.datetime.now(datetime.timezone.utc).isoformat()
    team_total = len(mapping)
    post_progress(0, team_total, "", done=False)

    with ouvrir_page(mode) as page:
        # File d'attente : en mode json, une équipe en échec est retentée une fois, après les
        # autres (la FFHB répond parfois « 405 » sur une page pendant un moment).
        queue = [(i, t, False) for i, (_, t) in enumerate(mapping.iterrows(), start=1)]
        while queue:
            team_index, t, second_try = queue.pop(0)
            if second_try:
                time.sleep(RETRY_TEAM_PAUSE)
            label = " ".join(str(x) for x in [t["section"], t["indice"], t["categorie"]] if str(x) and str(x) != "nan")

            def on_journee(j, num_journees, _idx=team_index, _label=label):
                post_progress(_idx, team_total, _label, phase="journees", journee=j, journee_total=num_journees)

            def on_match(m, num_matches, from_cache, _idx=team_index, _label=label):
                post_progress(_idx, team_total, _label, phase="details", match=m, match_total=num_matches)

            post_progress(team_index, team_total, label)
            try:
                cal, cls = scrape_one_mapping_row(page, poule_cache, salle_cache, t, on_journee=on_journee,
                                                  on_match=on_match, score_history=score_history,
                                                  tout_envoyer=tout_envoyer)
                if cal is not None:
                    calendrier_rows.append(cal)
                else:
                    # Équipe explicitement traitée ce run (pas un simple "hors périmètre du
                    # --teams") mais 0 ligne récupérée — signal distinct de equipes_sans_match
                    # (qui ne regarde que l'historique déjà connu, potentiellement périmé) : ce
                    # run-ci vient d'essayer et n'a rien trouvé de frais, cf find_teams_without_match.
                    refreshed_no_match_ids.append(t["id"])
                if cls is not None:
                    classement_rows.append(cls)
                refreshed_ids.append(t["id"])
                # Nom changé par la FFHB : on montre les équipes actuelles, sans corriger.
                names = poule_team_names(*poule_cache[t["poule_url"]])
                if names and norm_name(t["equipe_ffhb_proposee"]) not in map(norm_name, names):
                    noms_introuvables.append(
                        {"id": t["id"], "nom_enregistre": t["equipe_ffhb_proposee"], "equipes_de_la_poule": names}
                    )
            except Exception as e:
                print(f"  ❌ Erreur sur {t['id']}: {e}")
                if mode == "json" and not second_try:
                    print("     -> nouvelle tentative en fin de run.")
                    queue.append((team_index, t, True))
                else:
                    erreurs.append(t["id"])

    new_calendrier = pd.concat(calendrier_rows, ignore_index=True) if calendrier_rows else pd.DataFrame()
    new_classements = pd.concat(classement_rows, ignore_index=True) if classement_rows else pd.DataFrame()

    key_cols = ["section", "indice", "categorie", "phase"]
    final_calendrier = _merge_by_key(prev_calendrier, new_calendrier, key_cols, preserve_col="journée")
    final_classements = _merge_by_key(prev_classements, new_classements, key_cols)

    save_if(final_calendrier, calendrier_path, "Calendrier club")
    save_if(final_classements, classements_path, "Classements club")

    equipes_sans_match = find_teams_without_match(full_mapping, final_calendrier, key_cols)
    if equipes_sans_match:
        print(
            f"\n⚠ {len(equipes_sans_match)} équipe(s) avec un lien de poule FFHB mais 0 match "
            f"dans calendrier_club.csv (mapping probablement faux, cf CLAUDE.md 'club porteur') : "
            + ", ".join(equipes_sans_match)
        )
    if refreshed_no_match_ids:
        print(
            f"\n⚠ {len(refreshed_no_match_ids)} équipe(s) rafraîchie(s) ce run mais 0 ligne fraîche "
            f"récupérée (mapping probablement cassé depuis un run précédent, historique préservé "
            f"mais périmé) : " + ", ".join(refreshed_no_match_ids)
        )

    matchs_a_verifier = find_unconfirmed_matches_needing_attention(
        final_calendrier, datetime.datetime.now(datetime.timezone.utc).date()
    )
    if matchs_a_verifier:
        print(
            f"\n⚠ {len(matchs_a_verifier)} match(s) non confirmé(s) à moins de 7 jours "
            f"(ou déjà passé(s)) — vérifier la cause : " + "; ".join(matchs_a_verifier)
        )

    status = {
        "derniere_maj": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "mode": "partiel" if ids_filter else "complet",
        "equipes_rafraichies": refreshed_ids,
        "erreurs": erreurs,
        "equipes_sans_match": equipes_sans_match,
        "equipes_rafraichies_sans_nouveau_match": refreshed_no_match_ids,
        "matchs_a_verifier": matchs_a_verifier,
        "noms_introuvables": noms_introuvables,
        "equipes_sans_nom": equipes_sans_nom,
        "liens_sans_poule": liens_sans_poule,
        "envois": {
            "envoi_complet": tout_envoyer,
            "envoyes": STATS["envoyes"],
            "inchanges": STATS["inchanges"],
            "echecs": len(STATS["echecs"]),
        },
        "envois_en_echec": STATS["echecs"],
        "temps_secondes": {
            "lecture_ffhb": round(STATS["temps_ffhb"]),
            "lecture_feuille": round(STATS["temps_feuille"]),
            "envoi_matchs": round(STATS["temps_envois"]),
            "envoi_progression": round(STATS["temps_progression"]),
        },
        "appels": {"matchs": STATS["appels_envois"], "progression": STATS["appels_progression"]},
    }
    for t in noms_introuvables:
        print(f"\n⚠ {t['id']} : « {t['nom_enregistre']} » absent de la poule. Équipes actuelles : "
              + " | ".join(t["equipes_de_la_poule"]))
    if equipes_sans_nom:
        print(f"\n⚠ Lien de poule mais aucun nom d'équipe (non scrapées) : {', '.join(equipes_sans_nom)}")
    if liens_sans_poule:
        print(f"\n⚠ Lien sans numéro de poule (la FFHB affiche la poule en cours) : {', '.join(liens_sans_poule)}")
    with open(os.path.join(outdir, "last_update.json"), "w", encoding="utf-8") as f:
        json.dump(status, f, ensure_ascii=False, indent=2)
    print(
        f"\n✔ last_update.json -> {len(refreshed_ids)} équipe(s) rafraîchie(s), {len(erreurs)} erreur(s), "
        f"{len(equipes_sans_match)} équipe(s) sans match malgré un lien FFHB, "
        f"{len(refreshed_no_match_ids)} équipe(s) rafraîchie(s) sans match frais, "
        f"{len(matchs_a_verifier)} match(s) non confirmé(s) à vérifier."
    )
    print(
        f"Matchs : {STATS['envoyes']} envoyé(s), {STATS['inchanges']} inchangé(s), {len(STATS['echecs'])} en échec.\n"
        f"Temps : lecture FFHB {STATS['temps_ffhb']:.0f} s, lecture feuille {STATS['temps_feuille']:.0f} s, "
        f"envoi des matchs {STATS['temps_envois']:.0f} s ({STATS['appels_envois']} appels), "
        f"progression {STATS['temps_progression']:.0f} s ({STATS['appels_progression']} appels)."
    )
    all_problems = STATS["echecs"] + erreurs + equipes_sans_match + refreshed_no_match_ids + matchs_a_verifier
    post_progress(team_total, team_total, "", done=True, error=(", ".join(all_problems) if all_problems else None))
    # Ne fait PLUS échouer le run (pas de sys.exit(1)) : un exit non-zéro fait échouer tout le
    # job GitHub Actions, ce qui saute les étapes suivantes (sync-amicaux, instantané classement,
    # ET LE COMMIT) — donc les données d'équipes parfaitement valides scrapées la même nuit
    # n'étaient jamais sauvegardées non plus, à cause d'UNE SEULE équipe cassée (vécu le
    # 2026-09-18 : 15 équipes correctement rafraîchies perdues à cause d'1 seule en échec).
    # Demande de Julien (2026-09-18) : ne jamais bloquer l'exécution, notifier autrement (voir
    # l'étape dédiée dans scrape-ffhb.yml, qui ouvre/commente une issue GitHub à partir de
    # last_update.json plutôt que de compter sur l'échec du job) — le statut détaillé reste dans
    # last_update.json (et sur le site) exactement comme avant, `all_problems` toujours calculé
    # ci-dessus pour l'affichage console/progress, juste plus utilisé pour arrêter le process.

def main():
    if len(sys.argv) > 1:
        parser = argparse.ArgumentParser(description="Scraper FFHB club (mode CI non interactif)")
        sub = parser.add_subparsers(dest="command", required=True)

        p_sync = sub.add_parser("sync-mapping", help="Ajoute les nouvelles équipes du sheet à team_mapping.csv")
        p_sync.add_argument("--mapping-dir", default="scraper")
        p_sync.add_argument("--mode", choices=MODES, default="json")

        p_scrape = sub.add_parser("scrape", help="Scrape le calendrier/classement des équipes du mapping")
        p_scrape.add_argument("--mapping-dir", default="scraper")
        p_scrape.add_argument("--outdir", default="data")
        p_scrape.add_argument("--teams", default="", help="IDs séparés par des virgules (vide = toutes)")
        p_scrape.add_argument("--mode", choices=MODES, default="json")
        p_scrape.add_argument("--tout-envoyer", action="store_true",
                              help="Renvoie tous les matchs à la sheet Matchs, même inchangés")

        p_resync = sub.add_parser("resync-sheet", help="Renvoie les matchs déjà scrapés vers la sheet Matchs (upsert, sans re-scraper FFHB) — pour corriger rétroactivement des lignes déjà écrites")
        p_resync.add_argument("--mapping-dir", default="scraper")
        p_resync.add_argument("--outdir", default="data")
        p_resync.add_argument("--teams", default="", help="IDs séparés par des virgules (vide = toutes)")

        p_amicaux = sub.add_parser("sync-amicaux", help="Ajoute à calendrier_club.csv les matchs 'Amical' saisis à la main dans la sheet Matchs (jamais scrapés depuis FFHB)")
        p_amicaux.add_argument("--mapping-dir", default="scraper")
        p_amicaux.add_argument("--outdir", default="data")

        args = parser.parse_args()
        if args.command == "sync-mapping":
            sync_mapping(args.mapping_dir, args.mode)
        elif args.command == "scrape":
            run_club_scrape_ci(args.mapping_dir, args.outdir, args.teams, args.mode, args.tout_envoyer)
        elif args.command == "resync-sheet":
            run_resync_sheet(args.mapping_dir, args.outdir, args.teams)
        elif args.command == "sync-amicaux":
            sync_amicaux(args.mapping_dir, args.outdir)
        return

    print("Bonjour 👋 — Scraper FFHB club")
    print("1) Générer/mettre à jour le mapping équipes (team_mapping.csv)")
    print("2) Lancer le scraping complet du club (à partir du mapping validé)")
    try:
        choice = input("Choix (1/2) : ").strip()
    except EOFError:
        choice = ""

    outdir = os.path.join(os.path.dirname(__file__), "export")
    os.makedirs(outdir, exist_ok=True)

    if choice == "1":
        build_mapping(outdir)
    elif choice == "2":
        run_club_scrape(outdir)
    else:
        print("Choix invalide (1 ou 2 attendu).")

if __name__ == "__main__":
    main()
