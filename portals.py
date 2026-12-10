"""Collect and enrich additional official KPSS recruitment portals for the supplemental feed."""

import concurrent.futures
import datetime as dt
import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
from urllib.parse import quote, urljoin, urlsplit

from education import Requirement, extract_conditions, fold
from gazette_pdf import Document, application_times, is_kpss_notice, verified_positions


SBB = "SBB Kamu İlan"
SBB_URL = "https://kamuilan.sbb.gov.tr/"
KARIYER = "Kariyer Kapısı"
KARIYER_LIST_URL = "https://api.kariyerkapisi.gov.tr/api/ilan/GetIseAlimPage"
KARIYER_ROLES_URL = "https://api.kariyerkapisi.gov.tr/api/altilan/GetAltIlanInfoByIlanIdPublic"
KARIYER_QUERY = '{"krM_ID":0,"searchText":"","il":"0","ilanTuru":"0"}'
ISKUR = "İŞKUR · Kurum dışı kamu işçisi"
ISKUR_URL = "https://www.iskur.gov.tr/ilanlar/kurumdisi-kamu-isci-alim-ilanlari/"
OSYM = "ÖSYM"
OSYM_URL = "https://osym.gov.tr/SinavGrubu/Index/3"
EKPSS = "ÖSYM · EKPSS"
EKPSS_URL = "https://osym.gov.tr/SinavGrubu/Index/4"
SELCUK = "Selçuk Üniversitesi"
SELCUK_URL = "https://selcuk.edu.tr/birim/tumicerikler/5358/1"

TURKISH_MONTHS = {
    "ocak": 1, "subat": 2, "mart": 3, "nisan": 4, "mayis": 5, "haziran": 6,
    "temmuz": 7, "agustos": 8, "eylul": 9, "ekim": 10, "kasim": 11, "aralik": 12,
}
OFFICIAL_HOSTS = (".gov.tr", ".edu.tr")


def _curl_bin():
    return str(Path(os.environ["SystemRoot"]) / "System32" / "curl.exe") if os.name == "nt" else "curl"


def fetch_url(address, maximum=8_000_000, method="GET", body=None, headers=None, cookie_jar=None, referer=None):
    cmd = [
        _curl_bin(), "--fail", "--silent", "--show-error", "--location",
        "--proto", "=https", "--http1.1",
        "--connect-timeout", "20", "--max-time", "45", "--retry", "2", "--retry-max-time", "65",
        "--max-filesize", str(maximum),
        "--user-agent", "KPSSSayaci (Kamu Ilanlari)",
    ]
    if cookie_jar:
        cmd.extend(["-c", str(cookie_jar), "-b", str(cookie_jar)])
    if referer:
        cmd.extend(["-e", referer])
    if method != "GET":
        cmd.extend(["-X", method])
    for key, value in (headers or {}).items():
        cmd.extend(["-H", f"{key}: {value}"])
    if body is not None:
        cmd.extend(["--data-raw", body])
    cmd.append(address)
    result = subprocess.run(cmd, capture_output=True, timeout=80, check=False)
    if result.returncode != 0:
        raise ValueError(result.stderr.decode(errors="replace").strip()[:240])
    if not 0 < len(result.stdout) <= maximum:
        raise ValueError("Yanıt boş veya boyut sınırını aşıyor")
    return result.stdout


def is_official_url(address):
    try:
        parsed = urlsplit(address)
        host = (parsed.hostname or "").lower()
        return parsed.scheme == "https" and any(host.endswith(suffix) for suffix in OFFICIAL_HOSTS)
    except ValueError:
        return False


def stable_id(*parts):
    payload = "|".join(str(p).strip().lower() for p in parts).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:12]


def _milliseconds(day, hour=23, minute=59, second=59, timezone=None):
    return int(dt.datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=timezone).timestamp() * 1000)


def _strip_tags(fragment):
    text = re.sub(r"(?i)<(?:br|/p|/div|/li|/tr|/h\d)\b[^>]*>", "\n", fragment)
    text = re.sub(r"<[^>]+>", " ", text)
    import html as html_mod
    return html_mod.unescape(text)


def _parse_turkish_day_month(text, today):
    parts = fold(text).split()
    if len(parts) < 2 or not parts[0].isdigit() or parts[1] not in TURKISH_MONTHS:
        return None
    day_num, month_num = int(parts[0]), TURKISH_MONTHS[parts[1]]
    year = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else today.year
    try:
        candidate = dt.date(year, month_num, day_num)
    except ValueError:
        return None
    if len(parts) < 3 and (candidate - today).days > 180:
        try:
            return dt.date(year - 1, month_num, day_num)
        except ValueError:
            return None
    return candidate


