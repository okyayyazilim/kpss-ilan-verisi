"""Read public recruitment notices and publish their verified metadata."""

import argparse
import concurrent.futures
import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from education import Catalog, extract_conditions, fold
from gazette_pdf import Document, Ocr, application_times, is_kpss_notice, verified_positions
from llm_extract import LlmExtractor
from portals import (
    EKPSS, ISKUR, KARIYER, OSYM, SBB,
    collect_institution_notices, collect_iskur, collect_kariyer, collect_osym_guides, collect_sbb,
)


TURKEY = dt.timezone(dt.timedelta(hours=3))
POLICE = "Polis Akademisi"
GAZETTE = "Resmî Gazete"
BIK = "ilan.gov.tr · Basın İlan Kurumu"
POLICE_LIST_PATH = "/Content/DuyuruListele?Adet=30&DilKodu=1"
BIK_LIST = "https://www.ilan.gov.tr/ilan/kategori/8/kamu-akademik-personel?aci=16&currentPage=0"
GAZETTE_PDF = re.compile(
    r"https://(?:www\.)?resmigazete\.gov\.tr/ilanlar/eskiilanlar/20\d{2}/\d{2}/(20\d{6}-4-\d+\.pdf)"
)
CATALOG = Path(__file__).with_name("public_job_programs.json")
EDUCATION_VERSION = 7
LEVELS = {
    "herhangi bir lisans programindan mezun olmak": "LISANS",
    "herhangi bir on lisans programindan mezun olmak": "ON_LISANS",
    "ortaogretim kurumlarinin herhangi bir alanindan mezun olmak": "ORTAOGRETIM",
}


def fetch(address, maximum=2_000_000):
    executable = (Path(os.environ["SystemRoot"]) / "System32" / "curl.exe") if os.name == "nt" else "curl"
    result = subprocess.run(
        [str(executable), "--fail", "--silent", "--show-error", "--proto", "=https",
         "--http1.1",
         "--connect-timeout", "10", "--max-time", "22", "--retry", "1", "--retry-max-time", "30",
         "--max-filesize", str(maximum),
         "--user-agent", "KPSSSayaci (Kamu Ilanlari)", address],
        capture_output=True, timeout=48, check=False,
    )
    if result.returncode != 0:
        raise ValueError(result.stderr.decode(errors="replace").strip()[:280])
    if not 0 < len(result.stdout) <= maximum:
        raise ValueError("Yanıt boş veya boyut sınırını aşıyor")
    return result.stdout


def make_job(job_id, source, title, address, day, text=""):
    fields = re.findall(r"(?:Öğrenim Şartı|Mezuniyet Şartı)\s*:\s*([^.;\r\n]{3,140})[.;]", text, re.I)
    level = LEVELS.get(fold(fields[0]), "") if len(fields) == 1 else ""
    date_time = re.findall(
        r"son başvuru tarihi\s*:?\s*(\d{1,2}[./]\d{1,2}[./]20\d{2})"
        r"\s*(?:tarihinde\s+)?(?:saat\s*)?(\d{1,2}[:.]\d{2})(?!\d)",
        " ".join(text.split()), re.I,
    )
    deadline = 0
    if len(set(date_time)) == 1:
        date, clock = date_time[0]
        try:
            parsed = dt.datetime.strptime(date.replace("/", ".") + " " + clock.replace(".", ":"), "%d.%m.%Y %H:%M")
            deadline = milliseconds(parsed.replace(tzinfo=TURKEY, second=59))
        except ValueError:
            pass
    return {
        "id": job_id, "source": source, "title": " ".join(title.split())[:240], "url": address,
        "day": day.isoformat(), "deadline": deadline, "level": level, "allPrograms": bool(level),
    }


def milliseconds(value):
    return int(value.timestamp() * 1000)


def hiring(title):
    title = fold(title)
    if re.search(r"\b(sonuc\w*|yedek|degerlendirme|iptal|itiraz|cagrilacak adaylar|sinav tarihi|sozlu sinav)\b", title):
        return False
    occupation = r"\b(personel(?:i)?|memur(?:u)?|isci(?:si)?|zabita|itfaiye|ogretim (?:uyesi|gorevlisi|elemani)|arastirma gorevlisi|pomem|pmyo|paem)\b"
    return (
        re.search(occupation, title) and re.search(r"\b(alim|alimi|alinacak|alinacaktir|alacak|alinmasi)\b", title)
    ) or (
        "giris sinavi ilani" in title
        and re.search(r"\b(uzman|mufettis|denetci|denetmen) yardimciligi\b", title)
    )


