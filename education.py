"""Resolve graduation requirements against the Android program catalog."""

from dataclasses import dataclass
import datetime as dt
import json
from pathlib import Path
import re
import unicodedata


LEVEL_ORDER = ("ORTAOGRETIM", "ON_LISANS", "LISANS")


def fold(text):
    normalized = unicodedata.normalize("NFKD", text.lower().replace("ı", "i"))
    return re.sub("[^a-z0-9]+", " ", "".join(c for c in normalized if not unicodedata.combining(c))).strip()


@dataclass(frozen=True)
class Requirement:
    level: str
    programs: tuple[str, ...] = ()
    levels: tuple[str, ...] = ()

    def __post_init__(self):
        if not self.levels:
            object.__setattr__(self, "levels", (self.level,))
        else:
            ordered = tuple(lvl for lvl in LEVEL_ORDER if lvl in self.levels)
            object.__setattr__(self, "levels", ordered or (self.level,))
            object.__setattr__(self, "level", self.levels[0])

    def fields(self):
        return {
            "level": self.level,
            "levels": list(self.levels),
            "programs": list(self.programs),
            "allPrograms": not self.programs,
        }


GENERAL_MULTI = (
    (
        ("ORTAOGRETIM", "ON_LISANS", "LISANS"),
        re.compile(
            r"(?:en az )?(?:orta ?ogretim(?: lise(?: ve dengi)?)?|lise(?: ve dengi)?) "
            r"(?:veya|ya da) (?:ust ogrenim|lisans).*"
            r"|en az (?:orta ?ogretim(?: lise(?: ve dengi)?)?|lise(?: ve dengi)?) (?:kurumlarindan )?mezun(?:u)? olmak"
            r"|(?:orta ?ogretim|lise)[ ,]+on ?lisans (?:veya|ya da) lisans(?: programlarindan)? mezun(?:u)? olmak"
        ),
    ),
    (
        ("ORTAOGRETIM", "ON_LISANS"),
        re.compile(
            r"(?:herhangi bir )?(?:orta ?ogretim(?: lise(?: ve dengi)?)?|lise(?: ve dengi)?) "
            r"(?:kurumlarindan )?(?:veya|ya da) (?:yuksekokullarin )?on ?lisans(?: programlarindan| bolumlerinden)? mezun(?:u)? olmak"
        ),
    ),
    (
        ("ON_LISANS", "LISANS"),
        re.compile(
            r"(?:herhangi bir )?on ?lisans (?:veya|ya da) lisans(?: programlarindan| bolumlerinden)? mezun(?:u)? olmak"
            r"|en az on ?lisans (?:programlarindan )?mezun(?:u)? olmak"
        ),
    ),
)