def _parse_sbb_range(range_text, published_day, today):
    m = re.search(r"\(\s*(\d{1,2}\s+[A-Za-zÇĞİÖŞÜçğıöşü]+)\s*[-–—]\s*(\d{1,2}\s+[A-Za-zÇĞİÖŞÜçğıöşü]+)\s*\)", range_text)
    if not m:
        return 0, 0
    tz = dt.timezone(dt.timedelta(hours=3))
    start_d = _parse_turkish_day_month(m.group(1), published_day)
    end_d = _parse_turkish_day_month(m.group(2), published_day)
    if not start_d or not end_d:
        return 0, 0
    # Handle year wrap (e.g. published Dec, range 4 Ocak - 8 Ocak).
    if start_d < published_day - dt.timedelta(days=45):
        try:
            start_d = dt.date(start_d.year + 1, start_d.month, start_d.day)
        except ValueError:
            pass
    if end_d < start_d:
        try:
            end_d = dt.date(end_d.year + 1, end_d.month, end_d.day)
        except ValueError:
            return 0, 0
    return _milliseconds(start_d, 0, 0, 0, tz), _milliseconds(end_d, 23, 59, 59, tz)


def _apply_llm_rows(llm, root_id, base_job, text, catalog, timezone, published_day=None):
    if llm is None:
        return None
    res = llm.extract_job(root_id, base_job["title"], text, catalog, timezone)
    if not res:
        return None
    updated_base = dict(base_job)
    updated_base["kpss"] = res["kpss"]
    if res["applicationEnd"] and not updated_base.get("applicationEnd"):
        end_ms = res["applicationEnd"]
        start_ms = updated_base.get("applicationStart") or (
            int(dt.datetime(published_day.year, published_day.month, published_day.day, 0, 0, 0, tzinfo=timezone).timestamp() * 1000)
            if published_day else 0
        )
        updated_base["applicationStart"] = start_ms
        updated_base["applicationEnd"] = end_ms
        if not updated_base.get("deadline"):
            updated_base["deadline"] = end_ms
    if not res["rows"]:
        return [updated_base]
    out = []
    use_single = len(res["rows"]) == 1
    for key, rtitle, req, cond in res["rows"]:
        suffix = "" if use_single else f":{key}"
        out.append(updated_base | req.fields() | cond | {
            "id": f"{root_id}{suffix}",
            "title": rtitle[:240],
            "educationPage": 1,
            "educationMethod": "llm",
            "kpss": res["kpss"],
        })
    return out


def _enrich_pdf_bytes(raw_bytes, base_job, catalog, ocr, timezone, published_day=None, llm=None):
    document = Document(raw_bytes)
    document.read_images(ocr, document.images)
    text = "\n".join(document.text(i) for i in range(len(document.pages)))
    kpss = is_kpss_notice(base_job["title"], text)
    if re.search(r"\b(?:duzeltilmistir|duzeltme ilani|ilan duzeltmesi|ilan iptali)\b", fold(text)):
        return [base_job | {"kpss": kpss}]
    positions = document.positions(ocr)
    rows = list(verified_positions(positions, catalog))
    start, end = application_times(text, timezone, published_day)
    if start and end:
        base_job = base_job | {"applicationStart": start, "applicationEnd": end}
    if rows:
        use_parent = len(positions) == len(rows) == 1 and rows[0][1].method == "table"
        enriched = []
        for key, position, requirement in rows:
            pos_title = " ".join(position.title.split())[:240] or base_job["title"]
            pos_cond = extract_conditions(
                position.conditions,
                title=pos_title,
                doc_text=text,
            )
            row = base_job | requirement.fields() | pos_cond | {
                "id": base_job["id"] if use_parent else f"{base_job['id']}:{key}",
                "title": pos_title,
                "educationPage": position.page,
                "educationMethod": position.method,
                "kpss": kpss,
            }
            enriched.append(row)
        return enriched
    doc_cond = extract_conditions(text, title=base_job["title"])
    if kpss:
        doc_reqs = catalog.document_requirements(text)
        if doc_reqs:
            out = []
            for req in doc_reqs:
                suffix = "" if len(doc_reqs) == 1 else f":{req.level.lower()}"
                out.append(base_job | req.fields() | doc_cond | {
                    "id": f"{base_job['id']}{suffix}",
                    "educationPage": 1,
                    "educationMethod": "prose",
                    "kpss": True,
                })
            return out
        llm_rows = _apply_llm_rows(llm, base_job["id"], base_job | doc_cond, text, catalog, timezone, published_day)
        if llm_rows:
            return llm_rows
    return [base_job | doc_cond | {"kpss": kpss}]


