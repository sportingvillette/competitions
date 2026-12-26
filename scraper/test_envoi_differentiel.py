"""Envoi différentiel vers la feuille Matchs. Lancer : python -m unittest discover -s scraper
Aucun réseau : la feuille est un dictionnaire et post_match_to_sheet une capture."""
import contextlib
import io
import unittest
from unittest import mock

import pandas as pd

import scrape_ffhb_club as s

TEAM = {"section": "S", "indice": "A", "categorie": "M18", "genre": "G", "phase": "P1",
        "niveau": "Excellence", "poule_num": "3", "equipe_ffhb_proposee": "NOUS"}


def calendar_row(number=1, **changes):
    row = {"journée": "4", "date/heure": "samedi 19 septembre 2026 à 9H00", "domicile": "NOUS",
           "extérieur": "EUX", "score": "", "gymnase": "Gymnase A", "ville": "Genas",
           "lien": f"x/rencontre-{number}"}
    row.update(changes)
    return row


def write(payload, row=None):
    """Ce que upsertMatch écrirait, avec la mise en forme que Sheets applique."""
    row = dict(row or {c: "" for c in ["Score Source", *s.COLONNES_TOUJOURS, *s.COLONNES_SI_REMPLIES]})
    for column, field in s.COLONNES_TOUJOURS.items():
        row[column] = payload[field]
    for column, field in s.COLONNES_SI_REMPLIES.items():
        if payload[field]:
            row[column] = payload[field]
    if payload["eq1score"] or payload["eq2score"]:
        row["Score Source"] = "ffhb"
    row["Poule"] = row["Poule"].replace("3", "3,0") if row["Poule"] == "3" else row["Poule"]
    row["Heure"] = row["Heure"].lstrip("0")
    return row


def sheet_for(*rows, team=TEAM):
    return {p["code"]: write(p) for p in (s.build_match_payload(r, team) for r in rows)}


class DiffTest(unittest.TestCase):
    def send(self, sheet, rows, team=TEAM, differentiel=True, ok=True):
        sent = []
        with mock.patch.object(s, "load_sheet", lambda: sheet), \
                mock.patch.object(s, "post_match_to_sheet", lambda p: sent.append(p) or ok), \
                contextlib.redirect_stdout(io.StringIO()):
            s.sync_matches_to_sheet(pd.DataFrame(rows), team, differentiel=differentiel)
        return sent

    def check_one(self, sheet, rows, team=TEAM):
        """Exactement un envoi, puis plus rien une fois la feuille à jour."""
        sent = self.send(sheet, rows, team)
        self.assertEqual(len(sent), 1)
        updated = dict(sheet)
        updated[sent[0]["code"]] = write(sent[0], sheet.get(sent[0]["code"]))
        self.assertEqual(self.send(updated, rows, team), [])
        return sent[0]

    def setUp(self):
        s.reset_stats()
        self.rows = [calendar_row(1), calendar_row(2)]
        self.sheet = sheet_for(*self.rows)

    def test_up_to_date(self):
        self.assertEqual(self.send(self.sheet, self.rows), [])
        self.assertEqual(s.STATS["inchanges"], 2)

    def test_new_match(self):
        self.check_one(self.sheet, self.rows + [calendar_row(3)])

    def test_row_deleted_from_sheet(self):
        del self.sheet["rencontre-2"]
        self.check_one(self.sheet, self.rows)

    def test_date_set_time_and_venue_changed(self):
        undated = sheet_for(calendar_row(1, **{"date/heure": "19 septembre 2026 au 20 septembre 2026"}), self.rows[1])
        self.check_one(undated, self.rows)
        for changes in ({"date/heure": "samedi 19 septembre 2026 à 10H00"}, {"gymnase": "Gymnase B"}, {"gymnase": ""}):
            with self.subTest(changes=changes):
                self.check_one(self.sheet, [calendar_row(1, **changes), self.rows[1]])

    def test_score_published(self):
        self.check_one(self.sheet, [calendar_row(1, score="30 - 20"), self.rows[1]])

    def test_same_score_typed_by_hand_becomes_ffhb(self):
        rows = [calendar_row(1, score="30 - 20")]
        sheet = sheet_for(*rows)
        sheet["rencontre-1"]["Score Source"] = "manuel"
        self.check_one(sheet, rows)

    def test_score_becomes_penalty(self):
        sheet = sheet_for(calendar_row(1, score="30 - 20"))
        rows = [calendar_row(1, score="PE - 20", score_terrain="30 - 20")]
        with mock.patch.object(s, "load_sheet_scores", lambda: {"rencontre-1": ("30", "20")}):
            sent = self.check_one(sheet, rows)
        self.assertEqual((sent["eq1score"], sent["eq2score"], sent["winlose"]), ("30", "20", "Défaite (pénalité)"))

    def test_level_corrected(self):
        team = dict(TEAM, niveau="Div 1 AURA")
        self.check_one(sheet_for(self.rows[0]), [self.rows[0]], team)

    def test_empty_date_and_score_do_not_count(self):
        sheet = sheet_for(calendar_row(1, score="30 - 20"))
        self.assertEqual(self.send(sheet, [calendar_row(1, **{"date/heure": ""})]), [])

    def test_unreadable_sheet_sends_all(self):
        self.assertEqual(len(self.send(None, self.rows)), 2)

    def test_full_send(self):
        self.assertEqual(len(self.send(self.sheet, self.rows, differentiel=False)), 2)

    def test_failures_are_recorded(self):
        with mock.patch.object(s, "webapp_configured", lambda: True):
            self.send({}, self.rows, ok=False)
        self.assertEqual(s.STATS["echecs"], ["rencontre-1", "rencontre-2"])
        self.assertEqual(s.STATS["envoyes"], 0)


class LoadSheetTest(unittest.TestCase):
    def load(self, frame):
        s.load_sheet.cache_clear()
        with mock.patch.object(s.pd, "read_csv", side_effect=[frame]), contextlib.redirect_stdout(io.StringIO()):
            try:
                return s.load_sheet()
            finally:
                s.load_sheet.cache_clear()

    def test_unusable_sheets(self):
        columns = ["Code Gesthand", "Score Source", *s.COLONNES_TOUJOURS, *s.COLONNES_SI_REMPLIES]
        self.assertIsNone(self.load(OSError("réseau")))
        self.assertIsNone(self.load(pd.DataFrame(columns=columns)))
        self.assertIsNone(self.load(pd.DataFrame([{"Code Gesthand": "a"}])))
        self.assertEqual(list(self.load(pd.DataFrame([dict.fromkeys(columns, "a")]))), ["a"])


class ProgressTest(unittest.TestCase):
    def test_throttled_except_team_changes_and_end(self):
        calls = []
        env = {"SHEET_WEBAPP_URL": "https://example.test", "SHEET_WEBAPP_SECRET": "x"}
        clock = iter([100.0 + i / 10 for i in range(100)])
        with mock.patch.dict(s.os.environ, env), mock.patch.object(s, "_RUN_STARTED_AT", "t"), \
                mock.patch.object(s.urllib.request, "urlopen", lambda *a, **k: calls.append(1)), \
                mock.patch.object(s.time, "monotonic", lambda: next(clock)):
            s.post_progress(0, 2)
            for journee in range(10):
                s.post_progress(1, 2, "A", phase="journees", journee=journee)
            s.post_progress(2, 2, "B")
            s.post_progress(2, 2, done=True)
        self.assertEqual(len(calls), 3)


if __name__ == "__main__":
    unittest.main()