GENERAL = {
    "ORTAOGRETIM": (
        r"(?:herhangi bir )?(?:orta ?ogretim(?: lise(?: ve dengi)?)?"
        r"(?: okulu| kurumundan| kurumlarinin(?: herhangi bir alanindan)?)?|lise(?: ve dengi)?(?: okul(?:undan)?)?)"
        r" mezun(?:u)? olmak"
    ),
    "ON_LISANS": (
        r"(?:(?:herhangi bir )?(?:yuksekogretim kurumlarinin )?on ?lisans(?: programindan| programlarindan| bolumunden| bolumlerinden)?|"
        r"(?:iki|2) yillik yuksekokul) mezun(?:u)? olmak"
    ),
    "LISANS": (
        r"(?:(?:herhangi bir )?(?:yurt ici veya yurt disindaki )?(?:universitelerin |yuksekogretim kurumlarinin )?"
        r"(?:(?:en az )?(?:dort|4) yillik )?lisans(?: duzeyinde egitim veren)?(?: programindan| programlarindan| bolumunden| bolumlerinden| fakultelerden| yuksekokullardan)?|"
        r"yurt ici veya yurt disindaki universitelerin lisans duzeyinde egitim veren bolumlerinden) mezun(?:u)? olmak"
    ),
}
EDUCATION_CODES = {"2001": "ORTAOGRETIM", "3001": "ON_LISANS", "4001": "LISANS"}
DEGREE = r"(?P<degree>on ?lisans|lisans)"
NAMES = r"(?P<names>[^;:]+?)"
PROGRAM = (
    r"(?:programindan|programlarin(?:in|dan)(?: (?:herhangi )?birinden)?|"
    r"bolumunden|bolumlerinden(?: (?:herhangi )?birinden)?|bolumleri(?:nin)?(?: (?:herhangi )?birinden)?)"
)
BRANCH = r"(?:bolumunden|bolumlerinden (?:herhangi )?birinden|bolumlerinin (?:herhangi )?birinden|alanindan|alaninda)"
EQUIVALENT = (
    r"(?: (?:(?:veya|ya da|ile|ve) )?(?:buna|bunlara) denkligi .*?"
    r"(?:programlardan|yuksek ?ogretim kurumlarindan|ogretim kurumlarindan|egitim kurumlarindan|fakultelerden|ogrenim kurumlarindan|okullardan)(?: birini)?)?"
)
NAMED = tuple(map(re.compile, (
    rf"(?:fakultelerin (?:(?:en az )?(?:dort|4) yillik )?)?{NAMES} {DEGREE} {PROGRAM}{EQUIVALENT} (?:mezun(?:u)? olmak|bitirmis olmak)",
    rf"(?:(?:en az )?(?:dort|4) yillik (?:egitim veren )?)?fakultelerin (?:(?:dort|4) yillik )?{NAMES} {PROGRAM}{EQUIVALENT} (?:mezun(?:u)? olmak|bitirmis olmak)",
    rf"{NAMES} {BRANCH} {DEGREE} mezunu? olmak",
    rf"{NAMES} (?:bolumu )?{DEGREE} mezunu? olmak",
    rf"{DEGREE} duzeyinde egitim veren (?:(?:universitelerin|kurumlarin|fakultelerin) )?{NAMES} {PROGRAM}{EQUIVALENT} mezun(?:u)? olmak",
    rf"yuksekogrenim kurumlarina bagli {DEGREE} programlarindan,? {NAMES} {PROGRAM}{EQUIVALENT} mezun(?:u)? olmak",
    rf"{DEGREE} derecesini {NAMES} alaninda almis olmak",
    rf"{DEGREE} egitimini {NAMES} alanlarindan birinde tamamlamis olmak",
    rf"(?:en az )?(?:dort|4) yillik (?:lisans )?(?:egitim(?:i)? veren )?(?:(?:ilgili )?fakultelerin )?{NAMES} {PROGRAM}{EQUIVALENT} (?:mezun(?:u)? olmak|bitirmis olmak)",
)))
PROSE_EQUIV_BRANCH = re.compile(
    rf"{NAMES} {PROGRAM} (?:(?:veya|ya da|ile|ve) )?(?:buna|bunlara) denkligi .*?"
    r"(?:programlardan|yuksek ?ogretim kurumlarindan|ogretim kurumlarindan|egitim kurumlarindan|fakultelerden|ogrenim kurumlarindan|okullardan)(?: birini)? "
    r"(?:mezun(?:u)? olmak|bitirmis olmak)"
)
SAME_FIELD_DEGREES = tuple(map(re.compile, (
    rf"lisans(?:, yuksek lisans ve doktora| ve lisansustu) (?:egitim(?:ini|lerini)|derecelerini) {NAMES} (?:bilim )?alaninda (?:tamamlamis|yapmis|almis)(?: ve docent unvanini almis)? olmak",
    rf"{NAMES} alaninda lisans(?:, yuksek lisans ve doktora| ve (?:tezli )?yuksek lisans) (?:egitimini )?(?:tamamlamis|yapmis) olmak",
)))
DEGREES_BY_FIELD = re.compile(
    rf"lisans derecesini {NAMES}, yuksek lisans derecesini [^,]+? ve doktora derecesini [^,]+? "
    r"(?:alaninda|ana bilim dallarindan|alanlarinda) almis olmak"
)
SECONDARY_AREAS = re.compile(
    rf"(?:orta ?ogretim(?: lise(?: ve dengi)?)?|meslek lisesi|meslek liselerinin) (?:kurumlarinin )?{NAMES} "
    r"(?:alanindan|alani ve dallarindan|alanlarinin(?: (?:herhangi )?birinden)?|alani ve dallarinin(?: (?:herhangi )?birinden)?)"
    r"(?: birinden)? mezun(?:u)? olmak"
)
SECONDARY_BRANCH = re.compile(
    r"(?:orta ?ogretim(?: kurumlarinin)?|meslek liselerinin) (?P<area>.+?) alani "
    r"(?P<branch>.+?) dalindan mezun(?:u)? olmak"
)
FACULTY_LIST = re.compile(
    rf"(?:(?:en az )?(?:dort|4) yillik (?:lisans )?(?:egitimi veren )?(?:yuksek ?ogretim kurumlarinin )?)?"
    rf"{NAMES} fakulte(?:si|lerinden|leri)(?: ile(?: en az (?:dort|4) yil(?:lik)? egitim veren(?: ve)?)?)?{EQUIVALENT} "
    rf"(?:(?:(?:en az )?(?:dort|4) yil(?:lik)? )?"
    rf"(?:(?:egitim|ogrenim) veren )?(?:fakultelerden|kurumlardan|yuksek ?ogretim kurumlarindan|ogrenim kurumlarindan)"
    rf"(?: birini)? )?(?:mezun(?:u)? olmak|bitirmis olmak)"
)
PROGRAM_WITH_LEVEL_CELL = re.compile(rf"{NAMES} {PROGRAM} mezun(?:u)? olmak")
CLAUSE_BREAK = re.compile(
    r"(?im)^[ \t]*(?:[-–•*]+|[a-zçğıöşü][.)-]|\d+(?:\.\d+)*[.)-])[ \t]*|[.;](?=\s|$)|"
    r"\r?\n(?=[ \t]*(?:[A-ZÇĞİÖŞÜ]{2,}(?:[ \t]+[A-ZÇĞİÖŞÜ]{2,}){0,3})[ \t]*:)"
)
PREFIX = re.compile(
    r"^(?:(?:[a-z] bendinde belirtilenler disinda kalan )?(?:ogrenim sarti|mezuniyet sarti|mezuniyet|egitim sarti|ogrenim|"
    r"(?:universitelerin|yuksekogretim kurumlarinin|yuksek ogretim kurumlarinin|"
    r"turkiye de yerlesik yuksekogretim kurumlarinin)"
    r"(?: (?:(?:en az )?(?:dort|4) yillik )?(?:lisans )?(?:egitimi veren )?(?:ilgili )?fakultelerinin)?|"
    r"(?:en az (?:dort|4) yillik (?:lisans )?(?:egitimi veren )?)?(?:ilgili )?fakultelerin(?:in)?)|"
    r"[a-z] bendinde belirtilenler disinda kalan) "
)
KPSS_PREFIX = re.compile(
    r"^.+? (?:puan(?:i|ina) (?:bulunmak|sahip olmak)|almis olmak) ve (?:yuksek ?ogretim kurumlarinin |universitelerin )?"
)
ALTERNATIVE = re.compile(r" (?:veya|ya da|ile|ve) ")
SEGMENT_NOISE = re.compile(
    r"\b(?:bolumleri|bolumu|programlari|programi|ana ?bilim dali|anabilim dali|"
    r"veya dengi|ya da dengi|ilgili bolumleri|vb|benzeri)\b"
)
SYNONYM_ALIASES = {
    "grafik tasarim": ("grafik tasarim", "grafik tasarimi", "grafik"),
    "grafik tasarimi": ("grafik tasarimi", "grafik tasarim", "grafik"),
    "muhasebe": ("muhasebe", "muhasebe ve finansal yonetim"),
    "ekonomi": ("ekonomi", "iktisat"),
    "iktisat": ("iktisat", "ekonomi"),
    "radyo ve televizyon": ("radyo ve televizyon", "radyo sinema ve televizyon", "radyo tv ve sinema"),
    "radyo televizyon": ("radyo ve televizyon", "radyo sinema ve televizyon", "radyo tv ve sinema"),
    "harita muhendisligi": ("harita muhendisligi", "jeodezi ve fotogrametri muhendisligi", "jeodezi ve haritacilik muhendisligi"),
    "geomatik muhendisligi": ("geomatik muhendisligi", "jeodezi ve fotogrametri muhendisligi", "harita muhendisligi"),
    "sosyal hizmet": ("sosyal hizmet", "sosyal hizmetler"),
    "makine": ("makine", "makine muhendisligi"),
    "elektrik": ("elektrik", "elektrik muhendisligi"),
    "elektronik": ("elektronik", "elektronik muhendisligi"),
    "bilgisayar": ("bilgisayar", "bilgisayar muhendisligi"),
}