def police(today):
    errors = []
    for host in ("www.pa.edu.tr", "pa.edu.tr"):
        try:
            payload = json.loads(fetch(f"https://{host}{POLICE_LIST_PATH}"))
            if payload["sonuc"] != "success":
                raise ValueError("Polis Akademisi duyuru verisi alınamadı")
            break
        except (KeyError, ValueError, OSError, subprocess.SubprocessError) as error:
            errors.append(str(error))
    else:
        raise ValueError(" / ".join(errors))
    rows = payload["data"]
    for _ in range(2):
        if isinstance(rows, str):
            rows = json.loads(rows)
    if not isinstance(rows, list):
        raise ValueError("Polis Akademisi liste biçimi değişti")
    catalog = Catalog(CATALOG)
    jobs = []
    for row in rows:
        title = row["HaberBaslik"]
        if not hiring(title):
            continue
        slug = row["HaberSeo"]
        if not re.fullmatch("[a-z0-9-]+", slug):
            raise ValueError("Polis Akademisi ilan adresi biçimi değişti")
        day = dt.date.fromisoformat(row["HaberTarihi"][:10])
        if day <= today:
            address = f"https://www.pa.edu.tr/duyuru/{slug}"
            body = row.get("HaberIcerik") or ""
            try:
                detail_html = fetch(address).decode("utf-8", errors="replace")
                body = re.sub(r"<[^>]+>", " ", detail_html)
            except Exception:
                pass
            job = make_job(f"police:{int(row['HaberID'])}", POLICE, title, address, day, body)
            start, end = application_times(body, TURKEY, day)
            if start and end:
                job["applicationStart"] = start
                job["applicationEnd"] = end
            folded = fold(f"{title} {body[:2500]}")
            reqs = catalog.document_requirements(body)
            if not reqs:
                if "pmyo" in folded:
                    from education import Requirement
                    reqs = [Requirement("ORTAOGRETIM")]
                elif "pomem" in folded and "lisans" in folded:
                    from education import Requirement
                    lvls = ("ON_LISANS", "LISANS") if "onlisans" in folded or "on lisans" in folded else ("LISANS",)
                    reqs = [Requirement(lvls[0], (), lvls)]
                elif "paem" in folded:
                    from education import Requirement
                    reqs = [Requirement("LISANS")]
            if reqs:
                job = job | reqs[0].fields()
            job["kpss"] = is_kpss_notice(title, body) or any(k in folded for k in ("pomem", "pmyo", "paem"))
            jobs.append(job)
    return jobs, True


class AnnouncementLinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.address = None
        self.parts = []
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.address = dict(attrs).get("href")
            self.parts = []

    def handle_data(self, data):
        if self.address:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.address:
            self.links.append((self.address, " ".join(self.parts)))
            self.address = None


def bik(today):
    parser = AnnouncementLinks()
    parser.feed(fetch(BIK_LIST).decode("utf-8"))
    jobs = []
    found = False
    for href, title in parser.links:
        address = urljoin(BIK_LIST, href)
        parsed = urlsplit(address)
        match = re.match(r"^/ilan/(\d+)/kamu-akademik-personel-", parsed.path)
        if parsed.scheme != "https" or parsed.netloc not in ("www.ilan.gov.tr", "ilan.gov.tr") or not match:
            continue
        found = True
        if hiring(title):
            jobs.append(make_job(f"bik:{match[1]}", BIK, title, address, today))
    if not found:
        raise ValueError("Herkese açık kategori yanıtında okunabilir ilan bağlantısı bulunamadı")
    return jobs, True


def gazette_attachment(address, day):
    document = Document(fetch(address, 24_000_000))
    return document, day, address


def gazette_notice(document, day, address, ocr):
    if not any(hiring(line) for text in document.pages[:2] for line in text.splitlines()):
        document.read_images(ocr, [index for index in document.images if index < 2])
    content = "\n".join(document.text(index) for index in range(min(12, len(document.pages))))
    lines = [line.strip() for line in content.splitlines() if line.strip()][:85]
    title = next((line for line in lines if hiring(line)), None)
    if title is None:
        title = next((f"{first} {second}" for first, second in zip(lines[:20], lines[1:20])
                      if hiring(f"{first} {second}")), None)
    if title is None:
        return None
    name = address.rsplit("/", 1)[-1]
    job = make_job(f"rg:{name}", GAZETTE, title, address, day, content)
    start, end = application_times(content, TURKEY, day)
    if start and end:
        job["applicationStart"] = start
        job["applicationEnd"] = end
    job["kpss"] = is_kpss_notice(title, content)
    # Each table row supplies its own graduation requirements.
    return job | {"level": "", "allPrograms": False}