def collect_sbb(today, timezone, catalog, ocr, cache, llm=None):
    with tempfile.TemporaryDirectory(prefix="sbb-cookies-") as tmp:
        jar = Path(tmp) / "cookies.txt"
        raw = fetch_url(SBB_URL, maximum=3_000_000, cookie_jar=jar).decode("utf-8", errors="replace")
        nav2 = re.search(r"<ul[^>]+id=['\"]nav2['\"][^>]*>(.*?)</ul>", raw, re.S | re.I)
        if not nav2:
            raise ValueError("SBB ilan listesi bulunamadı")
        jobs = []
        for li in re.finditer(r"<li>(.*?)</li>", nav2.group(1), re.S | re.I):
            block = li.group(1)
            time_m = re.search(r"<time[^>]*>(.*?)</time>", block, re.S | re.I)
            group_date = _strip_tags(time_m.group(1)) if time_m else ""
            published = _parse_turkish_day_month(group_date, today) or today
            for link_m in re.finditer(r"<a\b[^>]*href=['\"]([^'\"]+)['\"][^>]*>(.*?)</a>", block, re.S | re.I):
                href = link_m.group(1)
                inner = link_m.group(2)
                p1_m = re.search(r"class=['\"]alt_p1['\"][^>]*>(.*?)</p>", inner, re.S | re.I)
                p2_m = re.search(r"class=['\"]alt_p2['\"][^>]*>(.*?)</p>", inner, re.S | re.I)
                if not p2_m:
                    continue
                institution = " ".join(_strip_tags(p1_m.group(1)).split()) if p1_m else ""
                p2_raw = p2_m.group(1)
                em_m = re.search(r"<em[^>]*>(.*?)</em>", p2_raw, re.S | re.I)
                range_text = " ".join(_strip_tags(em_m.group(1)).split()) if em_m else ""
                name = " ".join(_strip_tags(re.sub(r"<em[^>]*>.*?</em>", " ", p2_raw, flags=re.S | re.I)).split())
                folded_name = fold(name)
                if re.search(r"\b(sonuc\w*|yedek|degerlendirme|iptal|itiraz)\b", folded_name):
                    continue
                if re.search(r"\b(?:ogretim uyesi|ogretim elemani|ogretim gorevlisi|arastirma gorevlisi|profesor|docent|isci)\b", folded_name):
                    continue
                url = urljoin(SBB_URL, href)
                if not is_official_url(url):
                    continue
                sid = f"sbb:{stable_id(institution, name, published.isoformat(), range_text)}"
                start, end = _parse_sbb_range(range_text, published, today)
                now_ms = int(dt.datetime.now(timezone).timestamp() * 1000)
                if end and end < now_ms:
                    continue
                if sid in cache and (
                    llm is None or not llm.enabled or sid in llm.checked
                    or any(r.get("allPrograms") or r.get("programs") or not r.get("kpss", True) for r in cache[sid])
                ):
                    # Refresh URL so the Android app receives the current session link if opened.
                    for cached_row in cache[sid]:
                        jobs.append(cached_row | {"url": url})
                    continue
                base = {
                    "id": sid,
                    "source": SBB,
                    "title": f"{name} {range_text}".strip()[:240],
                    "url": url,
                    "day": published.isoformat(),
                    "deadline": end,
                    "level": "",
                    "allPrograms": False,
                    "institution": institution[:180],
                    "kpss": True,
                }
                if start and end:
                    base["applicationStart"] = start
                    base["applicationEnd"] = end
                try:
                    data = fetch_url(url, maximum=18_000_000, cookie_jar=jar, referer=SBB_URL)
                    if data.startswith(b"%PDF-"):
                        enriched = _enrich_pdf_bytes(data, base, catalog, ocr, timezone, published, llm=llm)
                        for r in enriched:
                            if not r.get("applicationEnd") and end:
                                r["applicationStart"] = start
                                r["applicationEnd"] = end
                                r["deadline"] = end
                        jobs.extend(enriched)
                    else:
                        text = _strip_tags(data.decode("utf-8", errors="replace"))
                        reqs = catalog.document_requirements(text)
                        if reqs:
                            for req in reqs:
                                suffix = "" if len(reqs) == 1 else f":{req.level.lower()}"
                                jobs.append(base | req.fields() | {"id": f"{sid}{suffix}"})
                        else:
                            llm_rows = _apply_llm_rows(llm, sid, base, text, catalog, timezone, published)
                            jobs.extend(llm_rows if llm_rows else [base])
                except Exception:
                    jobs.append(base)
        return jobs, True


def _kariyer_title_programs(title, catalog, body_text=""):
    # Handle titles like "İstatistik Lisans Programı", "Tarım... / Ziraat Mühendisliği Lisans Programı",
    # and "KTU.YRD.5- İktisat, İşletme bölümü mezunları".
    cleaned = re.sub(r"^[A-ZÇĞİÖŞÜ0-9.]+\s*[-–:]\s*", "", title).strip()
    m_prog = re.fullmatch(r"(.+?)\s+(ön\s*lisans|lisans)\s+program(?:ı|i|ları|lari)(?:\s*\([^)]*\))?", cleaned, re.I)
    if m_prog:
        return catalog.requirements(f"{m_prog.group(1)} {m_prog.group(2)} programından mezun olmak")
    m_branch = re.fullmatch(r"(.+?)\s+bölüm(?:ü|leri)\s+mezun(?:u|ları)?", cleaned, re.I)
    if m_branch:
        folded_body = fold(body_text)
        if "on lisans" in folded_body or "onlisans" in folded_body:
            deg = "ön lisans" if "lisans" not in re.sub(r"on ?lisans", "", folded_body) else None
        elif "lisans" in folded_body or "4 yillik" in folded_body or "dort yillik" in folded_body or not body_text.strip():
            deg = "lisans"
        else:
            deg = None
        if deg:
            return catalog.requirements(f"{m_branch.group(1)} {deg} bölümünden mezun olmak")
    return catalog.requirements(cleaned) or catalog.requirements(f"{cleaned} mezun olmak")


