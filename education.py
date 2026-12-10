"""Resolve explicit graduation requirements against the Android program catalog."""

from dataclasses import dataclass
import json
from pathlib import Path
import re
import unicodedata


def fold(text):
    normalized = unicodedata.normalize("NFKD", text.lower().replace("ı", "i"))
    return re.sub("[^a-z0-9]+", " ", "".join(c for c in normalized if not unicodedata.combining(c))).strip()


@dataclass(frozen=True)
class Requirement:
    level: str
    programs: tuple[str, ...] = ()

    def fields(self):
        return {"level": self.level, "programs": list(self.programs), "allPrograms": not self.programs}


GENERAL = {
    "ORTAOGRETIM": r"(?:herhangi bir )?(?:orta ?ogretim(?: lise(?: ve dengi)?)?(?: okulu| kurumundan| kurumlarinin herhangi bir alanindan)?|lise(?: ve dengi)?(?: okul(?:undan)?)?) mezun(?:u)? olmak",
    "ON_LISANS": r"(?:herhangi bir )?on ?lisans(?: programindan)? mezun(?:u)? olmak",
    "LISANS": r"(?:herhangi bir )?lisans(?: programindan)? mezun(?:u)? olmak",
}
EDUCATION_CODES = {"2001": "ORTAOGRETIM", "3001": "ON_LISANS", "4001": "LISANS"}
DEGREE = r"(?P<degree>on ?lisans|lisans)"
NAMES = r"(?P<names>[^;:]+?)"
PROGRAM = r"(?:programindan|programlarin(?:in|dan) (?:herhangi )?birinden|bolumunden|bolumlerinden (?:herhangi )?birinden)"
BRANCH = r"(?:bolumunden|bolumlerinden (?:herhangi )?birinden|bolumlerinin (?:herhangi )?birinden|alanindan|alaninda)"
EQUIVALENT = (
    r"(?: (?:veya|ya da) (?:buna|bunlara) denkligi yuksekogretim kurulu(?:nca| tarafindan)"
    r" (?:onaylanmis|kabul edilmis) yurt ici veya yurt disi programlardan)?"
)
NAMED = tuple(map(re.compile, (
    rf"{NAMES} {DEGREE} {PROGRAM}{EQUIVALENT} mezun olmak",
    rf"{NAMES} {BRANCH} {DEGREE} mezunu olmak",
    rf"{NAMES} (?:bolumu )?{DEGREE} mezunu olmak",
    rf"{DEGREE} duzeyinde egitim veren (?:(?:universitelerin|kurumlarin|fakultelerin) )?{NAMES} {PROGRAM}{EQUIVALENT} mezun olmak",
    rf"yuksekogrenim kurumlarina bagli {DEGREE} programlarindan,? {NAMES} {PROGRAM}{EQUIVALENT} mezun olmak",
    rf"{DEGREE} derecesini {NAMES} alaninda almis olmak",
    rf"{DEGREE} egitimini {NAMES} alanlarindan birinde tamamlamis olmak",
)))
SAME_FIELD_DEGREES = tuple(map(re.compile, (
    rf"lisans(?:, yuksek lisans ve doktora| ve lisansustu) (?:egitim(?:ini|lerini)|derecelerini) {NAMES} (?:bilim )?alaninda (?:tamamlamis|yapmis|almis)(?: ve docent unvanini almis)? olmak",
    rf"{NAMES} alaninda lisans(?:, yuksek lisans ve doktora| ve (?:tezli )?yuksek lisans) (?:egitimini )?(?:tamamlamis|yapmis) olmak",
)))
DEGREES_BY_FIELD = re.compile(
    rf"lisans derecesini {NAMES}, yuksek lisans derecesini [^,]+? ve doktora derecesini [^,]+? "
    r"(?:alaninda|ana bilim dallarindan|alanlarinda) almis olmak"
)
SECONDARY_AREAS = re.compile(
    rf"(?:orta ?ogretim(?: lise(?: ve dengi)?)?|meslek lisesi) kurumlarinin {NAMES} "
    r"(?:alanindan|alani ve dallarindan|alanlarinin (?:herhangi )?birinden|alani ve dallarinin (?:herhangi )?birinden) mezun olmak"
)
SECONDARY_BRANCH = re.compile(
    r"(?:orta ?ogretim(?: kurumlarinin)?|meslek liselerinin) (?P<area>.+?) alani "
    r"(?P<branch>.+?) dalindan mezun olmak"
)
PROGRAM_WITH_LEVEL_CELL = re.compile(rf"{NAMES} {PROGRAM} mezun olmak")
CLAUSE_BREAK = re.compile(r"(?im)^[ \t]*(?:[-–•]|[a-zçğıöşü][.)-]|\d+[.)-])[ \t]*|[.;](?=\s|$)")
PREFIX = re.compile(r"^(?:ogrenim sarti|mezuniyet sarti|mezuniyet|universitelerin|yuksekogretim kurumlarinin) ")
ALTERNATIVE = re.compile(" (?:veya|ya da|ile) ")