def gazette(today, checked, documents, ocr):
    jobs = []
    complete = True
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        for offset in range(3):
            day = today - dt.timedelta(days=offset)
            year, month, stamp = day.strftime("%Y"), day.strftime("%m"), day.strftime("%Y%m%d")
            root = f"https://www.resmigazete.gov.tr/ilanlar/eskiilanlar/{year}/{month}/"
            try:
                html = fetch(f"{root}{stamp}-4.htm")
                names = sorted(set(re.findall(rb"%s-4-\d+\.pdf" % stamp.encode(), html)))
                if not names:
                    raise ValueError("Çeşitli ilanlar PDF bağlantıları bulunamadı")
                results = {}
                for name in names:
                    document = name.decode("ascii")
                    if document not in checked:
                        results[pool.submit(gazette_attachment, root + document, day)] = document
                for future in concurrent.futures.as_completed(results):
                    document = results[future]
                    try:
                        pdf, day, address = future.result()
                        job = gazette_notice(pdf, day, address, ocr)
                        if job:
                            documents[document] = pdf
                            jobs.append(job)
                        checked.add(document)
                    except Exception as error:
                        print(f"{GAZETTE} {document} · {error}")
                        complete = False
            except (ValueError, OSError, subprocess.SubprocessError) as error:
                print(f"{GAZETTE} {day} · {error}")
                complete = False
    return jobs, complete


def enrichment(job, document, catalog, ocr, llm=None):
    document.read_images(ocr, document.images)
    text = "\n".join(document.text(index) for index in range(len(document.pages)))
    amended = re.search(r"\b(?:duzeltilmistir|duzeltme ilani|ilan duzeltmesi|ilan iptali)\b", fold(text))
    kpss = is_kpss_notice(job["title"], text)
    positions = [] if amended else document.positions(ocr)
    rows = list(verified_positions(positions, catalog))
    institution = next((line.strip().rstrip(":") for line in text.splitlines()[:16]
                        if re.search(r"(?:rektörlüğünden|başkanlığından|bakanlığından|müdürlüğünden)\s*:", line, re.I)), "")
    published_day = dt.date.fromisoformat(job["day"]) if job.get("day") else None
    start, end = application_times(text, TURKEY, published_day)
    use_parent = len(positions) == len(rows) == 1 and rows[0][1].method == "table"
    enriched = []
    common_cond = extract_conditions(text, title=job["title"])
    for key, position, requirement in rows:
        pos_cond = extract_conditions(
            position.conditions,
            title=position.title,
            doc_text=text,
        )
        row = job | requirement.fields() | pos_cond | {
            "id": job["id"] if use_parent else f"{job['id']}:{key}",
            "title": position.title[:240],
            "educationPage": position.page,
            "educationMethod": position.method,
            "institution": institution[:180],
            "kpss": kpss,
            "deadline": 0,
        }
        if start and end:
            row.update(applicationStart=start, applicationEnd=end)
        enriched.append(row)
    if not enriched and not amended and kpss:
        doc_reqs = catalog.document_requirements(text)
        for req in doc_reqs:
            suffix = "" if len(doc_reqs) == 1 else f":{req.level.lower()}"
            row = job | req.fields() | common_cond | {
                "id": f"{job['id']}{suffix}",
                "educationPage": 1,
                "educationMethod": "prose",
                "institution": institution[:180],
                "kpss": True,
                "deadline": 0,
            }
            if start and end:
                row.update(applicationStart=start, applicationEnd=end)
            enriched.append(row)
    if not enriched and not amended and kpss and llm is not None:
        res = llm.extract_job(job["id"], job["title"], text, catalog, TURKEY)
        if res:
            if not res["kpss"]:
                kpss = False
            else:
                res_end = res["applicationEnd"]
                if res_end and not end:
                    end = res_end
                    if not start and published_day is not None:
                        start = int(dt.datetime(published_day.year, published_day.month, published_day.day, 0, 0, 0, tzinfo=TURKEY).timestamp() * 1000)
                use_single = len(res["rows"]) == 1
                for key, rtitle, req, cond in res["rows"]:
                    suffix = "" if use_single else f":{key}"
                    row = job | req.fields() | cond | {
                        "id": f"{job['id']}{suffix}",
                        "title": rtitle[:240],
                        "educationPage": 1,
                        "educationMethod": "llm",
                        "institution": institution[:180],
                        "kpss": True,
                        "deadline": 0,
                    }
                    if start and end:
                        row.update(applicationStart=start, applicationEnd=end)
                    enriched.append(row)
    if not enriched and not amended:
        updated_parent = dict(job) | common_cond
        updated_parent["kpss"] = kpss
        if institution and not updated_parent.get("institution"):
            updated_parent["institution"] = institution[:180]
        if start and end:
            updated_parent.update(applicationStart=start, applicationEnd=end)
        enriched.append(updated_parent)
    verified_count = sum(1 for row in enriched if row.get("allPrograms") or row.get("programs"))
    report = {
        "id": job["id"],
        "state": "read",
        "pages": len(document.pages),
        "ocrPages": len(document.images),
        "ocrReadablePages": sum(document.has_ocr_text(index) for index in document.images),
        "ocrTablePositions": sum(position.method == "ocr-table" for position in positions),
        "ocrTableVerified": sum(row.get("educationMethod") == "ocr-table" for row in enriched),
        "spatialPositions": sum(position.method == "spatial" for position in positions),
        "spatialVerified": sum(row.get("educationMethod") == "spatial" for row in enriched),
        "positions": len(positions),
        "verified": verified_count,
        "review": ("matched" if verified_count else "amendment" if amended else "no_matching_catalog_rule"
                   if positions else "no_position_boundary"),
    }
    unread = any(not document.ocr_pages.get(index) for index in document.images)
    if unread:
        report["state"] = "partial"
    return enriched, report