def collect_kariyer(now_dt, timezone, catalog, ocr, cache=None, llm=None):
    cache = cache or {}
    now_ms = int(now_dt.timestamp() * 1000)
    raw = fetch_url(
        KARIYER_LIST_URL,
        maximum=3_000_000,
        method="POST",
        body=KARIYER_QUERY,
        headers={"Content-Type": "application/json"},
    ).decode("utf-8", errors="replace")
    rows = json.loads(raw).get("searchIlan", [])
    base_jobs = []
    for row in rows:
        if fold(row.get("sonDurumu", "")) != "aktif":
            continue
        if "yurt disi egitim" in fold(row.get("ilanTuru", "")):
            continue
        bit = row.get("bitTarih", "")[:19]
        try:
            end_dt = dt.datetime.strptime(bit, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone)
        except ValueError:
            continue
        end_ms = int(end_dt.timestamp() * 1000)
        if end_ms < now_ms:
            continue
        guid = row.get("guid", "").lower()
        if not re.fullmatch(r"[0-9a-f-]{36}", guid, re.I):
            continue
        day = row.get("onayDate", "")[:10] or now_dt.date().isoformat()
        url = f"https://kariyerkapisi.gov.tr/IlanDetay?i={guid}" if row.get("ilanTipi") == 1 else row.get("basvuruLinki", "")
        if not is_official_url(url):
            url = "https://kariyerkapisi.gov.tr/isealim"
        base_jobs.append({
            "id": f"kariyer:{guid}",
            "source": KARIYER,
            "title": " ".join(row.get("ilanBaslik", "").split())[:240],
            "url": url,
            "day": day,
            "deadline": end_ms,
            "applicationStart": now_ms,
            "applicationEnd": end_ms,
            "level": "",
            "allPrograms": False,
            "institution": (row.get("kurumAdi") or "")[:180],
            "guid": guid,
            "ilanTipi": row.get("ilanTipi"),
        })

    pdf_cache = {}
    pdf_lock = threading.Lock()
    out = []

    def fetch_role(job):
        if job["ilanTipi"] != 1:
            return [{k: v for k, v in job.items() if k not in ("guid", "ilanTipi")}]
        payload = fetch_url(
            KARIYER_ROLES_URL,
            maximum=4_000_000,
            method="POST",
            body=json.dumps({"ilanGuid": job["guid"]}),
            headers={"Content-Type": "application/json"},
        ).decode("utf-8", errors="replace")
        sub_rows = json.loads(payload)
        roles = []
        clean_base = {k: v for k, v in job.items() if k not in ("guid", "ilanTipi")}
        for idx, sub in enumerate(sub_rows):
            title = " ".join((sub.get("ilanBaslik") or "").split())
            if not title:
                continue
            metin_raw = sub.get("ilanMetni") or ""
            pdf_urls = re.findall(r"\[url=(https://kariyerkapisi\.gov\.tr/[^\]]+\.pdf)\]", metin_raw, re.I)
            metin = _strip_tags(re.sub(r"\[/?(?:url|justify|size|b|i|u|center|list|color)(?:=[^\]\r\n]+)?\]", "", metin_raw, flags=re.I))
            kpss = is_kpss_notice(title + " " + job["title"], metin)
            reqs = catalog.requirements(metin) or catalog.document_requirements(metin)
            if not reqs:
                reqs = _kariyer_title_programs(title, catalog, metin)
            if not reqs and pdf_urls:
                for purl in pdf_urls[:2]:
                    if not is_official_url(purl):
                        continue
                    try:
                        with pdf_lock:
                            cached_pdf = pdf_cache.get(purl)
                        if cached_pdf is None:
                            pdata = fetch_url(purl, maximum=12_000_000)
                            if pdata.startswith(b"%PDF-"):
                                doc = Document(pdata)
                                doc.read_images(ocr, doc.images)
                                cached_pdf = (doc.positions(ocr), "\n".join(doc.text(i) for i in range(len(doc.pages))))
                            else:
                                cached_pdf = ([], "")
                            with pdf_lock:
                                pdf_cache[purl] = cached_pdf
                        ppos, ptxt = cached_pdf
                        pver = list(verified_positions(ppos, catalog))
                        if pver:
                            reqs = [r for _, _, r in pver]
                        else:
                            reqs = catalog.document_requirements(ptxt)
                        if reqs:
                            break
                    except Exception:
                        pass
            rkey = stable_id(title, sub.get("unvan") or "", str(idx), metin[:100])
            role_id = f"{job['id']}:{rkey}"
            _, role_end = application_times(metin, timezone)
            deadline = min(role_end, job["deadline"]) if role_end and role_end > now_ms else job["deadline"]
            role_cond = extract_conditions(metin, title=title)
            if not reqs:
                cached_llm = cache.get(role_id)
                if cached_llm:
                    for cr in cached_llm:
                        roles.append(clean_base | cr | {"deadline": deadline, "applicationEnd": deadline, "url": job["url"]})
                    continue
                llm_rows = _apply_llm_rows(llm, role_id, clean_base | role_cond | {"title": title[:240], "kpss": kpss}, metin, catalog, timezone) if kpss else None
                if llm_rows:
                    for lr in llm_rows:
                        roles.append(lr | {"deadline": deadline, "applicationEnd": deadline})
                else:
                    roles.append(clean_base | role_cond | {
                        "id": role_id,
                        "title": title[:240],
                        "deadline": deadline,
                        "applicationEnd": deadline,
                        "kpss": kpss,
                    })
            else:
                # Merge per level when table PDF returned multiple rows, or keep distinct levels.
                by_lvl = {}
                general_lvls = set()
                for req in reqs:
                    if not req.programs:
                        general_lvls.update(req.levels)
                    else:
                        by_lvl.setdefault(req.level, set()).update(req.programs)
                merged_reqs = []
                if general_lvls:
                    lvls = tuple(l for l in ("ORTAOGRETIM", "ON_LISANS", "LISANS") if l in general_lvls)
                    merged_reqs.append(Requirement(lvls[0], (), lvls))
                for lvl, keys in by_lvl.items():
                    if lvl not in general_lvls:
                        merged_reqs.append(Requirement(lvl, tuple(sorted(keys))))
                for req in merged_reqs:
                    suffix = "" if len(merged_reqs) == 1 else f"-{req.level.lower()}"
                    roles.append(clean_base | req.fields() | role_cond | {
                        "id": f"{job['id']}:{rkey}{suffix}",
                        "title": title[:240],
                        "deadline": deadline,
                        "applicationEnd": deadline,
                        "kpss": kpss,
                    })
        return roles or [clean_base | {"kpss": is_kpss_notice(job["title"], "")}]

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        for res in pool.map(fetch_role, base_jobs):
            out.extend(res)
    return out, True


