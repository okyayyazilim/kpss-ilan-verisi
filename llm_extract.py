"""Optional Gemini LLM fallback for complex KPSS announcements that rule-based parsers miss."""

import datetime as dt
import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

from education import LEVEL_ORDER, Requirement, extract_conditions, fold


DEFAULT_MODEL = "gemini-3.5-flash-lite"
ENDPOINT_TEMPLATE = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "kpss": {"type": "BOOLEAN"},
        "applicationEnd": {
            "type": "STRING",
            "description": "Son başvuru tarihi (YYYY-MM-DD HH:MM veya YYYY-MM-DD). Kesin değilse boş bırak.",
        },
        "roles": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "title": {"type": "STRING"},
                    "levels": {
                        "type": "ARRAY",
                        "description": "ORTAOGRETIM, ON_LISANS veya LISANS",
                        "items": {"type": "STRING"},
                    },
                    "allPrograms": {"type": "BOOLEAN"},
                    "programNames": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "facultyGroups": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "minScore": {"type": "INTEGER"},
                    "scoreTypes": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "maxAge": {"type": "INTEGER"},
                    "minBirthDate": {"type": "STRING"},
                    "minYds": {"type": "INTEGER"},
                    "gender": {"type": "STRING", "description": "E, K veya boş"},
                    "experienceYears": {"type": "INTEGER"},
                    "interview": {"type": "STRING", "description": "Mülakatlı, Mülakatsız veya boş"},
                    "evidence": {
                        "type": "STRING",
                        "description": "Mezuniyet veya başvuru şartını kanıtlayan metindeki birebir kısa Türkçe alıntı.",
                    },
                },
                "required": ["levels", "allPrograms", "programNames", "evidence"],
            },
        },
    },
    "required": ["kpss", "roles"],
}

PROMPT_TEMPLATE = """Aşağıdaki Türk kamu personeli alım ilanını incele ve sadece metinde AÇIKÇA yazan şartları çıkar.
Kurallar:
1. Tahmin yapma. Metinde geçmeyen bölüm, fakülte, puan veya son başvuru tarihi uydurma.
2. 'levels': Pozisyonun açıkça kabul ettiği düzeyler ('ORTAOGRETIM', 'ON_LISANS', 'LISANS').
3. Herhangi bir lise/önlisans/lisans mezunu başvurabiliyorsa 'allPrograms': true yap. Belirli bölümler varsa false yap ve bölüm adlarını 'programNames' dizisine resmi Türkçe adlarıyla tek tek yaz (örn. 'Bilgisayar Mühendisliği', 'İktisat', 'Hukuk'). Fakülte grubu varsa 'facultyGroups' dizisine ekle ('İİBF', 'SBF', 'Mühendislik', 'Hukuk', 'İletişim', 'İlahiyat', 'Eğitim', 'Fen-Edebiyat', 'Sağlık Bilimleri').
4. Yalnızca tezli yüksek lisans/doktora/profesör/doçent/öğretim üyesi gibi KPSS dışı akademik ilansa 'kpss': false ver ve 'roles' boş bırak.
5. Her rol için 'evidence' alanına metinden birebir kopyalanmış kısa bir cümle/ibare parçası yaz.
6. 'applicationEnd' yalnızca son başvuru tarihi metinde açıkça belli ise 'YYYY-MM-DD' veya 'YYYY-MM-DD HH:MM' biçiminde ver, yoksa ''.
7. KPSS puan türlerini ('P3', 'P93', 'P94', 'P48' gibi), taban puanı ('minScore'), yaş üst sınırını ('maxAge'), doğum tarihi alt sınırını ('minBirthDate': 'YYYY-MM-DD'), YDS taban puanını ('minYds', C=70, B=80, A=90, D=60), cinsiyeti ('E'/'K'/''), deneyim yılını ve mülakat durumunu sadece metinde geçiyorsa doldur.

İlan Başlığı: {title}
İlan Metni:
{text}"""


def _parse_end_ms(raw_end, timezone):
    if not raw_end:
        return 0
    cleaned = raw_end.strip()
    for fmt, is_end in (("%Y-%m-%d %H:%M", False), ("%Y-%m-%dT%H:%M", False), ("%Y-%m-%d", True)):
        try:
            parsed = dt.datetime.strptime(cleaned[:16], fmt)
            if not 2024 <= parsed.year <= 2030:
                return 0
            sec = 59 if (is_end or (parsed.hour == 23 and parsed.minute == 59)) else 0
            hour, minute = (23, 59) if is_end else (parsed.hour, parsed.minute)
            return int(dt.datetime(parsed.year, parsed.month, parsed.day, hour, minute, sec, tzinfo=timezone).timestamp() * 1000)
        except ValueError:
            continue
    return 0