def enrich_gazette(jobs, checked, ocr, documents, pdfs=None, llm=None, recent_cutoff=""):
    catalog = Catalog(CATALOG)
    verified_roots = {
        ":".join(row["id"].split(":")[:2])
        for row in jobs.values()
        if row.get("allPrograms") or row.get("programs")
    }
    inputs = []
    seen_names = set()
    for job in sorted(jobs.values(), key=lambda j: (j.get("day", ""), j.get("id", "")), reverse=True):
        match = GAZETTE_PDF.fullmatch(job["url"])
        if not match or job["source"] != GAZETTE or job["id"] != f"rg:{match[1]}":
            continue
        name = match[1]
        if name in seen_names:
            continue
        if name not in checked:
            seen_names.add(name)
            inputs.append((job, name))
        elif (
            llm is not None and llm.enabled
            and job.get("kpss", True)
            and job["id"] not in verified_roots
            and job["id"] not in llm.checked
            and (not recent_cutoff or job.get("day", "") >= recent_cutoff)
            and len([x for x in inputs if x[1] in checked]) < llm.max_calls
        ):
            seen_names.add(name)
            inputs.append((job, name))

    def process(job, name):
        document = documents.pop(name, None)
        if document is None:
            data = (pdfs / name).read_bytes() if pdfs is not None else fetch(job["url"], 24_000_000)
            document = Document(data)
        return enrichment(job, document, catalog, ocr, llm=llm)

    report = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        pending = {pool.submit(process, job, name): (job, name) for job, name in inputs}
        for future in concurrent.futures.as_completed(pending):
            job, name = pending[future]
            try:
                rows, item = future.result()
                if item["state"] == "read":
                    checked.add(name)
                jobs.update((row["id"], row) for row in rows)
                report.append(item)
            except Exception as error:
                report.append({"id": job["id"], "state": "error", "error": str(error)[:220]})
    return sorted(report, key=lambda row: row["id"])


def set_deadlines(jobs, now):
    for job in jobs.values():
        if "applicationEnd" in job:
            job["deadline"] = job["applicationEnd"] if now >= job["applicationStart"] else 0


def _portal_cache(previous, prefix):
    grouped = {}
    for job in previous.get("portalJobs", ()):
        jid = job.get("id", "")
        if jid.startswith(prefix):
            root_id = ":".join(jid.split(":")[:2])
            grouped.setdefault(root_id, []).append(job)
    return grouped