def collect_iskur(today, timezone, catalog, ocr, cache, llm=None):
    raw = fetch_url(ISKUR_URL, maximum=3_000_000).decode("utf-8", errors="replace")
    regions = re.findall(
        r"<g\b[^>]*id=['\"]([^'\"]+)['\"][^>]*data-plakakodu=['\"](\d+)['\"][^>]*data-iladi=['\"]([^'\"]+)['\"][^>]*data-count=['\"](\d+)['\"]",
        raw, re.I,
    )
    if not regions:
        # Handle arbitrary attribute order on SVG <g> tags.
        regions = []
        for g_tag in re.findall(r"<g\b[^>]*data-plakakodu=[^>]*>", raw, re.I):
            cnt = re.search(r"data-count=['\"](\d+)['\"]", g_tag, re.I)
            if not cnt or int(cnt.group(1)) <= 0:
                continue
            gid = re.search(r"\bid=['\"]([^'\"]+)['\"]", g_tag, re.I)
            city = re.search(r"data-iladi=['\"]([^'\"]+)['\"]", g_tag, re.I)
            if gid and city:
                regions.append((gid.group(1), "", city.group(1), cnt.group(1)))
    else:
        regions = [r for r in regions if int(r[3]) > 0]

    now_ms = int(dt.datetime.now(timezone).timestamp() * 1000)
    jobs = []

    def fetch_city(region):
        gid, _, city, _ = region
        city_url = f"{ISKUR_URL}?idId={quote(gid)}&il={quote(city)}"
        page = fetch_url(city_url, maximum=3_000_000).decode("utf-8", errors="replace")
        city_jobs = []
        for row_m in re.finditer(r"<tr\b[^>]*class=['\"][^'\"]*clickable-row[^'\"]*['\"][^>]*>(.*?)</tr>", page, re.S | re.I):
            tds = re.findall(r"<td\b[^>]*>(.*?)</td>", row_m.group(1), re.S | re.I)
            if len(tds) < 2:
                continue
            date_text = " ".join(_strip_tags(tds[0]).split())
            dm = re.search(r"(\d{1,2})[./](\d{1,2})[./](20\d{2})\s+(\d{1,2}):(\d{2})", date_text)
            if not dm:
                continue
            try:
                end_dt = dt.datetime(int(dm[3]), int(dm[2]), int(dm[1]), int(dm[4]), int(dm[5]), 59, tzinfo=timezone)
            except ValueError:
                continue
            end_ms = int(end_dt.timestamp() * 1000)
            if end_ms < now_ms:
                continue
            title = " ".join(_strip_tags(tds[1]).split())[:240]
            link_m = re.search(r"<a\b[^>]*class=['\"][^'\"]*file-link-tag[^'\"]*['\"][^>]*href=['\"]([^'\"]+)['\"]", row_m.group(1), re.I)
            attachment = urljoin(city_url, link_m.group(1)) if link_m else ""
            address = attachment if is_official_url(attachment) else city_url
            jid = f"iskur:{stable_id(city, title, attachment, end_dt.date().isoformat())}"
            if jid in cache and (
                llm is None or not llm.enabled or jid in llm.checked
                or any(r.get("allPrograms") or r.get("programs") or not r.get("kpss", True) for r in cache[jid])
            ):
                city_jobs.extend(cache[jid])
                continue
            base = {
                "id": jid,
                "source": ISKUR,
                "title": title,
                "url": address,
                "day": today.isoformat(),
                "deadline": end_ms,
                "applicationStart": now_ms,
                "applicationEnd": end_ms,
                "level": "",
                "allPrograms": False,
                "city": city,
                "kpss": is_kpss_notice(title, title),
            }
            if attachment and is_official_url(attachment):
                try:
                    pdata = fetch_url(attachment, maximum=12_000_000)
                    if pdata.startswith(b"%PDF-"):
                        enriched = _enrich_pdf_bytes(pdata, base, catalog, ocr, timezone, today, llm=llm)
                        for r in enriched:
                            r["deadline"] = end_ms
                            r["applicationEnd"] = end_ms
                        city_jobs.extend(enriched)
                        continue
                except Exception:
                    pass
            city_jobs.append(base)
        return city_jobs

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        for res in pool.map(fetch_city, regions):
            jobs.extend(res)
    return jobs, True


