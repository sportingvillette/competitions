"""Côté domicile/extérieur envoyé à la feuille Matchs, pour chaque équipe de team_mapping.csv.

Lancer : python -m unittest discover -s scraper
Aucun envoi réseau : post_match_to_sheet est remplacé par une capture.
"""
import contextlib
import io
import os
import tempfile
import unittest
from unittest import mock

import pandas as pd

import scrape_ffhb_club as s

MAPPING_DIR = os.path.dirname(os.path.abspath(__file__))
OPPONENT = "M18M EXC - ADVERSAIRE HANDBALL 2"


def load_teams():
    mapping = pd.read_csv(os.path.join(MAPPING_DIR, "team_mapping.csv"), encoding="utf-8-sig")
    mapping["equipe_ffhb_proposee"] = mapping["equipe_ffhb_proposee"].fillna("").astype(str).str.strip()
    return [t for _, t in mapping[mapping["equipe_ffhb_proposee"] != ""].iterrows()]


def make_row(t, number, at_home, clean):
    """Une ligne calendrier, avec les noms bruts (scrape) ou nettoyés (CSV relu)."""
    names = [t["equipe_ffhb_proposee"], OPPONENT]
    if not at_home:
        names.reverse()
    if clean:
        names = [s._format_clean_opponent(n) for n in names]
    return {
        "section": t["section"], "indice": t["indice"], "categorie": t["categorie"], "phase": t["phase"],
        "journée": "1", "date/heure": "samedi 19 septembre 2026 à 15H00",
        "domicile": names[0], "extérieur": names[1], "score": "30 - 20",
        "lien": f"https://example.test/poule-1/rencontre-{number}/",
    }


class SidesTest(unittest.TestCase):
    def check(self, t, payload, at_home):
        ours, theirs = ("eq1", "eq2") if at_home else ("eq2", "eq1")
        self.assertEqual(payload[ours], t["section"])
        self.assertEqual(payload[theirs], "Adversaire Handball")
        self.assertEqual(payload[theirs + "x"], "2")
        self.assertEqual(payload["winlose"], "Victoire" if at_home else "Défaite")

    def test_every_team_raw_and_clean_names(self):
        for t in load_teams():
            for at_home in (True, False):
                for clean in (False, True):
                    with self.subTest(id=t["id"], at_home=at_home, clean=clean):
                        self.check(t, s.build_match_payload(make_row(t, 1, at_home, clean), t), at_home)

    def test_resync_sheet_clean_names(self):
        # Sans poule_url (Loisirs) : aucun match FFHB, donc rien à resynchroniser.
        teams = [t for t in load_teams() if s._s(t["poule_url"])]
        expected, rows = {}, []
        for i, t in enumerate(teams):
            for at_home in (True, False):
                number = 2 * i + at_home
                expected[f"rencontre-{number}"] = (t, at_home)
                rows.append(make_row(t, number, at_home, clean=True))

        sent = {}
        with tempfile.TemporaryDirectory() as outdir:
            pd.DataFrame(rows).to_csv(os.path.join(outdir, "calendrier_club.csv"), index=False, encoding="utf-8-sig")
            with mock.patch.object(s, "post_match_to_sheet", lambda p: sent.update({p["code"]: p}) if p else None), \
                    contextlib.redirect_stdout(io.StringIO()):
                s.run_resync_sheet(MAPPING_DIR, outdir, "")

        self.assertEqual(set(sent), set(expected))
        for code, (t, at_home) in expected.items():
            with self.subTest(id=t["id"], at_home=at_home):
                self.check(t, sent[code], at_home)

    def test_ent_abbreviation(self):
        us = "ENTENTE EST-LYONNAIS - SAINT-PRIEST (U18)"
        self.assertIs(s.find_our_side("Ent. Est-Lyonnais - Saint-Priest", "Istres", us), True)
        self.assertIs(s.find_our_side("Istres", "Ent. Est-Lyonnais - Saint-Priest", us), False)

    def test_unknown_side_is_not_sent(self):
        t = load_teams()[0]
        row = make_row(t, 1, True, clean=True)
        row["domicile"], row["extérieur"] = "Club A", "Club B"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(s.build_match_payload(row, t))


if __name__ == "__main__":
    unittest.main()