def _evidence_grounded(evidence, folded_source):
    folded_ev = fold(evidence or "")
    if len(folded_ev) < 8:
        return False
    if folded_ev in folded_source:
        return True
    words = [w for w in folded_ev.split() if len(w) >= 3]
    if len(words) < 3:
        return False
    hits = sum(1 for w in words if w in folded_source)
    return hits / len(words) >= 0.7


def _resolve_programs(names, faculty_groups, level, catalog):
    keys = set()
    for raw in list(names or ()) + list(faculty_groups or ()):
        for part in str(raw).split("/"):
            folded = fold(part)
            if not folded:
                continue
            hit = catalog._lookup_program(level, folded, allow_faculties=True)
            if hit:
                keys.update(hit)
                continue
            cleaned_fac = re.sub(r"\b(?:fakultesi|fakulteleri|bolumu|bolumleri|programi|programlari|mezun\w*)\b", "", folded).strip()
            if cleaned_fac:
                keys.update(catalog._lookup_program(level, cleaned_fac, allow_faculties=True))
    return tuple(sorted(keys))


def verify_llm_payload(payload, source_text, title, catalog, timezone, fallback_codes=()):
    """Validate LLM JSON against the source text and official catalog before accepting any rule."""
    if not isinstance(payload, dict):
        return None
    full_source = f"{title}\n{source_text}"
    folded_source = fold(full_source)
    if not payload.get("kpss", True):
        return {"kpss": False, "applicationEnd": 0, "rows": []}

    end_ms = _parse_end_ms(payload.get("applicationEnd", ""), timezone)
    base_cond = extract_conditions(source_text, title=title, codes=fallback_codes)
    verified_rows = []
    seen_identities = set()

    for role in payload.get("roles") or ():
        if not isinstance(role, dict):
            continue
        if not _evidence_grounded(role.get("evidence", ""), folded_source):
            continue
        levels = tuple(lvl for lvl in LEVEL_ORDER if lvl in (role.get("levels") or ()))
        if not levels:
            continue
        all_programs = bool(role.get("allPrograms"))
        role_title = " ".join(str(role.get("title") or title).split())[:240] or title[:240]

        if all_programs:
            req_list = [Requirement(levels[0], (), levels)]
        else:
            req_list = []
            for lvl in levels:
                keys = _resolve_programs(role.get("programNames"), role.get("facultyGroups"), lvl, catalog)
                if keys:
                    req_list.append(Requirement(lvl, keys))
            if not req_list:
                continue

        cond = dict(base_cond)
        ms = role.get("minScore")
        if isinstance(ms, int) and 50 <= ms <= 95 and "minScore" not in cond:
            cond["minScore"] = ms
        st = [str(x).upper() for x in (role.get("scoreTypes") or ()) if re.fullmatch(r"P(?:121|94|93|[1-4]?\d)", str(x).upper()) and x != "P0"]
        if st and "scoreTypes" not in cond:
            cond["scoreTypes"] = sorted(set(st))
        ma = role.get("maxAge")
        if isinstance(ma, int) and 18 <= ma <= 55 and "maxAge" not in cond:
            cond["maxAge"] = ma
        mb = role.get("minBirthDate")
        if isinstance(mb, str) and re.fullmatch(r"(19\d{2}|20\d{2})-\d{2}-\d{2}", mb) and "minBirthDate" not in cond:
            try:
                d = dt.date.fromisoformat(mb)
                if 1960 <= d.year <= 2012:
                    cond["minBirthDate"] = d.isoformat()
            except ValueError:
                pass
        yds = role.get("minYds")
        if isinstance(yds, int) and 45 <= yds <= 95 and "minYds" not in cond:
            cond["minYds"] = yds
        gender = role.get("gender")
        if gender in ("E", "K") and "gender" not in cond:
            cond["gender"] = gender
        exp = role.get("experienceYears")
        if isinstance(exp, int) and 1 <= exp <= 15 and "experienceYears" not in cond:
            cond["experienceYears"] = exp
        intr = role.get("interview")
        if intr in ("Mülakatlı", "Mülakatsız") and "interview" not in cond:
            cond["interview"] = intr

        for req in req_list:
            key = hashlib.sha256(f"{role_title}|{req.level}|{','.join(req.programs)}".encode("utf-8")).hexdigest()[:12]
            if key in seen_identities:
                continue
            seen_identities.add(key)
            verified_rows.append((key, role_title, req, cond))

    return {"kpss": True, "applicationEnd": end_ms, "rows": verified_rows}