def _osym_qualifications(pdf_bytes, level, programs_catalog):
    import io
    import pdfplumber
    edu_initial = {"ORTAOGRETIM": "2", "ON_LISANS": "3", "LISANS": "4"}[level]
    by_area = {}
    for row in programs_catalog:
        if row["level"] == level:
            by_area.setdefault(row["key"].split(":")[0], set()).add(row["key"])
    mapping = {}
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            words = page.extract_words(x_tolerance=1.5, y_tolerance=2.0)
            rows = []
            for w in sorted(words, key=lambda x: (x["top"], x["x0"])):
                if rows and abs(rows[-1][0]["top"] - w["top"]) <= 2.2:
                    rows[-1].append(w)
                else:
                    rows.append([w])
            for line in rows:
                line.sort(key=lambda x: x["x0"])
                if not line or line[0]["x0"] >= page.width * 0.12 or not re.fullmatch(rf"{edu_initial}\d{{3}}", line[0]["text"]):
                    continue
                code = line[0]["text"]
                right = [w["text"] for w in line if w["x0"] >= page.width * 0.45]
                if level == "ORTAOGRETIM":
                    if not right:
                        continue
                    area = right[0]
                    branch = right[1] if len(right) > 1 else None
                    if branch == "*":
                        mapping.setdefault(code, set()).update(by_area.get(area, ()))
                    elif branch and f"{area}:{branch}" in by_area.get(area, ()):
                        mapping.setdefault(code, set()).add(f"{area}:{branch}")
                else:
                    for token in right:
                        if token in by_area:
                            mapping.setdefault(code, set()).update(by_area[token])
    return mapping


def _osym_positions(pdf_bytes, qual_map, level, period, day_str, end_ms, now_ms, guide_url):
    import io
    import pdfplumber
    edu_code = {"ORTAOGRETIM": "2001", "ON_LISANS": "3001", "LISANS": "4001"}[level]
    out = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            words = page.extract_words(x_tolerance=1.5, y_tolerance=2.0)
            nit = next((w["x0"] - 5 for w in words if w["text"].lower() == "nit1"), None)
            if nit is None:
                continue
            rows = []
            for w in sorted(words, key=lambda x: (x["top"], x["x0"])):
                if rows and abs(rows[-1][0]["top"] - w["top"]) <= 2.2:
                    rows[-1].append(w)
                else:
                    rows.append([w])
            for line in rows:
                line.sort(key=lambda x: x["x0"])
                if not line or line[0]["x0"] >= page.width * 0.09 or not re.fullmatch(r"[123]\d{8}", line[0]["text"]):
                    continue
                pos_code = line[0]["text"]
                quals = {w["text"] for w in line if w["x0"] >= nit and re.fullmatch(r"\d{4}", w["text"])}
                if not quals:
                    continue
                summary = " ".join(w["text"] for w in line[2:] if w["x0"] < nit)[:180]
                prog_keys = sorted({k for q in quals for k in qual_map.get(q, ())})
                all_progs = edu_code in quals
                if not all_progs and not prog_keys:
                    continue
                osym_cond = extract_conditions("", codes=quals)
                out.append({
                    "id": f"osym:{period}:{pos_code}",
                    "source": OSYM,
                    "title": f"Merkezi yerleştirme · {pos_code}",
                    "url": guide_url,
                    "day": day_str,
                    "deadline": end_ms,
                    "applicationStart": now_ms,
                    "applicationEnd": end_ms,
                    "level": level,
                    "levels": [level],
                    "allPrograms": all_progs,
                    "programs": prog_keys,
                    "codes": sorted(quals),
                    "institution": summary,
                    "kpss": True,
                    "interview": "Mülakatsız",
                } | osym_cond)
    return out


