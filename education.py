"""Resolve explicit graduation requirements against the Android program catalog."""

from dataclasses import dataclass
import json
from pathlib import Path
import re
import unicodedata


def fold(text):
    normalized = unicodedata.normalize("NFD", text.lower().replace("ı", "i"))
    return re.sub("[^a-z0-9]+", " ", "".join(c for c in normalized if not unicodedata.combining(c))).strip()


@dataclass(frozen=True)
class Requirement:
    level: str
    programs: tuple[str, ...] = ()

    def fields(self):
        return {"level": self.level, "programs": list(self.programs), "allPrograms": not self.programs}


GENERAL = {
    "ORTAOGRETIM": r"(?:herhangi bir )?ortaogretim(?: lise(?: ve dengi)?)?(?: kurumundan| kurumlarinin herhangi bir alanindan)? mezun(?:u)? olmak",
    "ON_LISANS": r"(?:herhangi bir )?on ?lisans(?: programindan)? mezun(?:u)? olmak",
    "LISANS": r"(?:herhangi bir )?lisans(?: programindan)? mezun(?:u)? olmak",
}
EDUCATION_CODES = {"2001": "ORTAOGRETIM", "3001": "ON_LISANS", "4001": "LISANS"}
DEGREE = r"(?P<degree>on ?lisans|lisans)"
NAMES = r"(?P<names>[^;:]+?)"
PROGRAM = r"(?:programindan|programlarinin (?:herhangi )?birinden|bolumunden|bolumlerinden (?:herhangi )?birinden)"
EQUIVALENT = (
    r"(?: (?:veya|ya da) (?:buna|bunlara) denkligi yuksekogretim kurulu(?:nca| tarafindan)"
    r" (?:onaylanmis|kabul edilmis) yurt ici veya yurt disi programlardan)?"
)
NAMED = tuple(map(re.compile, (
    rf"{NAMES} {DEGREE} {PROGRAM}{EQUIVALENT} mezun olmak",
    rf"{NAMES} (?:bolumu )?{DEGREE} mezunu olmak",
    rf"{NAMES} (?:bolumunden|bolumlerinden (?:herhangi )?birinden|bolumlerinin (?:herhangi )?birinden) {DEGREE} mezunu olmak",
    rf"{DEGREE} duzeyinde egitim veren (?:universitelerin |kurumlarin )?{NAMES} {PROGRAM}{EQUIVALENT} mezun olmak",
    rf"yuksekogrenim kurumlarina bagli {DEGREE} programlarindan, {NAMES} {PROGRAM}{EQUIVALENT} mezun olmak",
)))
CLAUSE_BREAK = re.compile(r"(?m)^[ \t]*(?:[-–•]|[a-zçğıöşü][.)-]|\d+[.)])[ \t]*|[.;](?=\s|$)")
PREFIX = re.compile(r"^(?:ogrenim sarti|mezuniyet sarti|mezuniyet|universitelerin|yuksekogretim kurumlarinin) ")
ALTERNATIVE = re.compile(" (?:veya|ya da|ile) ")


class Catalog:
    def __init__(self, filename):
        self.programs = {}
        for row in json.loads(Path(filename).read_text(encoding="utf-8")):
            self.programs.setdefault((row["level"], fold(row["name"])), set()).add(row["key"])

    def requirement(self, text):
        requirements = set()
        for clause in CLAUSE_BREAK.split(text):
            normalized = ", ".join(fold(part) for part in clause.strip().strip(" ,;:").split(","))
            normalized = PREFIX.sub("", normalized)
            # A following condition can stay in the same cell. An alternative must stay in the clause.
            normalized = re.split(r", (?=(?:kpss|en az|adaylarin|b sinifi)\b)", normalized, maxsplit=1)[0]
            rule = self._clause(normalized)
            if rule:
                requirements.add(rule)
        return requirements.pop() if len(requirements) == 1 else None

    def _clause(self, clause):
        if re.search(r"\b(?:yuksek lisans|lisansustu|doktora)\b", clause):
            return None
        for level, pattern in GENERAL.items():
            if re.fullmatch(pattern, clause):
                return Requirement(level)
        codes = re.fullmatch(r"(?:osym )?nitelik kod(?:u|lari) (\d{4})", clause)
        if codes and codes[1] in EDUCATION_CODES:
            return Requirement(EDUCATION_CODES[codes[1]])

        for pattern in NAMED:
            match = pattern.fullmatch(clause)
            if not match:
                continue
            level = "LISANS" if match["degree"] == "lisans" else "ON_LISANS"
            keys = set()
            for group in match["names"].split(","):
                name = group.strip()
                exact = self.programs.get((level, name))
                if exact:
                    keys.update(exact)
                else:
                    for alternative in ALTERNATIVE.split(name):
                        keys.update(self.programs.get((level, alternative.strip()), ()))
            if keys:
                return Requirement(level, tuple(sorted(keys)))
        return None