class Catalog:
    def __init__(self, filename):
        self.programs = {}
        self.areas = {}
        self.branches = {}
        rows = json.loads(Path(filename).read_text(encoding="utf-8"))
        for row in rows:
            level, key, name = row["level"], row["key"], row["name"]
            self.programs.setdefault((level, fold(name)), set()).add(key)
            if level == "ORTAOGRETIM":
                area, _, branch = name.partition(" / ")
                self.areas.setdefault(fold(area), set()).add(key)
                if branch:
                    self.branches.setdefault(fold(branch), set()).add(key)
            else:
                for variant in name.split("/"):
                    folded = fold(variant)
                    if folded:
                        self.programs.setdefault((level, folded), set()).add(key)
                    stripped = fold(re.sub(r"\([^)]*\)", "", variant))
                    if stripped:
                        self.programs.setdefault((level, stripped), set()).add(key)
        self.faculties = self._build_faculties(rows)

    def _build_faculties(self, rows):
        lisans_names = {fold(r["name"]): r["key"] for r in rows if r["level"] == "LISANS"}
        engineering = {r["key"] for r in rows if r["level"] == "LISANS" and "muhendislig" in fold(r["name"])}
        education = {
            r["key"] for r in rows
            if r["level"] == "LISANS" and ("ogretmenlig" in fold(r["name"]) or "psikolojik danismanlik" in fold(r["name"]))
        }
        iibf_names = (
            "iktisat", "ekonomi", "isletme", "isletmecilik", "maliye", "kamu yonetimi",
            "siyaset bilimi", "siyaset bilimi ve kamu yonetimi", "siyaset bilimi ve uluslararasi iliskiler",
            "uluslararasi iliskiler", "calisma ekonomisi ve endustri iliskileri", "ekonometri",
            "bankacilik", "bankacilik ve finans", "bankacilik ve sigortacilik",
            "avrupa birligi iliskileri", "yonetim bilisim sistemleri", "muhasebe",
            "muhasebe ve finansal yonetim", "uluslararasi ticaret", "uluslararasi ticaret ve finansman",
            "uluslararasi ticaret ve isletmecilik", "ekonomi ve finans", "maliye muhasebe",
        )
        iibf = set()
        for name in iibf_names:
            iibf.update(self.programs.get(("LISANS", name), ()))

        iletisim_names = (
            "iletisim", "gazetecilik", "halkla iliskiler", "halkla iliskiler ve tanitim",
            "halkla iliskiler ve reklamcilik", "radyo sinema ve televizyon", "radyo tv ve sinema",
            "radyo televizyon sinema", "reklamcilik", "reklamcilik ve halkla iliskiler",
            "sinema ve televizyon", "sinema tv", "medya ve iletisim sistemleri",
            "iletisim tasarimi", "iletisim tasarimi ve yeni medya", "gorsel iletisim tasarimi",
            "televizyon gazeteciligi",
        )
        iletisim = set()
        for name in iletisim_names:
            iletisim.update(self.programs.get(("LISANS", name), ()))

        health_names = (
            "hemsirelik", "ebelik", "beslenme ve diyetetik", "fizik tedavi ve rehabilitasyon",
            "saglik idaresi", "saglik yonetimi", "saglik kurumlari isletmeciligi",
            "saglik kurumlari yoneticiligi", "sosyal hizmetler", "cocuk gelisimi",
        )
        health = set()
        for name in health_names:
            health.update(self.programs.get(("LISANS", name), ()))

        hukuk = set(self.programs.get(("LISANS", "hukuk"), ()))
        ilahiyat = set(self.programs.get(("LISANS", "ilahiyat"), ()))
        ilahiyat.update(self.programs.get(("LISANS", "ilkogretim din kulturu ve ahlak bilgisi ogretmenligi"), ()))

        science_letters = set()
        for name in ("matematik", "fizik", "kimya", "biyoloji", "istatistik", "tarih", "cografya", "sosyoloji", "psikoloji", "turk dili ve edebiyati", "felsefe", "arkeoloji"):
            science_letters.update(self.programs.get(("LISANS", name), ()))

        return {
            "hukuk": hukuk,
            "siyasal": iibf,
            "siyasal bilgiler": iibf,
            "iktisat": iibf,
            "isletme": iibf,
            "idari bilimler": iibf,
            "iktisadi ve idari bilimler": iibf,
            "iibf": iibf,
            "sbf": iibf,
            "muhendislik": engineering,
            "muhendislik ve mimarlik": engineering | set(self.programs.get(("LISANS", "mimarlik"), ())),
            "iletisim": iletisim,
            "egitim": education,
            "egitim bilimleri": education,
            "saglik bilimleri": health,
            "ilahiyat": ilahiyat,
            "fen edebiyat": science_letters,
            "fen": {k for name, k in lisans_names.items() if name in ("matematik", "fizik", "kimya", "biyoloji", "istatistik")},
        }

    def requirement(self, text, level_hint=None):
        rules = self.requirements(text, level_hint)
        if not rules:
            return None
        if len(rules) == 1:
            return rules[0]
        if all(not r.programs for r in rules):
            levels = tuple(lvl for lvl in LEVEL_ORDER if any(lvl in r.levels for r in rules))
            return Requirement(levels[0], (), levels)
        if level_hint:
            for rule in rules:
                if level_hint in rule.levels:
                    return rule
        return None

    def requirements(self, text, level_hint=None):
        text = text.replace("\u00a0", " ")
        text = re.sub(
            r"(?im)(?<=,)[ \t]*\r?\n[ \t]*|\r?\n[ \t]*(?=(?:ön ?lisans|lisans|program(?:ından|larının)|bölüm(?:ünden|lerinin|lerinden)|mezun(?:u)?\s+olmak)\b)",
            " ",
            text,
        )
        text = re.sub(r"(?i)\b(fakültelerin|programlarından|bölümlerinden|kurumlarının)\s*;", r"\1 ", text)
        text = re.sub(
            r"(?i)\b(mezunu?)\s+olup\s*(?:,|(?=alanında\b|ilgili\s+alanda\b|bu\s+alanda\b))",
            r"\1 olmak. ", text,
        )
        text = re.sub(r"(?i)\b(mezunu?\s+olmak)\s+ve\s+(?=bu\s+alan)", r"\1. ", text)
        text = re.sub(
            r"(?im)\b(?:aşağıda\s+belirtilen|tablo[^.\n]*belirtilen)\s+bölümlerden[^:\n]*:\s*",
            "", text,
        )

        # Merge rules per level so multi-clause texts (e.g. b) and c)) combine instead of canceling out.
        specific_by_level = {}
        general_levels = set()

        for clause in CLAUSE_BREAK.split(text):
            normalized = ", ".join(fold(part) for part in clause.strip().strip(" ,;:").split(","))
            normalized = PREFIX.sub("", normalized)
            normalized = KPSS_PREFIX.sub("", normalized)
            split = re.split(r"(?<=olmak), (?!(?:veya|ya da)\b)", normalized, maxsplit=1)
            if len(split) == 2:
                rest = re.sub(r"\byuksek lisans\w*", "", split[1])
                if not re.search(r"\b(?:lisans|onlisans|on lisans|ortaogretim|lise|mezunu|mezuniyet)\b", rest):
                    normalized = split[0]
            rule = self._clause(normalized, level_hint)
            if not rule:
                continue
            if not rule.programs:
                general_levels.update(rule.levels)
            else:
                specific_by_level.setdefault(rule.level, set()).update(rule.programs)

        results = []
        if general_levels:
            ordered = tuple(lvl for lvl in LEVEL_ORDER if lvl in general_levels)
            results.append(Requirement(ordered[0], (), ordered))
        for level in LEVEL_ORDER:
            if level in general_levels:
                continue
            keys = specific_by_level.get(level)
            if keys:
                results.append(Requirement(level, tuple(sorted(keys))))
        if level_hint and any(level_hint in r.levels for r in results):
            results = [r for r in results if level_hint in r.levels]
        return results

    def document_requirements(self, text):
        """Extract graduation requirements from prose notices that lack position tables."""
        joined = re.sub(
            r"(?<=[,;a-zçğıöşüA-ZÇĞİÖŞÜ0-9)])\s*\n+\s*(?!\s*(?:[-–•*]|[a-zçğıöşü]\s*[.)-]|[0-9]{1,2}\s*[.)-]))",
            " ",
            text,
        )
        return self.requirements(joined)

    def _clause(self, clause, level_hint):
        if not clause:
            return None
        if re.search(r"\b(?:yuksek lisans\w*|lisansustu\w*|doktora\w*)\b", clause):
            split = DEGREES_BY_FIELD.fullmatch(clause)
            if split:
                return self._named("LISANS", split["names"])
            for pattern in SAME_FIELD_DEGREES:
                match = pattern.fullmatch(clause)
                if match:
                    return self._named("LISANS", match["names"])
            return None

        for levels, pattern in GENERAL_MULTI:
            if pattern.fullmatch(clause):
                return Requirement(levels[0], (), levels)

        for level, pattern in GENERAL.items():
            if re.fullmatch(pattern, clause):
                return Requirement(level)

        codes = re.fullmatch(r"(?:osym )?nitelik kod(?:u|lari) (\d{4})", clause)
        if codes and codes[1] in EDUCATION_CODES:
            return Requirement(EDUCATION_CODES[codes[1]])

        area = SECONDARY_AREAS.fullmatch(clause)
        if area:
            return self._named("ORTAOGRETIM", area["names"], area=True)
        branch = SECONDARY_BRANCH.fullmatch(clause)
        if branch:
            return self._named("ORTAOGRETIM", f"{branch['area']} {branch['branch']}")

        for pattern in NAMED:
            match = pattern.fullmatch(clause)
            if match:
                degree = match.groupdict().get("degree")
                level = "ON_LISANS" if degree and "on" in degree else "LISANS"
                if rule := self._named(level, match["names"], allow_faculties=True):
                    return rule

        faculty = FACULTY_LIST.fullmatch(clause)
        if faculty:
            if rule := self._faculties_only(faculty["names"]):
                return rule

        implicit = PROGRAM_WITH_LEVEL_CELL.fullmatch(clause)
        if implicit and level_hint in ("LISANS", "ON_LISANS"):
            return self._named(level_hint, implicit["names"], allow_faculties=True)

        equiv_prose = PROSE_EQUIV_BRANCH.fullmatch(clause)
        if equiv_prose:
            lvl = level_hint if level_hint in ("LISANS", "ON_LISANS") else "LISANS"
            if rule := self._named(lvl, equiv_prose["names"], allow_faculties=True):
                return rule

        # Bare program list inside a "Bölüm" table column when level_hint is known.
        if level_hint in ("LISANS", "ON_LISANS") and len(clause) <= 1200:
            if not re.search(r"\b(?:olmak|bulunmak|sart|belge|deneyim|tecrube|yas|puan|kpss|sinav)\b", clause):
                return self._named(level_hint, clause, allow_faculties=True)
        return None

    def _faculties_only(self, names):
        keys = set()
        for raw in re.split(r"[,]| (?:veya|ya da|ile|ve) ", names):
            name = re.sub(r"\bfakulte(?:si|leri|lerinden)?\b", "", raw).strip()
            if name in self.faculties:
                keys.update(self.faculties[name])
        return Requirement("LISANS", tuple(sorted(keys))) if keys else None

    def _lookup_program(self, level, candidate, area=False, allow_faculties=False):
        if area:
            return self.areas.get(candidate, set())
        direct = self.programs.get((level, candidate), set())
        if direct:
            return direct
        cleaned = SEGMENT_NOISE.sub("", candidate).strip()
        cleaned = re.sub(r"\s+", " ", cleaned)
        if cleaned:
            if hit := self.programs.get((level, cleaned)):
                return hit
            if level == "LISANS" and cleaned in SYNONYM_ALIASES:
                out = set()
                for alias in SYNONYM_ALIASES[cleaned]:
                    out.update(self.programs.get((level, alias), set()))
                if out:
                    return out
        if allow_faculties and level == "LISANS":
            fac = re.sub(r"\bfakulte(?:si|leri|lerinden)?\b", "", cleaned or candidate).strip()
            if fac in self.faculties:
                return self.faculties[fac]
            if fac == "muhendislik" or "muhendislik" in fac and "haric" not in fac:
                return self.faculties["muhendislik"]
        return set()

    def _named(self, level, names, area=False, allow_faculties=False):
        keys = set()
        raw_groups = [g.strip() for g in names.split(",") if g.strip()]
        i = 0
        while i < len(raw_groups):
            # Re-join comma-split official program names like "Radyo, Sinema ve Televizyon".
            merged = False
            for span in (3, 2):
                if i + span <= len(raw_groups):
                    combined = " ".join(raw_groups[i:i + span])
                    hit = self._lookup_program(level, combined, area=area, allow_faculties=allow_faculties)
                    if hit:
                        keys.update(hit)
                        i += span
                        merged = True
                        break
            if merged:
                continue

            name = raw_groups[i]
            i += 1
            hit = self._lookup_program(level, name, area=area, allow_faculties=allow_faculties)
            if hit:
                keys.update(hit)
                continue
            parts = [p.strip() for p in ALTERNATIVE.split(name) if p.strip()]
            j = 0
            while j < len(parts):
                matched_alt = False
                for span in (3, 2):
                    if j + span <= len(parts):
                        joined = " ve ".join(parts[j:j + span])
                        hit = self._lookup_program(level, joined, area=area, allow_faculties=allow_faculties)
                        if hit:
                            keys.update(hit)
                            j += span
                            matched_alt = True
                            break
                if matched_alt:
                    continue
                keys.update(self._lookup_program(level, parts[j], area=area, allow_faculties=allow_faculties))
                j += 1
        return Requirement(level, tuple(sorted(keys))) if keys else None