def collect_osym_guides(today, timezone, catalog_path):
    """Parse active ÖSYM KPSS and EKPSS placement tables on the server without mobile limits."""
    programs_catalog = json.loads(Path(catalog_path).read_text(encoding="utf-8"))
    jobs = []
    for source_name, index_url in ((OSYM, OSYM_URL), (EKPSS, EKPSS_URL)):
        try:
            html = fetch_url(index_url, maximum=2_500_000).decode("utf-8", errors="replace")
        except Exception:
            continue
        anchors = re.findall(r"<a\b[^>]*class=['\"][^'\"]*duyuru-list-item[^'\"]*['\"][^>]*href=['\"]([^'\"]+)['\"][^>]*>(.*?)</a>", html, re.S | re.I)
        postings = []
        apps = []
        for href, raw_text in anchors:
            text = " ".join(_strip_tags(raw_text).split())
            folded = fold(text)
            period_m = re.search(r"(?:KPSS|EKPSS)[ -]*(20\d{2}/\d+)", text, re.I)
            if not period_m:
                continue
            period = period_m.group(1)
            full_url = urljoin(index_url, href)
            if ("yerlestirme yapmak icin" in folded or "ekpss" in folded) and "tercih kilavuzu ve tablolar" in folded:
                postings.append((period, text, full_url))
            elif "adaylardan tercih alinmasi" in folded or "tercihlerin alinmasi" in folded:
                apps.append((period, full_url))
        now_ms = int(dt.datetime.now(timezone).timestamp() * 1000)
        for period, text, guide_url in postings[:4]:
            app_url = next((u for p, u in apps if p == period), None)
            if not app_url:
                continue
            try:
                app_html = fetch_url(app_url, maximum=2_000_000).decode("utf-8", errors="replace")
                app_txt = " ".join(_strip_tags(app_html).split())
                end_m = re.search(r"(\d{1,2}\s+[A-Za-zÇĞİÖŞÜçğıöşü]+\s+20\d{2})\s+tarihinde\s+saat\s+(\d{1,2}[:.]\d{2})[^ ]*\s+sona\s+erecektir", app_txt, re.I)
                if not end_m:
                    continue
                end_d = _parse_turkish_day_month(end_m.group(1), today)
                if not end_d:
                    continue
                h, m = re.split(r"[:.]", end_m.group(2))
                end_ms = _milliseconds(end_d, int(h), int(m), 59, timezone)
                if end_ms < now_ms:
                    continue
                guide_html = fetch_url(guide_url, maximum=2_000_000).decode("utf-8", errors="replace")
                links = [(urljoin(guide_url, u), fold(_strip_tags(t))) for u, t in re.findall(r"<a\b[^>]*href=['\"]([^'\"]+)['\"][^>]*>(.*?)</a>", guide_html, re.S | re.I)]
                parsed_any_table = False
                if source_name == OSYM:
                    level_meta = (
                        (1, "ORTAOGRETIM", "ortaogretim mezunlari icin nitelik kodlari"),
                        (2, "ON_LISANS", "on lisans mezunlari icin nitelik kodlari"),
                        (3, "LISANS", "lisans mezunlari icin nitelik kodlari"),
                    )
                    for idx, level, qual_label in level_meta:
                        t_url = next((u for u, t in links if t.startswith(f"tablo {idx} ") and is_official_url(u)), None)
                        q_url = next((u for u, t in links if t == qual_label and is_official_url(u)), None)
                        if not t_url or not q_url:
                            continue
                        try:
                            q_bytes = fetch_url(q_url, maximum=24_000_000)
                            t_bytes = fetch_url(t_url, maximum=24_000_000)
                            q_map = _osym_qualifications(q_bytes, level, programs_catalog)
                            pos_rows = _osym_positions(t_bytes, q_map, level, period, today.isoformat(), end_ms, now_ms, guide_url)
                            if pos_rows:
                                jobs.extend(pos_rows)
                                parsed_any_table = True
                        except Exception:
                            pass
                if not parsed_any_table:
                    prefix = "ekpss" if source_name == EKPSS else "osym"
                    jobs.append({
                        "id": f"{prefix}:{period}:notice",
                        "source": source_name,
                        "title": f"{source_name} {period} · Merkezi yerleştirme",
                        "url": guide_url,
                        "day": today.isoformat(),
                        "deadline": end_ms,
                        "applicationStart": now_ms,
                        "applicationEnd": end_ms,
                        "level": "ORTAOGRETIM",
                        "levels": ["ORTAOGRETIM", "ON_LISANS", "LISANS"],
                        "allPrograms": True,
                        "programs": [],
                        "kpss": True,
                    })
            except Exception:
                continue
    return jobs


NOTICE_SOURCES = (
    ("Adalet Bakanlığı", "https://pgm.adalet.gov.tr/Home/TumHaberler/1", r"href=['\"](/Home/SayfaDetay/[^'\"]+)['\"][^>]*>(.*?)</a>"),
    ("Sağlık Bakanlığı", "https://yhgm.saglik.gov.tr/TR-10084/duyurular.html", r"<tr[^>]+data-id=[^>]*>.*?<a\b[^>]*href=['\"](/TR-[^'\"]+)['\"][^>]*>(.*?)</a>"),
    ("Aile ve Sosyal Hizmetler Bakanlığı", "https://www.aile.gov.tr/duyurular/", r"<a\b[^>]*href=['\"](/duyurular/[^'\"]+)['\"][^>]*>(.*?)</a>"),
    ("Sosyal Güvenlik Kurumu", "https://www.sgk.gov.tr/Duyuru", r"<a\b[^>]*class=['\"][^'\"]*announcement-card[^'\"]*['\"][^>]*href=['\"]([^'\"]+)['\"][^>]*>(.*?)</a>"),
    ("Karadeniz Teknik Üniversitesi", "https://www.ktu.edu.tr/personel/duyurular", r"<a\b[^>]*href=['\"](/personel/duyuru/[^'\"]+)['\"][^>]*>(.*?)</a>"),
    ("Gençlik ve Spor Bakanlığı", "https://www.gsb.gov.tr/tr/duyurular", r"<a\b[^>]*href=['\"](/tr/duyuru/[^'\"]+)['\"][^>]*>(.*?)</a>"),
    ("Çalışma ve Sosyal Güvenlik Bakanlığı", "https://www.csgb.gov.tr/duyurular/", r"<a\b[^>]*href=['\"](/duyurular/[^'\"]+)['\"][^>]*>(.*?)</a>"),
    ("Millî Eğitim Bakanlığı · Personel", "https://personel.meb.gov.tr/", r"<a\b[^>]*href=['\"]([^'\"]*?/icerik/[^'\"]+)['\"][^>]*>(.*?)</a>"),
    (SELCUK, SELCUK_URL, r"<a\b[^>]*class=['\"][^'\"]*news-card__title-link[^'\"]*['\"][^>]*href=['\"]([^'\"]+)['\"][^>]*>(.*?)</a>"),
)


