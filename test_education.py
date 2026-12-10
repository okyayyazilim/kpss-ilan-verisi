import datetime as dt
import unittest
from PIL import Image, ImageDraw

from education import Catalog
from gazette_pdf import (
    application_times, column_positions, is_kpss_notice, labelled_positions,
    scanned_table_positions, scoped_positions, table_header, table_positions, verified_positions,
)
from portals import _parse_sbb_range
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

    def test_slash_aliases_and_acikogretim_variants_match(self):
        rule = self.catalog.requirement("İşletme, Elektrik-Elektronik Mühendisliği lisans programlarının birinden mezun olmak.")
        self.assertIsNotNone(rule)
        self.assertIn("3226", rule.programs)  # İŞLETME / İŞLETMECİLİK
        self.assertIn("4104", rule.programs)  # İŞLETME (AÇIKÖĞRETİM)
        self.assertIn("3162", rule.programs)  # ELEKTRİK VE ELEKTRONİK MÜHENDİSLİĞİ / ELEKTRİK-ELEKTRONİK MÜHENDİSLİĞİ

    def test_scanned_roles_and_multi_level_requirements(self):
        positions = list(labelled_positions(
            "MÜ-1- MÜHENDİS\na-Bilgisayar Mühendisliği lisans programından mezun olmak.\n"
            "MÜ-2- DESTEK PERSONELİ\na-Herhangi bir ortaöğretim kurumundan mezun olmak.\n"
            "MÜ-3- DESTEK PERSONELİ\na-Ortaöğretim veya ön lisans mezunu olmak.", 3, "ocr"
        ))
        verified = {position.code: rule for _, position, rule in verified_positions(positions, self.catalog)}
        self.assertEqual({"MÜ-1", "MÜ-2", "MÜ-3"}, verified.keys())
        self.assertEqual("LISANS", verified["MÜ-1"].level)
        self.assertEqual(("ORTAOGRETIM",), verified["MÜ-2"].levels)
        self.assertTrue(verified["MÜ-2"].fields()["allPrograms"])
        self.assertEqual(("ORTAOGRETIM", "ON_LISANS"), verified["MÜ-3"].levels)
        self.assertTrue(verified["MÜ-3"].fields()["allPrograms"])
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
        self.assertIn("3213", rules["BR01"].programs)
        self.assertIn("4102", rules["BR01"].programs)
        self.assertNotEqual(rules["BR01"], rules["BR02"])
        self.assertEqual({"BR01", "BR02"}, set(rules))

    def test_bolum_header_table_and_faculty_prose(self):
        positions = list(table_positions([
            ["Bölüm", "Başvuru Türü", "Personel Sayısı"],
            ["İstatistik, İktisat, Maliye, Sosyoloji", "KPSS P3", "1"],
            ["Grafik Tasarımı, Radyo, Sinema ve Televizyon", "KPSS P3", "1"],
        ], 2))
        verified = list(verified_positions(positions, self.catalog))
        self.assertEqual(2, len(verified))
        self.assertIn("3223", verified[0][2].programs)
        self.assertIn("3287", verified[1][2].programs)

        doc_reqs = self.catalog.document_requirements(
            "III- SINAVA BAŞVURU ŞARTLARI\n"
            "- Hukuk, Siyasal, İktisat, İşletme, İktisadi ve İdari Bilimler Fakülteleri ile "
            "en az 4 yıl eğitim veren ve bunlara denkliği yetkili makamlarca kabul edilen "
            "öğrenim kurumlarından birini bitirmiş olmak,\n"
            "- KPSSP48 puan türünden en az 70 almış olmak."
        )
        self.assertEqual(1, len(doc_reqs))
        self.assertIn("3209", doc_reqs[0].programs)
        self.assertIn("3213", doc_reqs[0].programs)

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

    def test_undergraduate_requirements_stay_distinct_from_postgraduate(self):
        rule = self.catalog.requirement("Bilgisayar Mühendisliği lisans mezunu olup, alanında yüksek lisans yapmış olmak.")
        self.assertIn("3124", rule.programs)
        programs = self.catalog.requirement("İktisat, Maliye bölümlerinin herhangi birinden lisans mezunu olmak.")
        self.assertIn("3213", programs.programs)
        self.assertIn("3254", programs.programs)
        forest = self.catalog.requirement(
            "Yükseköğrenim kurumlarına bağlı ön lisans programlarından; Ormancılık ve Orman Ürünleri "
            "programlarının birinden mezun olmak."
        )
        self.assertEqual("ON_LISANS", forest.level)
        iibf = self.catalog.requirement("İktisadi ve İdari Bilimler Fakültesi mezunu olmak.")
        self.assertIsNotNone(iibf)
        self.assertIn("3213", iibf.programs)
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

    def test_flexible_deadlines_and_sbb_range_and_kpss_filter(self):
        pub = dt.date(2026, 12, 8)
        s1, e1 = application_times(
            "Başvurular 08/12/2026-22/12/2026 tarihleri arasında saat 13:00'e kadar yapılacaktır.\n"
            "Bitiş tarihinde saat 13 :00 da sona erecektir.",
            TURKEY, pub,
        )
        self.assertEqual(dt.datetime(2026, 12, 22, 13, 0, 0, tzinfo=TURKEY).timestamp() * 1000, e1)
        self.assertLess(s1, e1)

        s2, e2 = application_times(
            "Başvurular ilanın yayım tarihinden itibaren 15 gün içinde mesai bitimine kadar yapılacaktır.",
            TURKEY, pub,
        )
        self.assertEqual(dt.datetime(2026, 12, 22, 17, 30, 0, tzinfo=TURKEY).timestamp() * 1000, e2)
        self.assertLess(s2, e2)

        sbb_s, sbb_e = _parse_sbb_range("( 4 Ocak - 8 Ocak )", dt.date(2026, 12, 2), dt.date(2026, 12, 10))
        self.assertEqual(dt.datetime(2027, 1, 4, 0, 0, 0, tzinfo=TURKEY).timestamp() * 1000, sbb_s)
        self.assertEqual(dt.datetime(2027, 1, 8, 23, 59, 59, tzinfo=TURKEY).timestamp() * 1000, sbb_e)

        self.assertTrue(is_kpss_notice("SÖZLEŞMELİ PERSONEL ALIM İLANI", "2026 KPSS P3 puanı ile alım yapılacaktır."))
        self.assertFalse(is_kpss_notice("ÖĞRETİM ÜYESİ ALIM İLANI", "2547 sayılı kanun uyarınca Doçent alınacaktır."))

    def test_kariyer_branch_titles_nbsp_and_equiv_faculty(self):
        from education import Requirement
        from portals import _is_hiring_title, _kariyer_title_programs

        nbsp_text = "POZİSYON\u00a0: Destek\nMEZUNİYET\u00a0:\u00a0Ortaöğretim (Lise ve dengi) mezunu olmak."
        nbsp_reqs = self.catalog.requirements(nbsp_text)
        self.assertEqual([Requirement("ORTAOGRETIM")], nbsp_reqs)

        title_prog = _kariyer_title_programs("Ziraat Mühendisliği Lisans Programı", self.catalog, "")
        self.assertEqual("LISANS", title_prog[0].level)

        branch_title = _kariyer_title_programs(
            "KTU.YRD.5- İktisat, İşletme bölümü mezunları",
            self.catalog,
            "en az 4 yıllık lisans eğitimi veren fakültelerin;",
        )
        self.assertIn("3213", branch_title[0].programs)

        equiv = self.catalog.document_requirements(
            "1.2. İktisadi ve idari bilimler, siyasal bilgiler, iktisat, işletme, hukuk fakültelerinden "
            "veya bunlara denkliği yetkili makamlarca kabul edilmiş yurt içi ve yurt dışındaki "
            "en az lisans düzeyindeki öğretim kurumlarından mezun olmak."
        )
        self.assertIn("3213", equiv[0].programs)
        self.assertIn("3141", equiv[0].programs)

        prose_equiv = self.catalog.document_requirements(
            "1) Rekabet uzman yardımcılığı (genel) kadrosu için; iktisat, işletme bölümlerinden "
            "ya da bunlara denkliği Yükseköğretim Kurulu tarafından kabul edilen öğretim kurumlarından mezun olmak."
        )
        self.assertIn("3213", prose_equiv[0].programs)

        _, em_end = application_times("BAŞVURU TARİHİ 24.12.2026 — 14.01.2027", TURKEY)
        self.assertEqual(dt.datetime(2027, 1, 14, 23, 59, 59, tzinfo=TURKEY).timestamp() * 1000, em_end)

        self.assertFalse(_is_hiring_title("680 Sözleşmeli Personel Alımı Kapsamında Yerleşen Adaylardan İstenilen Belgelere İlişkin Duyuru"))
        self.assertTrue(_is_hiring_title("Müfettiş Yardımcılığı Giriş Sınavı Duyurusu"))

    def test_extract_conditions_structured_criteria(self):
        from education import extract_conditions

        cond = extract_conditions(
            "CİNSİYET : Kadın\n"
            "- 2026 yılı KPSS(P94)'ten en az 70 puan almış olmak.\n"
            "- 35 (otuz beş) yaşını doldurmamış olmak (01/01/1992 ve daha sonra doğanlar).\n"
            "- YDS/e-YDS'den en az (C) düzeyinde puan almış olmak.\n"
            "- Alanında en az 3 yıl mesleki tecrübe sahibi olmak.\n"
            "- Yükseköğretim kurumlarının örgün eğitim programlarında aktif öğrenci kaydı bulunanlar başvuru yapamaz.\n"
            "- B sınıfı sürücü belgesine sahip olmak, MEB onaylı bilgisayar işletmeni sertifikası.\n"
            "- Yazılı ve sözlü sınav yapılmaksızın yalnızca KPSS puan sıralamasına göre yerleştirme yapılacaktır.",
            codes=("1103", "6225"),
        )
        self.assertEqual(70, cond["minScore"])
        self.assertEqual(["P94"], cond["scoreTypes"])
        self.assertEqual(35, cond["maxAge"])
        self.assertEqual("1992-01-01", cond["minBirthDate"])
        self.assertEqual(70, cond["minYds"])
        self.assertEqual("K", cond["gender"])
        self.assertEqual(3, cond["experienceYears"])
        self.assertEqual("Mülakatsız", cond["interview"])
        self.assertEqual(["ehliyet", "orgun_kisit", "sertifika_pc"], cond["reqTags"])

        mulakat = extract_conditions("Sözlü sınav ve mülakat ile personel alınacaktır. Erkek adaylar için askerlik durumu...")
        self.assertEqual("Mülakatlı", mulakat["interview"])
        self.assertNotIn("gender", mulakat)

    def test_llm_fallback_grounding_catalog_and_quota(self):
        import urllib.error
        from llm_extract import LlmExtractor

        source_text = (
            "Kurumumuz bünyesineKPSS P3 puanından en az 75 puan almış olmak şartıyla "
            "Bilgisayar Mühendisliği veya İktisat mezunları arasından uzman alınacaktır. "
            "Son başvuru 2026-12-28 saat 17:30'dur. Sözlü sınav yapılacaktır."
        )
        # 1. Grounded role matches catalog + condition fields + applicationEnd
        grounded_calls = []

        def fake_transport(prompt):
            grounded_calls.append(prompt)
            return {
                "kpss": True,
                "applicationEnd": "2026-12-28 17:30",
                "roles": [
                    {
                        "title": "Bilişim ve İktisat Uzmanı",
                        "levels": ["LISANS"],
                        "allPrograms": False,
                        "programNames": ["Bilgisayar Mühendisliği", "VarolmayanHayaliBolum"],
                        "facultyGroups": [],
                        "minScore": 75,
                        "scoreTypes": ["P3"],
                        "interview": "Mülakatlı",
                        "evidence": "Bilgisayar Mühendisliği veya İktisat mezunları arasından uzman alınacaktır",
                    },
                    {
                        "title": "Uydurma Kadro",
                        "levels": ["ORTAOGRETIM"],
                        "allPrograms": True,
                        "programNames": [],
                        "evidence": "Bu cümle ilanın içinde kesinlikle geçmiyor",
                    },
                ],
            }

        llm = LlmExtractor(api_key="test-key", max_calls=2, transport=fake_transport)
        res = llm.extract_job("rg:fake.pdf", "Uzman Alımı", source_text, self.catalog, TURKEY)
        self.assertIsNotNone(res)
        self.assertTrue(res["kpss"])
        self.assertEqual(dt.datetime(2026, 12, 28, 17, 30, 0, tzinfo=TURKEY).timestamp() * 1000, res["applicationEnd"])
        self.assertEqual(1, len(res["rows"]))
        _, _, req, cond = res["rows"][0]
        self.assertEqual("LISANS", req.level)
        self.assertEqual(("3124",), req.programs)
        self.assertEqual(75, cond["minScore"])
        self.assertEqual("Mülakatlı", cond["interview"])
        self.assertIn("rg:fake.pdf", llm.checked)

        # 2. Already checked job is not sent again
        self.assertIsNone(llm.extract_job("rg:fake.pdf", "Uzman Alımı", source_text, self.catalog, TURKEY))
        self.assertEqual(1, len(grounded_calls))

        # 3. Auth failure disables cleanly
        def auth_fail(_):
            raise urllib.error.HTTPError("https://example.test", 403, "Forbidden", {}, None)

        bad_llm = LlmExtractor(api_key="bad", max_calls=5, transport=auth_fail)
        self.assertIsNone(bad_llm.extract_job("rg:other.pdf", "Başka İlan", source_text, self.catalog, TURKEY))
        self.assertFalse(bad_llm.enabled)
        self.assertTrue(bad_llm.disabled_reason.startswith("HTTP 403"))

    def test_portal_retention_on_error_and_llm_recheck_unresolved_gazette(self):
        from unittest import mock
        import update_feed
        from llm_extract import LlmExtractor

        now = dt.datetime(2026, 12, 11, 10, 0, tzinfo=TURKEY)
        future_ms = int((now + dt.timedelta(days=5)).timestamp() * 1000)
        previous = {
            "gazetteEducationVersion": update_feed.EDUCATION_VERSION,
            "gazetteChecked": ["20261211"],
            "gazetteEducationChecked": ["20261210-4-1.pdf"],
            "jobs": [{
                "id": "rg:20261210-4-1.pdf",
                "source": update_feed.GAZETTE,
                "title": "Sözleşmeli Personel Alım İlanı",
                "url": "https://www.resmigazete.gov.tr/ilanlar/eskiilanlar/2026/12/20261210-4-1.pdf",
                "day": "2026-12-10",
                "deadline": future_ms,
                "applicationStart": future_ms - 86_400_000,
                "applicationEnd": future_ms,
                "kpss": True,
                "allPrograms": False,
                "programs": [],
            }],
            "portalJobs": [{
                "id": "sbb:keep1",
                "source": "SBB Kamu İlan",
                "title": "Korunan SBB İlanı",
                "url": "https://kamuilan.sbb.gov.tr/ilanDetay.aspx?kod=1",
                "day": "2026-12-10",
                "deadline": future_ms,
                "kpss": True,
                "allPrograms": True,
            }],
            "sources": {},
            "portalSources": {},
        }

        class FakeDoc:
            pages = ["Kurumumuza Bilgisayar Mühendisliği mezunu KPSS P3 puanı ile personel alınacaktır."]
            images = []
            ocr_pages = {}
            def text(self, idx): return self.pages[idx]
            def positions(self, ocr=None): return []
            def read_images(self, ocr, indexes): pass
            def has_ocr_text(self, idx): return False

        def fail(*_args, **_kwargs):
            raise RuntimeError("403 geo blocked")

        fake_llm = LlmExtractor(
            api_key="ok",
            max_calls=5,
            transport=lambda _: {
                "kpss": True,
                "applicationEnd": "",
                "roles": [{
                    "title": "Mühendis",
                    "levels": ["LISANS"],
                    "allPrograms": False,
                    "programNames": ["Bilgisayar Mühendisliği"],
                    "evidence": "Bilgisayar Mühendisliği mezunu KPSS P3 puanı ile personel alınacaktır",
                }],
            },
        )
        with (
            mock.patch.object(update_feed, "police", return_value=([], True)),
            mock.patch.object(update_feed, "gazette", return_value=([], True)),
            mock.patch.object(update_feed, "bik", return_value=([], True)),
            mock.patch.object(update_feed, "collect_sbb", side_effect=fail),
            mock.patch.object(update_feed, "collect_kariyer", side_effect=fail),
            mock.patch.object(update_feed, "collect_iskur", side_effect=fail),
            mock.patch.object(update_feed, "collect_osym_guides", return_value=[]),
            mock.patch.object(update_feed, "collect_institution_notices", return_value=[]),
            mock.patch.object(update_feed, "LlmExtractor", return_value=fake_llm),
            mock.patch.object(update_feed, "fetch", return_value=b"%PDF-fake"),
            mock.patch.object(update_feed, "Document", return_value=FakeDoc()),
        ):
            out = update_feed.update(previous, now, ocr=None)

        self.assertEqual(1, len(out["portalJobs"]))
        self.assertEqual("sbb:keep1", out["portalJobs"][0]["id"])
        self.assertEqual("llm", out["jobs"][0].get("educationMethod"))
        self.assertIn("3124", out["jobs"][0]["programs"])
        self.assertIn("rg:20261210-4-1.pdf", out["llmChecked"])


if __name__ == "__main__":
    unittest.main()