class Catalog:
    def __init__(self, filename):
        self.programs = {}
        self.areas = {}
        for row in json.loads(Path(filename).read_text(encoding="utf-8")):
            self.programs.setdefault((row["level"], fold(row["name"])), set()).add(row["key"])
            if row["level"] == "ORTAOGRETIM":
                self.areas.setdefault(fold(row["name"].split(" / ", 1)[0]), set()).add(row["key"])

    def requirement(self, text, level_hint=None):
        requirements = set()
        text = re.sub(r"(?i)\b(fakültelerin|programlarından|bölümlerinden|kurumlarının)\s*;", r"\1 ", text)
        text = re.sub(
            r"(?i)\b(mezunu?)\s+olup\s*(?:,|(?=alanında\b|ilgili\s+alanda\b|bu\s+alanda\b))",
            r"\1 olmak. ", text,
        )
        text = re.sub(r"(?i)\b(mezunu?\s+olmak)\s+ve\s+(?=bu\s+alan)", r"\1. ", text)
        for clause in CLAUSE_BREAK.split(text):
            normalized = ", ".join(fold(part) for part in clause.strip().strip(" ,;:").split(","))
            normalized = PREFIX.sub("", normalized)
            # A following condition can stay in the same cell. An alternative must stay in the clause.
            split = re.split(r"(?<=olmak), (?!(?:veya|ya da)\b)", normalized, maxsplit=1)
            if len(split) == 2:
                rest = re.sub(r"\byuksek lisans\w*", "", split[1])
                if not re.search(r"\b(?:lisans|onlisans|ortaogretim|lise|mezunu|mezuniyet)\b", rest):
                    normalized = split[0]
            rule = self._clause(normalized, level_hint)
            if rule:
                requirements.add(rule)
        if len(requirements) == 1:
            rule = requirements.pop()
            if not level_hint or level_hint == rule.level:
                return rule
        return None

    def _clause(self, clause, level_hint):
        split = DEGREES_BY_FIELD.fullmatch(clause)
        if split:
            return self._named("LISANS", split["names"])
        for pattern in SAME_FIELD_DEGREES:
            match = pattern.fullmatch(clause)
            if match:
                return self._named("LISANS", match["names"])
        if re.search(r"\b(?:yuksek lisans\w*|lisansustu\w*|doktora\w*)\b", clause):
            return None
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
                level = "LISANS" if match["degree"] == "lisans" else "ON_LISANS"
                if rule := self._named(level, match["names"]):
                    return rule
        implicit = PROGRAM_WITH_LEVEL_CELL.fullmatch(clause)
        if implicit and level_hint in ("LISANS", "ON_LISANS"):
            return self._named(level_hint, implicit["names"])
        return None

    def _named(self, level, names, area=False):
        keys = set()
        for group in names.split(","):
            name = group.strip()
            candidates = (name,) if (name in self.areas if area else (level, name) in self.programs) else ALTERNATIVE.split(name)
            for candidate in candidates:
                candidate = candidate.strip()
                keys.update(self.areas.get(candidate, ()) if area else self.programs.get((level, candidate), ()))
        return Requirement(level, tuple(sorted(keys))) if keys else None
