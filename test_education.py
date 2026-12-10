import datetime as dt
import unittest
from PIL import Image, ImageDraw

from education import Catalog
from gazette_pdf import (
    application_times, column_positions, labelled_positions, scanned_table_positions, scoped_positions,
    table_header, table_positions, verified_positions,
)
from raster_table import Word, recognize_cells, ruled_grids, table_image
from spatial_table import recover_rows, spatial_rows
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

    def test_continuation_uses_the_previous_header_and_keeps_codes_distinct(self):
        _, columns = table_header([["ÜNVAN KODU", "UNVANI", "ARANILAN NİTELİKLER/GÖREV TANIMI"]])
        positions = list(column_positions([
            ["BR01", "Büro Personeli", "İktisat lisans programından mezun"],
            [None, None, "olmak."],
            ["BR02", "Büro Personeli", "Maliye lisans programından mezun olmak."],
            ["TOPLAM", "Açıklama", "Lisans mezunu olmak."],
        ], columns, 2, continuation=True))
        rules = {position.code: rule for _, position, rule in verified_positions(positions, self.catalog)}
        self.assertEqual(("3213",), rules["BR01"].programs)
        self.assertNotEqual(rules["BR01"], rules["BR02"])
        self.assertEqual({"BR01", "BR02"}, set(rules))

    def test_labelled_vertical_table(self):
        positions = list(table_positions([
            ["İNŞAAT MÜHENDİSİ", None], ["Nitelik ve Özel Şartlar:", None],
            ["İnşaat Mühendisliği lisans programından mezun olmak.", None],
            ["Birimi", "Kişi"], ["Genel Müdürlük", "1"],
        ], 4))
        self.assertEqual(1, len(list(verified_positions(positions, self.catalog))))

    def test_ocr_scope_carries_location_across_pages(self):
        page_one = ("GENEL MÜDÜRLÜK MERKEZ (ANKARA) TEŞKİLATINDA İSTİHDAM EDİLECEK POZİSYONLAR:\n"
                    "Destek Personeli (Şoför) Pozisyonu İçin:\n"
                    "a) Herhangi bir ortaöğretim kurumundan mezun olmak.\nb) KPSS puanı almak.\n")
        page_two = ("Destek Personeli (Aşçı) Pozisyonu İçin:\n"
                    "a) Herhangi bir ortaöğretim kurumundan mezun olmak.\nb) KPSS puanı almak.\n"
                    "GENEL MÜDÜRLÜK TAŞRA TEŞKİLATINDA İSTİHDAM EDİLECEK POZİSYONLAR:\n"
                    "Destek Personeli (Şoför) Pozisyonu İçin:\n"
                    "a) Herhangi bir ortaöğretim kurumundan mezun olmak.\nb) KPSS puanı almak.")
        first, scope = scoped_positions(page_one, 1, "ocr", "")
        second, _ = scoped_positions(page_two, 2, "ocr", scope)
        rules = list(verified_positions(first + second, self.catalog))
        self.assertEqual(3, len(rules))
        self.assertEqual(3, len({code for code, _, _ in rules}))

    def test_undergraduate_requirements_stay_distinct_from_postgraduate_or_faculty(self):
        rule = self.catalog.requirement("Bilgisayar Mühendisliği lisans mezunu olup, alanında yüksek lisans yapmış olmak.")
        self.assertIn("3124", rule.programs)
        programs = self.catalog.requirement("İktisat, Maliye bölümlerinin herhangi birinden lisans mezunu olmak.")
        self.assertEqual(2, len(programs.programs))
        forest = self.catalog.requirement(
            "Yükseköğrenim kurumlarına bağlı ön lisans programlarından; Ormancılık ve Orman Ürünleri "
            "programlarının birinden mezun olmak."
        )
        self.assertEqual("ON_LISANS", forest.level)
        self.assertIsNone(self.catalog.requirement("İktisadi ve İdari Bilimler Fakültesi mezunu olmak."))
        self.assertIsNone(self.catalog.requirement("Bilgisayar Mühendisliği alanında yüksek lisans mezunu olmak."))

    def test_scanned_rows_use_their_own_level_and_program_cells(self):
        cells = [
            ["Ünvan", "Öğrenim Durumu", "Aranan Nitelikler"],
            ["Diyetisyen", "Lisans", "1-Beslenme ve Diyetetik bölümünden mezun olmak.\n2-Hastanede görev yapmak."],
            ["Sağlık Teknikeri", "Ön Lisans", "Diş Protez Teknolojisi programından mezun olmak."],
            ["Sağlık Teknikeri", "Ön Lisans", "İlk ve Acil Yardım programından mezun olmak."],
            ["Hemşire", "Lisans", "İlgili bölümlerinden mezun olmak."],
        ]
        rows = list(verified_positions(scanned_table_positions(cells, 2), self.catalog))
        self.assertEqual(3, len(rows))
        self.assertEqual(3, len({identity for identity, _, _ in rows}))
        self.assertEqual("LISANS", rows[0][2].level)
        self.assertNotEqual(rows[1][2].programs, rows[2][2].programs)
        self.assertEqual("ON_LISANS", rows[1][2].level)

    def test_ocr_word_coordinates_do_not_cross_cell_boundaries(self):
        image = Image.new("L", (640, 310), 255)
        draw = ImageDraw.Draw(image)
        for y in (65, 110, 175, 250):
            draw.line((65, y, 590, y + 2), fill=50, width=2)
        for x in (65, 150, 280, 590):
            draw.line((x, 66, x, 251), fill=50, width=2)
        grids = list(ruled_grids(image))
        self.assertEqual(1, len(grids))
        _, boxes = table_image(image, grids[0])
        self.assertEqual((3, 3), (len(boxes), len(boxes[0])))

        def word(text, row, column):
            left, top, _, _ = boxes[row][column]
            return f"5\t1\t1\t1\t1\t1\t{left + 2}\t{top + 3}\t42\t13\t96\t{text}"

        tsv = "\n".join([word("Mühendis", 1, 1), word("Hemşire", 2, 1), word("Bilgisayar", 1, 2),
                         word("Hemşirelik", 2, 2)])
        self.assertEqual([["", "Mühendis", "Bilgisayar"], ["", "Hemşire", "Hemşirelik"]],
                         recognize_cells(tsv, boxes)[1:])

    def test_borderless_rows_use_geometry_before_matching_degrees(self):
        def word(text, x, y, width):
            return Word(text, x, y, width, 10, 100)

        words = [
            word("Ünvanı", 45, 15, 42), word("Adet", 120, 15, 20),
            word("Özel", 190, 15, 22), word("Şartlar", 216, 15, 36),
            word("Mühendis", 40, 47, 63), word("1", 128, 47, 6),
            word("Bilgisayar Mühendisliği lisans", 175, 40, 156),
            word("programından mezun olmak.", 175, 54, 140),
            word("Hemşire", 43, 77, 55), word("2", 128, 77, 6),
            word("Hemşirelik lisans", 175, 70, 119),
            word("mezunu olmak.", 175, 84, 88),
        ]
        rows, layouts = spatial_rows(words)
        self.assertEqual(["Mühendis", "Hemşire"], [title for _, title, _ in rows])
        self.assertIn("3124", self.catalog.requirement(rows[0][2]).programs)
        self.assertIn("3204", self.catalog.requirement(rows[1][2]).programs)
        # An anchor that is neither centered nor aligned cannot take the other row's education text.
        shifted = [word("1", 128, 59, 6) if item.text == "1" else item for item in words[4:]]
        self.assertEqual([], recover_rows(shifted, layouts[0], 10))

    def test_explicit_first_degree_stays_separate_from_later_degrees(self):
        rule = self.catalog.requirement(
            "Lisans derecesini Psikoloji, Yüksek Lisans derecesini Klinik Psikoloji ve "
            "Doktora derecesini Psikoloji ana bilim dallarından almış olmak."
        )
        self.assertEqual(("3286",), rule.programs)
        self.assertIsNone(self.catalog.requirement("Psikoloji alanında doktora derecesi almış olmak."))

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