def update(previous, now, ocr):
    today = now.date()
    retention = (today - dt.timedelta(days=60)).isoformat()
    checked = set(previous.get("gazetteChecked", ()))
    jobs = {job["id"]: job for job in previous.get("jobs", [])}
    statuses = dict(previous.get("sources", {}))
    portal_statuses = dict(previous.get("portalSources", {}))
    updated_at = milliseconds(now)
    education_checked = (set(previous.get("gazetteEducationChecked", ()))
                         if previous.get("gazetteEducationVersion") == EDUCATION_VERSION else set())
    documents = {}
    catalog = Catalog(CATALOG)
    sbb_cache = _portal_cache(previous, "sbb:") if previous.get("gazetteEducationVersion") == EDUCATION_VERSION else {}
    kariyer_cache = {}
    if previous.get("gazetteEducationVersion") == EDUCATION_VERSION:
        for job in previous.get("portalJobs", ()):
            if job.get("id", "").startswith("kariyer:") and job.get("educationMethod") == "llm":
                root_role = ":".join(job["id"].split(":")[:3])
                kariyer_cache.setdefault(root_role, []).append(job)
    iskur_cache = _portal_cache(previous, "iskur:") if previous.get("gazetteEducationVersion") == EDUCATION_VERSION else {}
    notice_cache = _portal_cache(previous, "notice:") if previous.get("gazetteEducationVersion") == EDUCATION_VERSION else {}
    llm = LlmExtractor(already_checked=previous.get("llmChecked", ()))

    portal_jobs_map = {
        job["id"]: job
        for job in previous.get("portalJobs", ())
        if job.get("day", "") >= retention or job.get("deadline", 0) >= updated_at
    }

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        tasks = {
            pool.submit(police, today): ("core", POLICE),
            pool.submit(gazette, today, checked, documents, ocr): ("core", GAZETTE),
            pool.submit(bik, today): ("core", BIK),
            pool.submit(collect_sbb, today, TURKEY, catalog, ocr, sbb_cache, llm): ("portal", SBB),
            pool.submit(collect_kariyer, now, TURKEY, catalog, ocr, kariyer_cache, llm): ("portal", KARIYER),
            pool.submit(collect_iskur, today, TURKEY, catalog, ocr, iskur_cache, llm): ("portal", ISKUR),
            pool.submit(collect_osym_guides, today, TURKEY, CATALOG): ("portal_list", OSYM),
            pool.submit(collect_institution_notices, today, TURKEY, catalog, ocr, notice_cache, llm): ("portal_list", "Kurum Duyuruları"),
        }
        for future in concurrent.futures.as_completed(tasks):
            kind, source = tasks[future]
            try:
                if kind == "core":
                    fresh, complete = future.result()
                    jobs.update((job["id"], job) for job in fresh)
                    print(f"{source} · {len(fresh)} kayıt")
                    last = updated_at if complete else statuses.get(source, {}).get("lastSuccess", 0)
                    statuses[source] = {"lastSuccess": last, "issue": not complete}
                elif kind == "portal":
                    fresh, complete = future.result()
                    if complete:
                        portal_jobs_map = {k: v for k, v in portal_jobs_map.items() if v.get("source") != source}
                    for job in fresh:
                        portal_jobs_map[job["id"]] = job
                    print(f"{source} · {len(fresh)} kayıt")
                    last = updated_at if complete else portal_statuses.get(source, {}).get("lastSuccess", 0)
                    portal_statuses[source] = {"lastSuccess": last, "issue": not complete}
                else:
                    fresh = future.result()
                    if source == OSYM and fresh:
                        portal_jobs_map = {k: v for k, v in portal_jobs_map.items() if not v.get("id", "").startswith(("osym:", "ekpss:"))}
                    elif source == "Kurum Duyuruları":
                        fresh_sources = {j.get("source") for j in fresh}
                        portal_jobs_map = {
                            k: v for k, v in portal_jobs_map.items()
                            if not (v.get("id", "").startswith("notice:") and v.get("source") in fresh_sources)
                        }
                    for job in fresh:
                        portal_jobs_map[job["id"]] = job
                    print(f"{source} · {len(fresh)} kayıt")
            except Exception as error:
                print(f"{source} · {error}")
                if kind == "core":
                    last = statuses.get(source, {}).get("lastSuccess", 0)
                    statuses[source] = {"lastSuccess": last, "issue": True}
                elif kind == "portal":
                    last = portal_statuses.get(source, {}).get("lastSuccess", 0)
                    portal_statuses[source] = {"lastSuccess": last, "issue": True}

    # Avoid downloading expired notices from old feeds and keep only the recent cache.
    jobs = {key: job for key, job in jobs.items() if job["day"] >= retention or job["deadline"] >= updated_at}
    llm_recent_cutoff = (today - dt.timedelta(days=14)).isoformat()
    report = enrich_gazette(jobs, education_checked, ocr, documents, llm=llm, recent_cutoff=llm_recent_cutoff)
    if llm.calls:
        detail = llm.disabled_reason or llm.last_error
        note = f" ({detail})" if detail else ""
        print(f"Gemini LLM yedek · {llm.calls} çağrı · {llm.successes} başarılı{note}")
    for row in report:
        if row["state"] != "read":
            print(f"{GAZETTE} · {row['id']} · {row.get('error', 'PDF kısmen okundu')}")
    if any(row["state"] != "read" for row in report):
        previous_gazette = previous.get("sources", {}).get(GAZETTE, {})
        statuses[GAZETTE] = {"lastSuccess": previous_gazette.get("lastSuccess", 0), "issue": True}
    print(f"{GAZETTE} · {len(report)} PDF'de {sum(row.get('verified', 0) for row in report)} doğrulanmış kadro")
    set_deadlines(jobs, updated_at)
    set_deadlines(portal_jobs_map, updated_at)
    active = [job for job in jobs.values() if job["deadline"] >= updated_at or
              (not job["deadline"] and job["day"] >= retention)]
    active_portals = [job for job in portal_jobs_map.values() if job["deadline"] >= updated_at or
                      (not job["deadline"] and job["day"] >= retention)]
    cutoff = (today - dt.timedelta(days=3)).strftime("%Y%m%d")
    return {
        "version": 1, "updatedAt": updated_at,
        "sources": statuses,
        "portalSources": portal_statuses,
        "jobs": sorted(active, key=lambda job: (job["day"], job["id"]), reverse=True)[:1200],
        "portalJobs": sorted(active_portals, key=lambda job: (job["day"], job["id"]), reverse=True)[:1200],
        "gazetteChecked": sorted(name for name in checked if name[:8] >= cutoff),
        "gazetteEducationChecked": sorted(name for name in education_checked if name[:8] >= retention.replace("-", "")),
        "gazetteEducationVersion": EDUCATION_VERSION,
        "llmChecked": sorted(llm.checked)[-1500:],
    }