def _is_hiring_title(title):
    folded = fold(title)
    if re.search(
        r"\b(sonuc\w*|yedek|asil aday|degerlendirme|sinav tarihi|itiraz|iptal|"
        r"cagrilacak adaylar|yer degistirme|yerlesen\w*|istenen\s+belge\w*|"
        r"istenilen\s+belge\w*|evrak\s+teslim\w*|mulakat\s+tarih\w*|daire baskanligi)\b",
        folded,
    ):
        return False
    employment = re.search(r"\b(personel(?:i)?|memur(?:u)?|isci(?:si)?|zabita|itfaiye|ogretmen\w*)\b", folded)
    recruitment = re.search(r"\b(alim|alimi|alinacak|alinacaktir|alacak|alinmasi|atama|basvuru)\b", folded)
    entrance = re.search(r"\b(uzman yardimci\w*|mufettis yardimci\w*|denetmen yardimci\w*|denetci yardimci\w*)\b", folded)
    return bool(
        (employment and recruitment)
        or (entrance and re.search(r"\b(?:giris\s+sinav\w*\s*(?:ilani|duyurusu)|alim|alimi|basvuru)\b", folded))
    )


def _extract_notice_day(text, today):
    for m in re.finditer(r"\b(\d{1,2})\s+([A-Za-zÇĞİÖŞÜçğıöşü]+)\s+(20\d{2})\b", text):
        parsed = _parse_turkish_day_month(m.group(0), today)
        if parsed and parsed <= today + dt.timedelta(days=2):
            return parsed
    for m in re.finditer(r"\b(\d{1,2})[./](\d{1,2})[./](20\d{2})\b", text):
        try:
            parsed = dt.date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
            if parsed <= today + dt.timedelta(days=2):
                return parsed
        except ValueError:
            continue
    return None


def collect_institution_notices(today, timezone, catalog, ocr, cache, llm=None):
    jobs = []
    now_ms = int(dt.datetime.now(timezone).timestamp() * 1000)
    for source_name, list_url, pattern in NOTICE_SOURCES:
        try:
            html = fetch_url(list_url, maximum=2_500_000).decode("utf-8", errors="replace")
        except Exception:
            continue
        seen_urls = set()
        for href, raw_inner in re.findall(pattern, html, re.S | re.I):
            title = " ".join(_strip_tags(raw_inner).split())
            if not title or not _is_hiring_title(title):
                continue
            url = urljoin(list_url, href)
            if url in seen_urls or not is_official_url(url):
                continue
            seen_urls.add(url)
            if len(seen_urls) > 12:
                break
            nid = f"notice:{stable_id(url)}"
            if nid in cache and (
                llm is None or not llm.enabled or nid in llm.checked
                or any(r.get("allPrograms") or r.get("programs") or not r.get("kpss", True) for r in cache[nid])
            ):
                jobs.extend(cache[nid])
                continue
            try:
                detail_html = fetch_url(url, maximum=2_500_000).decode("utf-8", errors="replace")
            except Exception:
                continue
            detail_txt = _strip_tags(detail_html)
            real_day = _extract_notice_day(f"{title} {detail_txt[:800]}", today)
            start, end = application_times(detail_txt, timezone, real_day or today)
            if end and end < now_ms:
                continue
            if not end and real_day and (today - real_day).days > 45:
                continue
            day_str = (real_day or today).isoformat()
            notice_cond = extract_conditions(detail_txt, title=title)
            base = {
                "id": nid,
                "source": source_name,
                "title": title[:240],
                "url": url,
                "day": day_str,
                "deadline": end,
                "level": "",
                "allPrograms": False,
                "kpss": is_kpss_notice(title, detail_txt),
            } | notice_cond
            if start and end:
                base["applicationStart"] = start
                base["applicationEnd"] = end
            reqs = catalog.document_requirements(detail_txt)
            if reqs:
                for req in reqs:
                    suffix = "" if len(reqs) == 1 else f":{req.level.lower()}"
                    jobs.append(base | req.fields() | {"id": f"{nid}{suffix}"})
                continue
            pdf_links = [urljoin(url, p) for p in re.findall(r"href=['\"]([^'\"]+\.pdf)['\"]", detail_html, re.I)]
            parsed_pdf = False
            for purl in pdf_links[:2]:
                if not is_official_url(purl):
                    continue
                try:
                    pdata = fetch_url(purl, maximum=12_000_000)
                    if pdata.startswith(b"%PDF-"):
                        enriched = _enrich_pdf_bytes(pdata, base, catalog, ocr, timezone, today, llm=llm)
                        jobs.extend(enriched)
                        parsed_pdf = True
                        break
                except Exception:
                    pass
            if not parsed_pdf:
                llm_rows = _apply_llm_rows(llm, nid, base, detail_txt, catalog, timezone, real_day or today) if base["kpss"] else None
                jobs.extend(llm_rows if llm_rows else [base])
    return jobs