def extract_conditions(text, title="", codes=(), doc_text=""):
    """Extract structured eligibility criteria (score, age, YDS, gender, experience, interview, badges)."""
    primary = (text or "").replace("\u00a0", " ")
    secondary = (doc_text or "").replace("\u00a0", " ")
    folded_primary = fold(f"{title} {primary}")
    folded_all = fold(f"{title} {primary} {secondary[:4500]}")

    out = {}
    code_set = {str(c).strip() for c in (codes or ()) if c}

    score_src = primary if re.search(r"\b(?:kpss|puan)\b", folded_primary) else f"{primary} {secondary[:4500]}"
    folded_score = fold(score_src)
    types = []
    for m in re.finditer(r"(?<![a-z0-9])(?:kpss\s*)?\(?p\s*(121|94|93|[1-4]?\d)\)?(?![a-z0-9])", folded_score):
        num = int(m.group(1))
        if num == 0:
            continue
        code = f"P{num}"
        if code not in types and re.search(r"\b(?:kpss|puan|taban)\b", folded_score[max(0, m.start() - 40):m.end() + 40]):
            types.append(code)
    if types:
        out["scoreTypes"] = sorted(types)

    def _find_kpss_scores(src_folded):
        found = []
        for pat in (
            r"(?:kpss[^\n.;]{0,95}?(?:en az|asgari)|kpss\s*taban\s*puan\w*|taban\s*puan\w*)\s*:?\s*(\d{2})\b",
            r"(?:en az|asgari)\s*(\d{2})(?:\s*\([^)]+\))?\s*kpss\s*puan",
            r"kpss[^\n.;]{0,70}?\b(\d{2})\s*ve\s*(?:uzeri|ustu)\s*puan",
        ):
            for m in re.finditer(pat, src_folded):
                val = int(m.group(1))
                if 50 <= val <= 95:
                    found.append(val)
        return found

    min_scores = _find_kpss_scores(fold(primary))
    if not min_scores and secondary:
        sec_scores = _find_kpss_scores(fold(secondary[:4500]))
        if len(set(sec_scores)) == 1:
            min_scores = sec_scores
    if min_scores:
        out["minScore"] = min(min_scores)

    ages = []
    for m in re.finditer(
        r"\b(\d{2})\s+(?:(?:[a-z]+\s+){1,2})?yas(?:ini|indan)\s*(?:doldurmamis|gun almamis|bitirmemis|asmamis)"
        r"|\byas\s*siniri\s*:?\s*(\d{2})\b",
        folded_all,
    ):
        val = int(m.group(1) or m.group(2))
        if 18 <= val <= 55:
            ages.append(val)
    if ages:
        out["maxAge"] = min(ages)

    raw_all = f"{primary}\n{secondary[:4500]}"
    births = []
    for m in re.finditer(
        r"(\d{1,2})\s*[./]\s*(\d{1,2})\s*[./]\s*(19\d{2}|20\d{2})\s*(?:tarihi\s+ve\s+sonra|ve\s+(?:daha\s+)?sonra\s*(?:do[gğ]an|do[gğ]umlu)|ve\s+[uü]st)",
        raw_all,
        re.I,
    ):
        try:
            y, mo, d = int(m.group(3)), int(m.group(2)), int(m.group(1))
            if 1960 <= y <= 2012:
                births.append(dt.date(y, mo, d).isoformat())
        except ValueError:
            continue
    if births:
        out["minBirthDate"] = max(births)

    yds_scores = []
    if not re.search(r"\byds\s+sarti\s+(?:aranma|bulunma)", folded_all):
        grade_map = {"a": 90, "b": 80, "c": 70, "d": 60, "e": 50}
        for m in re.finditer(
            r"(?:yds|e\s*yds|yabanci dil)[^\n.;]{0,90}?(?:en az|asgari|taban)\s*(\d{2})\b",
            folded_all,
        ):
            val = int(m.group(1))
            if 45 <= val <= 95:
                yds_scores.append(val)
        if not yds_scores:
            for m in re.finditer(
                r"(?:yds|e\s*yds|yabanci dil)[^\n.;]{0,95}?(?:en az|asgari)\s*([abcde])\s*(?:duzey\w*|seviye\w*)",
                folded_all,
            ):
                yds_scores.append(grade_map[m.group(1)])
    if yds_scores:
        out["minYds"] = min(yds_scores)

    gender = ""
    gm = re.search(
        r"cinsiyet(?:i)?\s*[: ]+\s*(kadin|bayan|erkek)\b|\b(?:yalnizca|sadece)\s+(kadin|bayan|erkek)\s+aday",
        fold(f"{primary} {secondary[:1500]}"),
    )
    if gm:
        tok = gm.group(1) or gm.group(2)
        gender = "K" if tok in ("kadin", "bayan") else "E"
    elif "1101" in code_set and "1103" not in code_set:
        gender = "E"
    elif "1103" in code_set and "1101" not in code_set:
        gender = "K"
    if gender:
        out["gender"] = gender

    exps = []
    for m in re.finditer(
        r"\b(?:en az|asgari)\s+(\d{1,2})\s+(?:(?:[a-z]+\s+){1,2})?yil\s*(?:mesleki\s+)?(?:tecrube|deneyim|hizmet\s+suresi|fiilen\s+calis)",
        folded_all,
    ):
        val = int(m.group(1))
        if 1 <= val <= 15:
            exps.append(val)
    if exps:
        out["experienceYears"] = min(exps)

    if re.search(
        r"\b(?:mulakat|sozlu(?: sinav)?|yazili ve sozlu)(?:\s+ve\s+(?:mulakat|uygulamali sinav))?\s+yapilma(?:ksizin|dan)\b|"
        r"\bmulakatsiz\b|\bsadece kpss puan(?:i|ina)?\s*(?:ustunlugune|siralamasina)\s+gore\b",
        folded_all,
    ):
        out["interview"] = "Mülakatsız"
    elif re.search(r"\b(?:sozlu sinav\w*|mulakat\w*|yarisma sinavi|uygulamali sinav\w*)\b", folded_all):
        out["interview"] = "Mülakatlı"

    tags = []
    if ({"6506", "6510", "6512", "6514", "6516"} & code_set) or re.search(
        r"\b(?:en az\s+)?[bcde]\s+sinifi\s+(?:surucu belgesi|ehliyet)|\bsurucu belgesine sahip\b",
        folded_all,
    ):
        tags.append("ehliyet")
    if "6225" in code_set or re.search(
        r"\bmeb onayli bilgisay\w*|\bbilgisayar isletmen(?:i|ligi)\s+sertifika",
        folded_all,
    ):
        tags.append("sertifika_pc")
    if re.search(r"\bozel guvenlik\s+(?:gorevlisi\s+)?kimlik kart", folded_all):
        tags.append("guvenlik_karti")
    if re.search(r"\bikamet\s+(?:ediyor olmak|etmek|sarti)\b", folded_all):
        tags.append("ikamet")
    if re.search(
        r"\borgun\s+(?:ogretim|egitim).{0,90}?(?:kayit\w*|kaydi|mezun).{0,35}?(?:olmamak|bulunmamak|basvuru yapamaz)",
        folded_all,
    ):
        tags.append("orgun_kisit")
    if re.search(r"\baskerlik hizmetini\s+(?:fiilen\s+)?yapmis olmak\b", folded_all):
        tags.append("askerlik")
    if tags:
        out["reqTags"] = sorted(tags)
    return out