def write_feed(file, data):
    pending = file.with_suffix(".tmp")
    # Trim excess non-KPSS/undated portal or archive items only if payload exceeds Android's 1 MB budget.
    for _ in range(5):
        payload = (json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(payload) <= 980_000 and len(data["jobs"]) <= 2000:
            break
        if data.get("portalJobs") and len(data["portalJobs"]) > 200:
            data = dict(data)
            data["portalJobs"] = data["portalJobs"][: max(200, int(len(data["portalJobs"]) * 0.75))]
        elif len(data["jobs"]) > 200:
            data = dict(data)
            data["jobs"] = data["jobs"][: max(200, int(len(data["jobs"]) * 0.75))]
        else:
            break
    payload = (json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    if len(payload) > 1_000_000 or len(data["jobs"]) > 2000:
        raise ValueError("İlan akışı Android uygulamasının boyut sınırını aşıyor")
    pending.write_bytes(payload)
    pending.replace(file)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", type=Path, default=Path("ilanlar.json"))
    parser.add_argument("--output", type=Path, default=Path("ilanlar.json"))
    parser.add_argument("--replay-pdfs", type=Path, help="Use a local PDF snapshot and preserve its source timestamps.")
    parser.add_argument("--report", type=Path, help="Write the PDF verification report when replaying.")
    args = parser.parse_args()
    if args.replay_pdfs and not args.input.is_file():
        parser.error("--replay-pdfs requires an existing --input feed")
    previous = json.loads(args.input.read_text(encoding="utf-8")) if args.input.is_file() else {}
    with Ocr() as ocr:
        if args.replay_pdfs:
            jobs = {job["id"]: job for job in previous["jobs"]}
            checked = set()
            report = enrich_gazette(jobs, checked, ocr, {}, args.replay_pdfs)
            set_deadlines(jobs, previous["updatedAt"])
            data = previous | {
                "jobs": list(jobs.values()),
                "gazetteEducationChecked": sorted(checked),
                "gazetteEducationVersion": EDUCATION_VERSION,
            }
            if args.report:
                args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(f"{len(report)} PDF · {sum(row.get('verified', 0) for row in report)} doğrulanmış kadro")
        else:
            data = update(previous, dt.datetime.now(TURKEY), ocr)
    write_feed(args.output, data)


if __name__ == "__main__":
    main()
