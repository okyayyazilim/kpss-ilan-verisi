import datetime as dt
import unittest

from education import Catalog
from gazette_pdf import application_times, labelled_positions, table_positions, verified_positions
from update_feed import CATALOG, TURKEY, set_deadlines


class GraduationMatchingTest(unittest.TestCase):
    catalog = Catalog(CATALOG)

    def test_table_conditions_stay_in_their_positions(self):
        positions = list(table_positions([
            ["Sıra No", "Kadro\nÜnvanı", "Niteliği", "KPSS Puanı"],
            ["1", "Şehir Plancısı", "-Şehir ve Bölge\nPlanlama lisans programından\nmezun olmak.", "70"],
            ["2", "Zabıta Memuru", "-Lisans düzeyinde eğitim veren kurumların antrenörlük eğitimi,\n"
             "rekreasyon programlarının birinden mezun olmak,\n-En az B sınıfı ehliyete sahip olmak.", "65"],
        ], 1))
        verified = {position.title: rule for _, position, rule in verified_positions(positions, self.catalog)}
        self.assertEqual(("3322",), verified["Şehir Plancısı"].programs)
        self.assertIn("7101", verified["Zabıta Memuru"].programs)
        self.assertNotIn("3322", verified["Zabıta Memuru"].programs)

    def test_scanned_roles_and_ambiguous_requirements(self):
        positions = list(labelled_positions(
            "MÜ-1- MÜHENDİS\na-Bilgisayar Mühendisliği lisans programından mezun olmak.\n"
            "MÜ-2- DESTEK PERSONELİ\na-Herhangi bir ortaöğretim kurumundan mezun olmak.\n"
            "MÜ-3- DESTEK PERSONELİ\na-Ortaöğretim veya ön lisans mezunu olmak.", 3, "ocr"
        ))
        verified = {position.code: rule for _, position, rule in verified_positions(positions, self.catalog)}
        self.assertEqual({"MÜ-1", "MÜ-2"}, verified.keys())
        self.assertEqual("LISANS", verified["MÜ-1"].level)
        self.assertEqual("ORTAOGRETIM", verified["MÜ-2"].level)
        self.assertTrue(verified["MÜ-2"].fields()["allPrograms"])
        self.assertIsNone(self.catalog.requirement("İktisat lisans programından mezun olmak veya tecrübeli olmak."))
        self.assertIsNone(self.catalog.requirement("Kimya alanında doktora mezunu olmak."))
        self.assertIsNone(self.catalog.requirement("İktisat, Maliye yüksek lisans mezunu olmak."))

    def test_conflicting_repeated_role_is_not_matched(self):
        positions = list(labelled_positions(
            "MÜ-1- MÜHENDİS\na-İnşaat Mühendisliği lisans programından mezun olmak.\n"
            "MÜ-1- MÜHENDİS\na-Bilgisayar Mühendisliği lisans programından mezun olmak.", 2, "text"
        ))
        self.assertEqual([], list(verified_positions(positions, self.catalog)))

    def test_deadline_activates_when_applications_open(self):
        start, end = application_times(
            "Başvuru Başlangıç Tarihi ve Saati : 09.12.2026 - 09.00\n"
            "Son Başvuru Tarihi ve Saati : 23.12.2026 - 13.00\n"
            "Aday Başvuru Bilgileri Dokümanı Son Teslim Tarihi ve Saati : 25.12.2026 - 17.00", TURKEY
        )
        self.assertEqual(dt.datetime(2026, 12, 23, 13, tzinfo=TURKEY).timestamp() * 1000, end)
        jobs = {"job": {"applicationStart": start, "applicationEnd": end}}
        set_deadlines(jobs, start - 1)
        self.assertEqual(0, jobs["job"]["deadline"])
        set_deadlines(jobs, start)
        self.assertEqual(end, jobs["job"]["deadline"])


if __name__ == "__main__":
    unittest.main()