def _http_error_summary(err):
    try:
        raw = err.read().decode("utf-8", errors="replace")
        data = json.loads(raw)
        err_info = data.get("error") or {}
        status = err_info.get("status", "")
        msg = err_info.get("message", "") or raw
    except Exception:
        status, msg = "", str(err)
    cleaned = re.sub(r"AIza[0-9A-Za-z_-]{10,}", "***", " ".join(str(msg).split()))[:160]
    prefix = f"HTTP {err.code} {status}".strip()
    return f"{prefix}: {cleaned}" if cleaned else prefix


class LlmExtractor:
    def __init__(
        self,
        api_key=None,
        model=None,
        max_calls=None,
        already_checked=(),
        transport=None,
    ):
        self.api_key = (os.environ.get("GEMINI_API_KEY", "") if api_key is None else api_key).strip()
        self.model = (os.environ.get("GEMINI_MODEL", DEFAULT_MODEL) if model is None else model).strip() or DEFAULT_MODEL
        raw_max = os.environ.get("GEMINI_MAX_CALLS", "12") if max_calls is None else str(max_calls)
        try:
            self.max_calls = max(0, int(raw_max))
        except ValueError:
            self.max_calls = 12
        self.checked = set(already_checked)
        self.in_flight = set()
        self.calls = 0
        self.successes = 0
        self.disabled_reason = None
        self.last_error = None
        self.lock = threading.Lock()
        self._transport = transport or self._post_gemini

    @property
    def enabled(self):
        return bool(self.api_key) and self.max_calls > 0 and self.disabled_reason is None

    def _post_gemini(self, prompt_text):
        url = ENDPOINT_TEMPLATE.format(model=self.model)
        body = json.dumps({
            "contents": [{"parts": [{"text": prompt_text}]}],
            "generationConfig": {
                "temperature": 0.1,
                "maxOutputTokens": 2048,
                "thinkingConfig": {"thinkingLevel": "MINIMAL", "includeThoughts": False},
                "responseMimeType": "application/json",
                "responseSchema": RESPONSE_SCHEMA,
            },
        }).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": self.api_key,
            },
        )
        with urllib.request.urlopen(req, timeout=50) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        candidates = raw.get("candidates") or ()
        if not candidates:
            return None
        parts = candidates[0].get("content", {}).get("parts") or ()
        text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I | re.S).strip()
        return json.loads(text) if text else None

    def extract_job(self, root_id, title, source_text, catalog, timezone, fallback_codes=()):
        if not source_text or len(source_text.strip()) < 40:
            return None
        with self.lock:
            if not self.enabled or root_id in self.checked or root_id in self.in_flight or self.calls >= self.max_calls:
                return None
            self.in_flight.add(root_id)
            self.calls += 1

        prompt = PROMPT_TEMPLATE.format(title=title[:240], text=source_text[:18000])
        try:
            for attempt in range(2):
                try:
                    raw_payload = self._transport(prompt)
                    verified = verify_llm_payload(raw_payload, source_text, title, catalog, timezone, fallback_codes)
                    if verified is not None:
                        with self.lock:
                            self.checked.add(root_id)
                            self.successes += 1
                    else:
                        with self.lock:
                            self.last_error = "empty_response"
                    return verified
                except urllib.error.HTTPError as err:
                    summary = _http_error_summary(err)
                    if err.code in (400, 401, 403, 404):
                        with self.lock:
                            self.disabled_reason = summary
                            self.last_error = summary
                        return None
                    if err.code == 429 and attempt == 0:
                        time.sleep(2.0)
                        continue
                    with self.lock:
                        self.last_error = summary
                    return None
                except Exception as err:
                    with self.lock:
                        self.last_error = f"{type(err).__name__}: {str(err)[:120]}"
                    return None
        finally:
            with self.lock:
                self.in_flight.discard(root_id)
        return None
