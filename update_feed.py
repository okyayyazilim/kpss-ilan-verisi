"""Read public recruitment notices and publish their verified metadata."""

import concurrent.futures
import datetime as dt
import io
import json
import os
from pathlib import Path
import re
import subprocess
import unicodedata
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from pypdf import PdfReader


TURKEY = dt.timezone(dt.timedelta(hours=3))
POLICE = "Polis Akademisi"
GAZETTE = "Resmî Gazete"
BIK = "ilan.gov.tr · Basın İlan Kurumu"
POLICE_LIST_PATH = "/Content/DuyuruListele?Adet=30&DilKodu=1"
BIK_LIST = "https://www.ilan.gov.tr/ilan/kategori/8/kamu-akademik-personel?aci=16&currentPage=0"
LEVELS = {
    "herhangi bir lisans programindan mezun olmak": "LISANS",
    "herhangi bir on lisans programindan mezun olmak": "ON_LISANS",
    "ortaogretim kurumlarinin herhangi bir alanindan mezun olmak": "ORTAOGRETIM",
}


def fold(text):
    text = unicodedata.normalize("NFD", text.lower().replace("ı", "i"))
    return re.sub("[^a-z0-9]+", " ", "".join(c for c in text if not unicodedata.combining(c))).strip()


def fetch(address, maximum=2_000_000):
    executable = (Path(os.environ["SystemRoot"]) / "System32" / "curl.exe") if os.name == "nt" else "curl"
    result = subprocess.run(
        [str(executable), "--fail", "--silent", "--show-error", "--proto", "=https",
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
            jobs.append(make_job(f"police:{int(row['HaberID'])}", POLICE, title,
                                 f"https://www.pa.edu.tr/duyuru/{slug}", day))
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
    raw = fetch(address, 24_000_000)
    if not raw.startswith(b"%PDF-"):
        raise ValueError("Resmî Gazete PDF biçimi değişti")
    reader = PdfReader(io.BytesIO(raw))
    pages = [page.extract_text() or "" for page in reader.pages[:12]]
    content = "\n".join(pages)
    if len(re.sub(r"\s", "", content)) < 30:
        raise ValueError("PDF metni okunamadı")
    lines = [line.strip() for line in content.splitlines() if line.strip()][:85]
    title = next((line for line in lines if hiring(line)), None)
    if title is None:
        title = next((f"{first} {second}" for first, second in zip(lines[:20], lines[1:20])
                      if hiring(f"{first} {second}")), None)
    if title is None:
        return None
    name = address.rsplit("/", 1)[-1]
    return make_job(f"rg:{name}", GAZETTE, title, address, day, content)


def gazette(today, checked):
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
                        job = future.result()
                        checked.add(document)
                        if job:
                            jobs.append(job)
                    except Exception as error:
                        print(f"{GAZETTE} {document} · {error}")
                        complete = False
            except (ValueError, OSError, subprocess.SubprocessError) as error:
                print(f"{GAZETTE} {day} · {error}")
                complete = False
    return jobs, complete


def update(previous, now):
    today = now.date()
    checked = set(previous.get("gazetteChecked", ()))
    jobs = {job["id"]: job for job in previous.get("jobs", [])}
    statuses = previous.get("sources", {})
    updated_at = milliseconds(now)
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        tasks = {
            pool.submit(police, today): POLICE,
            pool.submit(gazette, today, checked): GAZETTE,
            pool.submit(bik, today): BIK,
        }
        for future in concurrent.futures.as_completed(tasks):
            source = tasks[future]
            try:
                fresh, complete = future.result()
                jobs.update((job["id"], job) for job in fresh)
                print(f"{source} · {len(fresh)} kayıt")
            except Exception as error:
                print(f"{source} · {error}")
                complete = False
            last = updated_at if complete else statuses.get(source, {}).get("lastSuccess", 0)
            statuses[source] = {"lastSuccess": last, "issue": not complete}
    retention = (today - dt.timedelta(days=60)).isoformat()
    active = [job for job in jobs.values() if job["deadline"] >= updated_at or
              (not job["deadline"] and job["day"] >= retention)]
    cutoff = (today - dt.timedelta(days=3)).strftime("%Y%m%d")
    return {
        "version": 1, "updatedAt": updated_at,
        "sources": statuses,
        "jobs": sorted(active, key=lambda job: (job["day"], job["id"]), reverse=True)[:2000],
        "gazetteChecked": sorted(name for name in checked if name[:8] >= cutoff),
    }


if __name__ == "__main__":
    file = Path("ilanlar.json")
    previous = json.loads(file.read_text(encoding="utf-8")) if file.exists() else {}
    data = update(previous, dt.datetime.now(TURKEY))
    pending = file.with_suffix(".tmp")
    pending.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    pending.replace(file)
