#!/usr/bin/env python3
"""Сборщик вакансий: реестр компаний -> публичные API одиннадцати ATS -> SQLite.

Компании добавляются через бота и живут в таблице companies. У кого нет
читаемой доски — следим за изменением карьерной страницы по хешу.
"""
import ast, email.utils, hashlib, http.client, json, os, re, ssl, sys, threading, time, urllib.error, urllib.parse, urllib.request, zlib
import html as html_mod
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import storage


# Корни, которых нет в бандле образа. GoDaddy TLS Root CA - R1 (2025): Akvelon
# с 2026-10-10 шлёт его самоподписанную копию раньше кросс-подписи от G2, и
# OpenSSL обрывает цепочку на ней — CERTIFICATE_VERIFY_FAILED, «self-signed
# certificate in certificate chain». Ключ тот же, что у кросс-сертификата под G2.
_ctx = ssl.create_default_context()
_ctx.load_verify_locations(Path(__file__).with_name("extra-roots.pem"))
urllib.request.install_opener(urllib.request.build_opener(urllib.request.HTTPSHandler(context=_ctx)))

UA = {"User-Agent": "Mozilla/5.0 (careers-bot; +local)"}
# Отдельные бекенды рвут соединение на честном имени бота.
BROWSER_UA = "Mozilla/5.0"
TIMEOUT = 15
# Минимальный зазор между запросами к одному хосту. Пять потоков попадают на
# один ATS одновременно, и он отдаёт 429: Workable ловил его регулярно, потому
# что пробует ещё и три суффикса подряд. Подкручивать здесь, если снова полезет.
GAP = 0.6
# Cloudflare у Workable даёт 1015 на всплеск, а не на средний темп: три пробы
# подряд его уже злят. Таблица для тех, кому общего зазора мало.
GAPS = {"apply.workable.com": 3.0}
_last, _gate = {}, threading.Lock()
# Хост, приславший 429 с долгим Retry-After, до срока не трогаем. Сборщик —
# отдельный процесс на каждый обход, поэтому срок лежит в файле, а не в памяти:
# Workable 2026-11-27 дал бан на 17 часов, и бот стучался в него каждые 4 часа.
BANS = storage.DATA / "bans.json"
try:
    _bans = json.loads(BANS.read_text())
except (OSError, ValueError):
    _bans = {}


def banned(url):
    """Срок бана хоста в секундах epoch или None."""
    until = _bans.get(urllib.parse.urlsplit(url).netloc, 0)
    return until if until > time.time() else None


def ban(url, retry_after):
    with _gate:
        _bans[urllib.parse.urlsplit(url).netloc] = time.time() + retry_after
        try:
            BANS.write_text(json.dumps(_bans))
        except OSError:
            pass               # не записали — значит, постучимся лишний раз


def space_out(url):
    """Держит зазор между запросами к одному хосту. Спим вне замка, иначе
    потоки к разным ATS ждут друг друга без причины."""
    host = urllib.parse.urlsplit(url).netloc
    with _gate:
        start = max(_last.get(host, 0.0), time.monotonic())
        _last[host] = start + GAPS.get(host, GAP)
    delay = start - time.monotonic()
    if delay > 0:
        time.sleep(delay)


def get(url, want_json=True, with_code=False, data=None, headers=None):
    """404 — честный ответ «доски нет». 429 и 5xx — временные, один повтор:
    при восьми потоках ATS отдают 429, и компания молча теряется до следующего дня.

    with_code — вернуть (тело, код). Без кода 404 «такого слага нет» и 429 «нас
    притормозили» неразличимы, и бот после бана дозванивается дальше, углубляя его."""
    raw, code = None, 0
    if banned(url):
        return (None, 429) if with_code else None
    for attempt in (0, 1):
        try:
            space_out(url)
            head = dict(UA, **({"Content-Type": "application/json"} if data else {}), **(headers or {}))
            r = urllib.request.urlopen(
                urllib.request.Request(url, data=data, headers=head), timeout=TIMEOUT)
            raw, code = r.read(), r.status
            break
        except urllib.error.HTTPError as e:
            code = e.code
            wait = (e.headers.get("Retry-After") or "") if e.headers else ""
            if e.code == 429 and wait.isdigit() and int(wait) > 60:
                ban(url, int(wait))      # долгий бан: повтор через 3 с только продлит его
                break
            if e.code in (429, 500, 502, 503, 504) and attempt == 0:
                time.sleep(3)
                continue
            break
        except (urllib.error.URLError, OSError, http.client.HTTPException):
            # HTTPException — не OSError: обрыв ответа на середине (IncompleteRead)
            # пролетал мимо и ронял весь обход, а не одну компанию.
            if attempt == 0:
                time.sleep(2)
                continue
            break
    body = None
    if raw is not None:
        if want_json:
            try:
                body = json.loads(raw)
            except ValueError:
                body = None
        else:
            body = raw.decode("utf-8", "ignore")
    return (body, code) if with_code else body


def post_json(url, payload, ua=None):
    """GraphQL и подобное GET-ом не отдают: нужен POST с телом запроса.

    ua — подменить User-Agent. Бекенд Aristek рвёт соединение на нашем
    «careers-bot» и отвечает только браузерной строке."""
    body = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"User-Agent": ua or UA["User-Agent"],
                                          "Content-Type": "application/json"})
    try:
        space_out(url)
        return json.loads(urllib.request.urlopen(req, timeout=TIMEOUT).read())
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):
        return None


# --- реестр -----------------------------------------------------------------

def registry_db(conn):
    """Рабочий реестр. Компании добавляются через бота, а не правкой файла."""
    return [(n, u) for n, u in conn.execute(
        "SELECT name, COALESCE(page_url, '') FROM companies ORDER BY name")]


ATS_IN_URL = [
    ("ashby", r"jobs\.ashbyhq\.com/([^/?#]+)"),
    ("greenhouse", r"(?:job-)?boards(?:\.eu)?\.greenhouse\.io/([^/?#]+)"),
    ("smartrecruiters", r"jobs\.smartrecruiters\.com/([^/?#]+)"),
    ("lever", r"jobs\.lever\.co/([^/?#]+)"),
    ("teamtailor", r"([a-z0-9-]+)\.teamtailor\.com"),
    ("recruitee", r"([a-z0-9-]+)\.recruitee\.com"),
    ("workable", r"apply\.workable\.com/([^/?#]+)"),
    ("personio", r"([a-z0-9-]+)\.jobs\.personio\.de"),
    ("bamboohr", r"([a-z0-9-]+)\.bamboohr\.com"),
    ("peopleforce", r"(careers\.[a-z0-9.-]+)/v/\d+-"),
    # витрина на поддомене самого PeopleForce: <клиент>.peopleforce.io/careers
    ("peopleforce", r"([a-z0-9-]+\.peopleforce\.io/careers)"),
    ("revolutpeople", r"([a-z0-9-]+)\.revolutpeople\.com"),
    ("revolutpeople", r"revolutpeople\.com/([a-z0-9-]+)/"),
    ("revolut", r"(www\.revolut\.com)/(?:[a-z]{2}-[A-Z]{2}/)?careers"),
    ("pinpoint", r"([a-z0-9-]+)\.pinpointhq\.com"),
    ("breezy", r"([a-z0-9-]+)\.breezy\.hr"),
    ("jazzhr", r"([a-z0-9-]+)\.applytojob\.com"),
    # своя витрина Comeet: comeet.com/jobs/<компания>/<id>, слаг — адрес без схемы
    ("comeet", r"((?:www\.)?comeet\.com/jobs/[a-z0-9-]+/[0-9A-Z.]+)"),
    # свой портал micro1: список отдаёт их API, слаг — просто имя
    ("micro1", r"(?:www\.|jobs\.)?(micro1)\.ai(?:/careers|/post/|/?$)"),
    # свой сайт Deel: список во flight-потоке www.deel.com/careers, слаг — хост
    ("deel", r"(www\.deel\.com)/careers"),
    # Workday: слаг — «хост/сайт», локаль вида en-US в адресе пропускаем
    ("workday", r"([a-z0-9-]+\.wd\d+\.myworkdayjobs\.com/(?!wday/)(?:[a-z]{2}-[A-Z]{2}/)?[A-Za-z0-9_-]+)"),
]


def from_url(url):
    for ats, pat in ATS_IN_URL:
        m = re.search(pat, url)
        if m:
            return ats, m.group(1)
    return None


def same_company(a, b):
    """Сравнение названий без знаков и регистра. «ABC Fitness» против
    «ThoughtWorks_new» — разные, и это ловится до того, как чужие вакансии
    попадут в базу."""
    norm = lambda x: re.sub(r"[^a-z0-9]", "", (x or "").lower())
    x, y = norm(a), norm(b)
    return bool(x) and bool(y) and (x == y or x.startswith(y) or y.startswith(x))


def board_owner(ats, slug):
    """Чьё это на самом деле. None — провайдер имени не отдаёт, проверить нечем."""
    if ats == "greenhouse":
        d = get(f"https://boards-api.greenhouse.io/v1/boards/{slug}")
        return (d or {}).get("name")
    if ats == "smartrecruiters":
        d = get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings")
        c = ((d or {}).get("content") or [{}])[0].get("company") or {}
        return c.get("name")
    if ats == "teamtailor":
        d = get(f"https://{slug}.teamtailor.com/jobs.json")
        return (d or {}).get("title")
    if ats == "recruitee":
        d = get(f"https://{slug}.recruitee.com/api/offers/")
        return ((d or {}).get("offers") or [{}])[0].get("company_name")
    if ats == "bamboohr":
        return (bb_info(slug) or {}).get("name")
    if ats == "breezy":
        d = get(f"https://{slug}.breezy.hr/json")
        return ((d or [{}])[0].get("company") or {}).get("name") if isinstance(d, list) else None
    return None


def bb_info(slug):
    d = get(f"https://{slug}.bamboohr.com/careers/company-info")
    return (d or {}).get("result") if isinstance(d, dict) else None


def demo_board(ats, slug):
    """Пробный аккаунт BambooHR приходит с шаблонными вакансиями самого BambooHR
    («set people free to do meaningful work») — у BCRAFT четыре такие в Лондоне,
    Берлине и Марселе. Имя аккаунта совпадает, так что board_owner не спасает."""
    return ats == "bamboohr" and bool((bb_info(slug) or {}).get("inTrial"))


def slug_variants(name):
    """Salmon Group сидит под 'salmon-group', Plata — под 'platacard': одной
    склейки мало, пробуем и дефис, и первое слово."""
    low = re.sub(r"[^a-z0-9 ]+", " ", name.lower()).split()
    if not low:
        return []
    out = ["".join(low), "-".join(low)]
    # первое слово — только если оно само по себе похоже на имя: «abc» от
    # «ABC Fitness» поймал чужую доску с вакансиями в Пекине
    if len(low) > 1 and len(low[0]) >= 6:
        out.append(low[0])
    return list(dict.fromkeys(out))


def slugify(name):
    v = slug_variants(name)
    return v[0] if v else None


def posted(value):
    """Дата публикации к виду YYYY-MM-DD. Форматы разные: ISO, миллисекунды
    (Lever), «2026-09-15 16:47:19 UTC» (Recruitee)."""
    if not value:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value / 1000, timezone.utc).date().isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    m = re.match(r"(\d{4}-\d{2}-\d{2})", str(value))
    return m.group(1) if m else None


PHENOM_SIZE = 50      # больше виджет не отдаёт: при 100 возвращает те же 50
PHENOM_PAGES = 20     # потолок на случай, если totalHits врёт: 1000 вакансий
PHENOM_PASSES = 4     # повторных проходов на страницы внахлёст: Genmab добирает за 1–2

# --- адаптеры ---------------------------------------------------------------
# Ashby, Workable и SmartRecruiters отдают 200 на любой slug — проверяем тело.

def ashby(s):
    d = get(f"https://api.ashbyhq.com/posting-api/job-board/{s}")
    if not d:
        return None
    return [(j["jobUrl"], j["title"], j.get("location", ""), posted(j.get("publishedAt")),
             None, "", plain_text(j.get("descriptionPlain") or j.get("descriptionHtml")))
            for j in d.get("jobs", [])]


def greenhouse(s):
    # content=true отдаёт текст вакансии в том же ответе — без него оценка слепа
    # к стеку и требованиям, а лишнего запроса флаг не стоит.
    d = get(f"https://boards-api.greenhouse.io/v1/boards/{s}/jobs?content=true")
    if not isinstance(d, dict) or "jobs" not in d:
        return None
    return [(j["absolute_url"], j["title"], (j.get("location") or {}).get("name", ""),
             posted(j.get("first_published") or j.get("updated_at")),
             None, "", plain_text(j.get("content"))) for j in d["jobs"]]


def lever_text(j):
    """У Collectly description пустой, а весь текст разложен по lists —
    «Key Responsibilities», «Required Qualifications» и так далее. Заголовок
    блока склеиваем с телом, он несёт смысл не меньше самого списка."""
    body = j.get("descriptionPlain") or j.get("description")
    if not body:
        body = " ".join(" ".join(filter(None, (l.get("text"), l.get("content"))))
                        for l in j.get("lists") or [])
    return plain_text(" ".join(filter(None, (body, j.get("additionalPlain")))))


def lever(s):
    """У европейских аккаунтов свой хост: CoinsPaid живёт на api.eu.lever.co,
    на api.lever.co его нет вовсе."""
    answered = False
    for host in ("api.lever.co", "api.eu.lever.co"):
        d = get(f"https://{host}/v0/postings/{s}?mode=json")
        if isinstance(d, list) and d:
            return [(j["hostedUrl"], j["text"], j.get("categories", {}).get("location", ""),
                     posted(j.get("createdAt")), None, "", lever_text(j))
                    for j in d]
        answered = answered or isinstance(d, list)
    # Оба хоста ответили списком, но пустым: у компании нет вакансий, формат цел.
    # None остаётся для «не ответили вовсе» — его collect отдаёт на диагностику.
    return [] if answered else None


# Текста в списке SmartRecruiters нет, он лежит в карточке — отдельный запрос
# на вакансию. companyDescription пропускаем: одна и та же реклама компании во
# всех вакансиях, в оценку не входит, а лимит в 12 тысяч символов съедает.
SR_SECTIONS = ("jobDescription", "qualifications", "additionalInformation")


def sr_place(loc):
    """fullLocation — единственное поле со страной словом: country отдаёт код
    («London gb»), и гео-ворота, устроенные на названиях, его не видят. У Gcore
    страны ещё и разъезжаются по city/region/address, в fullLocation они собраны.
    Пустые куски там встречаются («Serbia, , Cyprus») — выкидываем."""
    full = loc.get("fullLocation") or ""
    parts = [p.strip() for p in full.split(",") if p.strip()]
    if parts:
        return ", ".join(dict.fromkeys(parts))[:120]
    return f"{loc.get('city','')} {loc.get('country','')}".strip()


def sr_text(s, jid):
    d = get(f"https://api.smartrecruiters.com/v1/companies/{s}/postings/{jid}")
    sections = ((d or {}).get("jobAd") or {}).get("sections") or {}
    return plain_text(" ".join(filter(None, (
        (sections.get(k) or {}).get("text") for k in SR_SECTIONS))))


def smartrecruiters(s):
    d = get(f"https://api.smartrecruiters.com/v1/companies/{s}/postings")
    if not isinstance(d, dict) or not d.get("totalFound"):
        return None
    out = []
    for j in d.get("content", []):
        out.append((f"https://jobs.smartrecruiters.com/{s}/{j['id']}", j["name"],
                    sr_place(j.get("location") or {}),
                    posted(j.get("releasedDate")), None, "", sr_text(s, j["id"])))
    return out


def bb_place(j):
    """Локация у BambooHR разложена по двум объектам, и оба бывают пустыми.
    Берём первый непустой: atsLocation точнее, location остаётся у старых
    вакансий."""
    for key in ("atsLocation", "location"):
        d = j.get(key) or {}
        parts = [d.get("city"), d.get("state") or d.get("province"), d.get("country")]
        place = ", ".join(x for x in parts if x)
        if place:
            return place
    # Города у StellarTech пустые во всех полях, но locationType=1 — это
    # «удалённо» в терминах BambooHR, и текст вакансии это подтверждает.
    # ponytail: значение 1 проверено на одной доске, другие типы не трогаем.
    if j.get("isRemote") or str(j.get("locationType")) == "1":
        return "Remote"
    return ""


def bamboohr(s):
    """Список без текста, текст — карточкой на вакансию. Запрос на каждую:
    доски BambooHR маленькие, у StellarTech 15 вакансий."""
    d = get(f"https://{s}.bamboohr.com/careers/list")
    if not isinstance(d, dict) or not d.get("result"):
        return None
    out = []
    for j in d["result"]:
        jid = j.get("id")
        card = get(f"https://{s}.bamboohr.com/careers/{jid}/detail") or {}
        opening = (card.get("result") or {}).get("jobOpening") or {}
        out.append((f"https://{s}.bamboohr.com/careers/{jid}",
                    (j.get("jobOpeningName") or "").strip(), bb_place(j),
                    posted(opening.get("datePosted")), None, "",
                    plain_text(opening.get("description"))))
    return out or None


def wk_rows(js):
    """Workable отдаёт строку на каждую пару «вакансия × город»: у CloudLinux
    14 вакансий разложены в 77 записей с одним url. Схлопываем по shortcode.

    Страны собираем в локацию: ключа `location` в ответе нет, есть `country` и
    `city`, и без них вакансия выглядит безадресной — гео-отсев такую пропускает
    и зря платит дорогой моделью."""
    out = {}
    for j in js:
        row = out.setdefault(j.get("shortcode") or j.get("url"), {"job": j, "where": []})
        place = j.get("country") or j.get("city") or ""
        if place and place not in row["where"]:
            row["where"].append(place)
    res = []
    for r in out.values():
        j = r["job"]
        where = ", ".join(r["where"][:6])
        remote = str(j.get("telecommuting", "")).lower() == "true"
        loc = f"Remote: {where}" if remote and where else where or ("Remote" if remote else "")
        res.append((j["url"], j["title"], loc,
                    posted(j.get("published_on") or j.get("created_at")), None, "",
                    plain_text(j.get("description"))))
    return res


_wk_suffix = {}


def workable(s, probe=True):
    # аккаунты часто заведены с суффиксом: cloudlinux пустой, cloudlinux-1 — 84
    # вакансии. Суффиксы перебирает только discover и пишет найденный в реестр.
    # Обход (probe=False) делает один запрос: иначе пустой Hospitable стоил три
    # запроса каждые 4 часа. Вакансии переехали под суффикс — это покажет
    # «доска вернула пустой список» в отчёте.
    empty, throttled = False, False
    for cand in ([_wk_suffix[s]] if s in _wk_suffix else (s, f"{s}-1", f"{s}-2") if probe else (s,)):
        # details=true отдаёт текст вакансий в том же ответе: отдельный запрос
        # на вакансию здесь стоит дорого — зазор к Workable три секунды.
        d, code = get(f"https://apply.workable.com/api/v1/widget/accounts/{cand}?details=true",
                      with_code=True)
        if isinstance(d, dict) and d.get("name"):
            if d.get("jobs"):
                _wk_suffix[s] = cand
                return wk_rows(d["jobs"])
            empty = True   # аккаунт есть, вакансий нет — это не сбой, а пустая доска
        if code == 429:
            throttled = True
            break          # уже притормозили: остальные суффиксы только углубят бан
    _wk_suffix.pop(s, None)       # запомненный перестал отвечать — пробуем все заново
    # [] и None читаются по-разному: пустая доска против «не дозвонились»
    return None if throttled or not empty else []


def recruitee(s):
    d = get(f"https://{s}.recruitee.com/api/offers/")
    if not isinstance(d, dict) or "offers" not in d:
        return None
    # Описание и требования лежат разными полями — модели нужны оба.
    return [(j["careers_url"], j["title"], f"{j.get('city','')} {j.get('country','')}".strip(),
             posted(j.get("published_at") or j.get("created_at")), None, "",
             plain_text(" ".join(filter(None, (j.get("description"), j.get("requirements"))))))
            for j in d["offers"]]


def ld_text(v):
    """Поле адреса schema.org бывает строкой, списком строк или объектом
    с name. Djinni кладёт addressLocality списком ["Lviv"], и join на нём
    2026-12-22 ронял весь обход: исключение в одном потоке пула уносит run."""
    if isinstance(v, dict):
        v = v.get("name")
    if isinstance(v, list):
        v = ", ".join(x for x in map(ld_text, v) if x)
    return v.strip() if isinstance(v, str) else ""


def tt_place(item):
    """Локация Teamtailor лежит не в самом фиде, а в приложенном к нему
    JobPosting по schema.org. Ключа `summary`, который читался раньше, в фиде
    нет вовсе — 126 вакансий числились безадресными и шли в дорогую оценку."""
    jp = item.get("_jobposting")
    if isinstance(jp, str):
        try:
            jp = ast.literal_eval(jp)
        except (ValueError, SyntaxError):
            return ""
    if not isinstance(jp, dict):
        return ""
    places = jp.get("jobLocation") or []
    if isinstance(places, dict):
        places = [places]
    out = []
    for pl in places:
        a = (pl or {}).get("address") or {}
        if not isinstance(a, dict):
            continue
        where = ", ".join(x for x in map(ld_text, (a.get("addressLocality"), a.get("addressCountry"))) if x)
        if where and where not in out:
            out.append(where)
    return " · ".join(out[:4])


def teamtailor(s):
    """Отдаёт JSON Feed: вакансии лежат в items, а не в jobs.

    Слаг с точкой — это свой домен компании: Trackunit держит фид на
    careers.trackunit.com, а trackunit.teamtailor.com отдаёт 404."""
    host = s if "." in s else f"{s}.teamtailor.com"
    d = get(f"https://{host}/jobs.json")
    if not isinstance(d, dict):
        return None
    items = d.get("items") or d.get("jobs") or []
    return [(j.get("url", ""), j.get("title", ""), tt_place(j),
             posted(j.get("date_published")), None, "",
             plain_text(j.get("content_html") or j.get("content_text")))
            for j in items] or None


def pinpoint(s):
    """Даты публикации не отдаёт ни один эндпоинт Pinpoint, зато отдаёт вилку —
    у Tabby она видима в 28 вакансиях из 61, втрое чаще среднего по рынку."""
    d = get(f"https://{s}.pinpointhq.com/postings.json")
    if not isinstance(d, dict) or not d.get("data"):
        return None
    out = []
    for j in d["data"]:
        loc = j.get("location") or {}
        place = loc.get("name", "") if isinstance(loc, dict) else str(loc)
        if j.get("workplace_type_text"):
            place = f"{place}, {j['workplace_type_text']}".strip(", ")
        pay = None
        if j.get("compensation_visible") and j.get("compensation_minimum"):
            lo, hi = j.get("compensation_minimum"), j.get("compensation_maximum")
            cur = j.get("compensation_currency") or ""
            per = j.get("compensation_frequency") or ""
            pay = f"{lo:.0f}–{hi:.0f} {cur} {per}".strip() if hi else f"от {lo:.0f} {cur} {per}".strip()
        # reporting_to у Tabby заполнен в 52 вакансиях из 61 и часто содержит
        # почту нанимающего менеджера — отклик мимо общей формы.
        out.append((j.get("url") or f"https://{s}.pinpointhq.com/postings/{j['id']}",
                    j.get("title", ""), place, None, pay,
                    str(j.get("reporting_to") or "")[:80], plain_text(j.get("description"))))
    return out


BREEZY_TEXT_MAX = 40   # страниц вакансий за обход: у Super Dispatch их три


def breezy(s, described=None):
    """Breezy HR: открытый JSON <компания>.breezy.hr/json, без ключа и без текста.
    Текст лежит в schema.org на странице вакансии — дочитываем только тем, у кого
    его ещё нет. described=None — разведка по имени: страниц не качаем вовсе.

    Место работы — все locations, а не первая: у Super Dispatch одна вакансия
    открыта сразу в пяти странах, и location называет только Узбекистан."""
    d = get(f"https://{s}.breezy.hr/json")
    if not isinstance(d, list):
        return None
    out, left = [], BREEZY_TEXT_MAX if described is not None else 0
    for j in d:
        if not isinstance(j, dict) or not j.get("url") or not j.get("name"):
            continue
        places = j.get("locations") or [j.get("location") or {}]
        names = list(dict.fromkeys(p.get("name") for p in places if p.get("name")))
        place = " · ".join(names[:5])
        if any(p.get("is_remote") for p in places):
            place = f"{place}, Remote".strip(", ")
        text = None
        if left and j["url"] not in described:
            page = get(j["url"], want_json=False)
            rows = jsonld_jobs(page) if isinstance(page, str) else []
            text = rows[0][6] if rows and len(rows[0]) > 6 else None
            left -= 1
        out.append((j["url"], j["name"], place, posted(j.get("published_date")),
                    j.get("salary") or None, "", text))
    return out


JAZZ_ROW = re.compile(
    r'<li class="list-group-item">.*?<a href="(?P<url>https://[a-z0-9-]+\.applytojob\.com/apply/[A-Za-z0-9]+/[^"]*)">'
    r'(?P<title>.*?)</a>.*?fa-map-marker[^>]*></i>(?P<place>[^<]*)', re.S)


def jazzhr(s, described=None):
    """JazzHR: витрина <компания>.applytojob.com/apply — обычный HTML, ключа и
    JSON нет. Место берём из списка: в schema.org карточки стоит страна
    юрлица («Remote: US» у Nitka при «Remote» в списке). Текст и дату —
    из schema.org карточки, только тем, у кого текста ещё нет; described=None —
    разведка по имени, карточек не качаем."""
    page = get(f"https://{s}.applytojob.com/apply", want_json=False)
    if not isinstance(page, str) or "list-group" not in page:
        return None
    out, left = [], BREEZY_TEXT_MAX if described is not None else 0
    for m in JAZZ_ROW.finditer(page):
        url = m.group("url")
        title = html_mod.unescape(re.sub(r"\s+", " ", m.group("title"))).strip()
        place = html_mod.unescape(m.group("place")).strip()
        date = text = None
        if left and url not in described:
            card = get(url, want_json=False)
            rows = jsonld_jobs(card) if isinstance(card, str) else []
            if rows:
                date, text = rows[0][3], rows[0][6]
            left -= 1
        out.append((url, title, place, date, None, "", text))
    return out


def personio(s):
    """XML-фид, а не JSON: `<office>` — единственная локация, которую Personio
    отдаёт, и она же в карточке на сайте. Пустой фид от несуществующего
    поддомена не отличить по коду — Personio на оба отвечает 200."""
    body = get(f"https://{s}.jobs.personio.de/xml?language=en", want_json=False)
    if not body:
        return None
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return None
    if root.tag != "workzag-jobs":   # 200 с html-страницей — это не пустая доска
        return None
    return [(f"https://{s}.jobs.personio.de/job/{j.findtext('id')}?language=en",
             j.findtext("name") or "", j.findtext("office") or "",
             posted(j.findtext("createdAt")), None, "",
             plain_text(" ".join(v.text or "" for v in j.iter("value"))))
            for j in root.findall("position") if j.findtext("id")]

def plain_text(html, limit=12000):
    """HTML описания вакансии в текст: модели нужен смысл, а не разметка.
    Обрезаем на 12 тысячах символов — у BNP медиана 5.5 тысяч, длинный хвост
    обычно состоит из юридических оговорок, а не из требований."""
    if not html:
        return None
    # Комментарий убираем до тегов: внутри него бывает своя разметка
    # («<!--[if IE]><div>…»), и тогда от него остаётся хвост «-->» в тексте.
    txt = re.sub(r"<!--.*?-->", " ", html, flags=re.S)
    txt = re.sub(r"<script.*?</script>|<style.*?</style>", " ", txt, flags=re.S)
    txt = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", txt)).strip()
    return html_mod.unescape(txt)[:limit] or None


def wordpress(s, known=()):
    """WP REST API с типом записи jobs: отдаёт список без ключа и без JS.

    Слаг — host или host/тип: имя типа записи у каждого сайта своё, у BNP это
    jobs, у Akvelon vacancy. Без типа перебираем WP_TYPES, с типом — один запрос.

    У BNP Paribas это единственный читаемый перечень: портал Avature на
    bwelcome.hr.bnpparibas отдаёт карточку по jobId, но страницы со списком
    у него наружу нет. Локации в API нет ни в одном поле, её дочитывает
    wp_places со страницы вакансии."""
    host, _, kind = s.partition("/")
    for kind in ([kind] if kind else WP_TYPES):
        # REST сайт может закрыть от анонимов (у BNP с 2026-12 — 401
        # rest_forbidden), а RSS-лента того же типа записи остаётся открытой.
        # Ленту пробуем только для типа из реестра: при поиске доски это
        # лишние запросы к каждому сайту без вакансий.
        out = _wp_type(host, kind) or (s != host and _wp_feed(host, kind))
        if out:
            # У Akvelon тип vacancy не отдаёт content через REST: поле просто
            # не зарегистрировано. Текст дочитываем со страницы вакансии.
            return wp_places(page_text(out, f"https://{host}"), known)
    return None


# Шапка карточки вакансии: <li> с иконкой icon-location, внутри <span> с
# городом в формате PT-Porto-Porto. Ищем от иконки до первого span: между
# ними только <use href="…#icon-location">, своего span у него нет.
WP_PLACE = re.compile(r"icon-location.*?<span>([^<]*)</span>", re.S)


def wp_places(rows, known):
    """Дочитать город со страницы вакансии: в WP REST его нет ни в одном поле.

    known — адреса, уже известные базе. Обход идёт каждые четыре часа, и без
    этого отсечения 206 вакансий BNP означали бы 1200 лишних запросов в сутки
    к одному хосту ради строки, которая не меняется."""
    out = []
    for r in rows:
        if r[2] or r[0] in known:
            out.append(r)
            continue
        page = get(r[0], want_json=False)
        m = WP_PLACE.search(page) if isinstance(page, str) else None
        where = html_mod.unescape(m.group(1)).strip() if m else ""
        out.append(r[:2] + (where,) + r[3:])
    return out


# awsm_job_openings — плагин WP Job Openings: у него свой тип записи, и сайт
# вроде Gilytics отдаёт через REST только его, страница со ссылками без id.
WP_TYPES = ("jobs", "vacancy", "vacancies", "job_listing", "careers", "awsm_job_openings")


def _wp_type(host, kind):
    out = []
    for page in range(1, 6):      # 100 на страницу, дальше пятой не ходим
        d = get(f"https://{host}/wp-json/wp/v2/{kind}?per_page=100&page={page}")
        if not isinstance(d, list) or not d:
            break
        for j in d:
            if j.get("lang") not in (None, "en"):   # Polylang дублирует вакансии
                continue
            out.append((j.get("link", ""),
                        html_mod.unescape((j.get("title") or {}).get("rendered", "")),
                        "", posted(j.get("date")), None, "",
                        plain_text((j.get("content") or {}).get("rendered", ""))))
    return out

RSS_CONTENT = "{http://purl.org/rss/1.0/modules/content/}encoded"


def _wp_feed(host, kind):
    """RSS-лента типа записи: /<тип>/feed/, у многоязычного сайта под /en/.
    По 10 записей на страницу, ?paged=N; за последней — 404 или пустой канал.
    Те же поля, что в REST: ссылка, заголовок, дата и полный текст."""
    for prefix in ("", "en/"):
        out = []
        for page in range(1, 41):        # 400 вакансий, у BNP 18 страниц
            body = get(f"https://{host}/{prefix}{kind}/feed/?paged={page}", want_json=False)
            try:
                items = ET.fromstring(body).iter("item") if isinstance(body, str) else ()
            except ET.ParseError:
                items = ()
            rows = []
            for it in items:
                try:
                    date = email.utils.parsedate_to_datetime(it.findtext("pubDate") or "")
                except (TypeError, ValueError):
                    date = None
                rows.append(((it.findtext("link") or "").strip(),
                             html_mod.unescape(it.findtext("title") or ""), "",
                             date.date().isoformat() if date else None, None, "",
                             plain_text(it.findtext(RSS_CONTENT) or "")))
            if not rows:
                break
            out += rows
        if out:
            return out
    return None


def title_slug(title):
    """Слаг заголовка, как его строят Revolut и Revolut People."""
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", title.lower())).strip("-")


def in_browser(url, work, ready="!!window.__NEXT_DATA__"):
    """Вкладка в общем Chromium (services/infra/browser, профиль по BROWSER_URL).
    Ждёт, пока ready станет истиной, и отдаёт work функцию js(выражение).
    Голый CDP поверх вебсокета, как у digest в Cronicle: playwright ради одной
    вкладки тяжёл. None — браузера нет или страница не открылась за минуту."""
    base = os.environ.get("BROWSER_URL", "").rstrip("/")
    if not base:
        return None
    from websockets.sync.client import connect
    try:
        ws_url = get(base + "/json/version")["webSocketDebuggerUrl"]
        with connect(ws_url, max_size=None, open_timeout=TIMEOUT) as ws:
            n = 0

            def call(method, sid=None, **params):
                nonlocal n
                n += 1
                ws.send(json.dumps({"id": n, "method": method, "params": params,
                                    **({"sessionId": sid} if sid else {})}))
                while (r := json.loads(ws.recv(timeout=120))).get("id") != n:
                    pass  # события CDP пропускаем
                if "error" in r:
                    raise RuntimeError(f"{method}: {r['error']}")
                return r["result"]

            tid = call("Target.createTarget", url=url)["targetId"]
            try:
                sid = call("Target.attachToTarget", targetId=tid, flatten=True)["sessionId"]

                def js(expr):
                    r = call("Runtime.evaluate", sid, expression=expr,
                             awaitPromise=True, returnByValue=True)
                    if "exceptionDetails" in r:
                        raise RuntimeError(r["exceptionDetails"].get("text"))
                    return r["result"].get("value")

                for _ in range(60):
                    try:
                        if js(ready):
                            break
                    except RuntimeError:
                        pass  # контекст пересоздаётся, пока идёт навигация
                    time.sleep(1)
                else:
                    return None
                return work(js)
            finally:
                call("Target.closeTarget", targetId=tid)
    except Exception as e:
        print(f"  браузер: {url}: {e!r}", file=sys.stderr)
        return None


REVOLUT_LIST = """window.__NEXT_DATA__.props.pageProps.positions.map(p => ({
  id: p.id, text: p.text, where: (p.locations || []).map(l => l.name).join(', ')}))"""
REVOLUT_TEXTS = """(async slugs => {
  const d = window.__NEXT_DATA__, out = {};
  for (const s of slugs) {
    const r = await fetch(`/_next/data/${d.buildId}/${d.locale}/careers/position/${s}.json`);
    if (r.ok) out[s] = ((await r.json()).pageProps.position || {}).description || '';
  }
  return out })(%s)"""
REVOLUT_BATCH = 20   # карточек за один вызов: ответ CDP ждём не дольше двух минут


def revolut(host, described=()):
    """revolut.com целиком закрыт Cloudflare, пускает только браузер. Список —
    __NEXT_DATA__ страницы карьеры, там все вакансии, но без текста. Текст —
    JSON-маршрут Next.js на карточку, только у тех, у кого его ещё нет.
    Даты публикации Revolut не отдаёт."""
    def work(js):
        found = js(REVOLUT_LIST) or []
        slugs = {j["id"]: f"{title_slug(j['text'])}-{j['id']}" for j in found}
        url = lambda j: f"https://{host}/careers/position/{slugs[j['id']]}/"
        todo = [slugs[j["id"]] for j in found if url(j) not in described]
        texts = {}
        for i in range(0, len(todo), REVOLUT_BATCH):
            texts.update(js(REVOLUT_TEXTS % json.dumps(todo[i:i + REVOLUT_BATCH])) or {})
        return [(url(j), j["text"], j["where"], None, None, "",
                 plain_text(texts.get(slugs[j["id"]]))) for j in found] or None
    return in_browser(f"https://{host}/careers/", work)


def revolutpeople(s):
    """Revolut People. Ссылку API не отдаёт, она собирается из слага заголовка
    и id: revolutpeople.com/<tenant>/public/careers/position/<slug>-<id>.

    Локация — поле `name` каждой записи, а не `country`: у Elixi во всех
    вакансиях country=United Kingdom, хотя нанимают в Европе и ОАЭ. По country
    гео-отсев зарубил бы всё как британский онсайт."""
    d = get(f"https://{s}.revolutpeople.com/api/external/v2/postings")
    if not isinstance(d, list):
        return None
    out = []
    for j in d:
        title = j.get("title") or ""
        slug = title_slug(title)
        where = ", ".join(f"{l.get('name')} ({l.get('type')})"
                          for l in j.get("locations", []) if l.get("name"))
        # Карточка вакансии по API открывается, хотя та же страница на сайте
        # закрыта Cloudflare: текст и дату берём оттуда.
        card = get(f"https://{s}.revolutpeople.com/api/external/v2/postings/{j['id']}") or {}
        out.append((f"https://revolutpeople.com/{s}/public/careers/position/{slug}-{j['id']}",
                    title, where, posted(card.get("creation_date_time")), None, "",
                    plain_text(card.get("description"))))
    return out or None

def aristek(s):
    """WPGraphQL. Боевой сайт на Gatsby, список тянет с бекенда stage —
    так зашито в их же бандле, другого публичного адреса нет.

    В архиве 108 вакансий с 2022 года, все со статусом publish; открытые
    помечены флагом vacancyStatus, их четыре. Без этого фильтра в базу
    поехали бы сто мёртвых карточек."""
    out, after = [], "null"
    for _ in range(5):                    # 100 за запрос, пятой страницы хватит
        d = post_json(f"https://{s}/graphql", ua=BROWSER_UA, payload={"query": (
            "{vacancies(first:100,after:%s){pageInfo{hasNextPage endCursor}"
            "nodes{title slug date vacancyPageCustomFields"
            "{vacancyStatus location content{title text}}}}}" % after)})
        v = ((d or {}).get("data") or {}).get("vacancies")
        if not v:
            return None
        for j in v["nodes"]:
            f = j.get("vacancyPageCustomFields") or {}
            if not f.get("vacancyStatus"):
                continue
            # Ссылка из API ведёт на stage, кандидату нужен боевой адрес.
            # Поле content у самой записи пустое: текст разложен по секциям
            # ACF, заголовок секции склеиваем с телом.
            body = " ".join(" ".join(filter(None, (c.get("title"), c.get("text"))))
                            for c in f.get("content") or [])
            out.append((f"https://aristeksystems.com/career/{j['slug']}/",
                        j.get("title") or "", ", ".join(f.get("location") or []),
                        posted(j.get("date")), None, "", plain_text(body)))
        if not v["pageInfo"]["hasNextPage"]:
            break
        after = json.dumps(v["pageInfo"]["endCursor"])
    return out or None

EPAM_API = "https://careers.epam.com/api/jobs/v2/search/careers-i18n"
EPAM_SIZE = 50                        # size=100 сервер молча урезает до пятидесяти


def epam_page(s, **extra):
    q = {"lang": "en", "sortBy": "relevance;relocation=asc", "websiteLocale": "en-us",
         "size": EPAM_SIZE, **extra}
    d = get(f"{EPAM_API}?{urllib.parse.urlencode(q)}")
    return (d or {}).get("data")


def epam(s):
    """careers.epam.com: страница отдаёт первые десять вакансий из пяти тысяч,
    остальное тянет её же API. Слаг — название страны: отбирать всю EPAM смысла
    нет. Страна задаётся не именем, а id из фасетов, его берём из первого ответа.

    Раньше компания шла через `embedded`, и в базу уезжали favicon и логотипы
    со страницы — своей доски у EPAM нет, а скрейпер брал все ссылки подряд."""
    first = epam_page(s, **{"from": 0})
    if not first:
        return None
    cid = next((c["id"] for c in first["facets"]["country"]
                if str(c.get("key", "")).lower() == s.lower()), None)
    if not cid:
        return []                     # страна есть в реестре, вакансий в ней нет
    out = []
    for page in range(20):            # 50 за запрос; тысячи вакансий в одной стране нет
        d = epam_page(s, **{"from": page * EPAM_SIZE, "facets": f"country={cid}"})
        rows = (d or {}).get("jobs")
        if not rows:
            break
        for j in rows:
            where = ", ".join(c["name"] for c in j.get("country") or [] if c.get("name"))
            if str(j.get("vacancy_type") or "").lower() == "remote" and where:
                where = f"Remote: {where}"
            out.append((f"https://careers.epam.com{(j.get('seo') or {}).get('url', '')}",
                        j.get("name") or "", where, posted(j.get("created_at")),
                        None, "", plain_text(j.get("text") or j.get("description"))))
        if len(out) >= (d.get("total") or 0):
            break
    return out or None


ATL_JOB = re.compile(r'\{"sys":\{"id":"[^"]+"\},"fields":\{"applyUrl"')


def atlassian(s, described=None):
    """Atlassian поверх iCIMS. С 2026-12-17 /endpoint/careers/listings отдаёт
    пустой список, а вакансии зашиты JSON-ом в страницу all-jobs (блок
    careersGallery, записи Contentful). Даты и текста там нет. Текст — со
    страницы details/<id> между двумя кнопками «Apply for this job», только
    тем, у кого его ещё нет; described=None — разведка, карточек не качаем.
    Ссылка — applyUrl без mode=apply: под ней вакансии уже лежат в базе.

    Локации приходят в три колена с индексом и повтором страны
    («Bengaluru - India -   Bengaluru,  560071 India»); берём первые два
    и убираем дубль, иначе строка не лезет в карточку и мешает гео-отсеву."""
    page = get(f"https://{s}/company/careers/all-jobs", want_json=False)
    if not isinstance(page, str):
        return None
    dec, seen, out = json.JSONDecoder(), set(), []
    left = BREEZY_TEXT_MAX if described is not None else 0
    for m in ATL_JOB.finditer(page):
        try:
            j = dec.raw_decode(page, m.start())[0]["fields"]
        except ValueError:
            continue
        url = (j.get("applyUrl") or "").split("?")[0]
        if not url or url in seen:
            continue
        seen.add(url)
        places = []
        for loc in j.get("locations") or []:
            parts = [x.strip() for x in loc.split(" - ")[:2] if x.strip()]
            short = " - ".join(dict.fromkeys(parts))
            if short and short not in places:
                places.append(short)
        text = None
        if left and url not in described and j.get("id"):
            card = get(f"https://{s}/company/careers/details/{j['id']}", want_json=False)
            parts = card.split("Apply for this job</a>") if isinstance(card, str) else []
            text = plain_text(parts[1]) if len(parts) > 2 else None
            left -= 1
        out.append((url, j.get("title") or "", ", ".join(places[:4]), None, None, "", text))
    return out or None

# Класс бывает с префиксом Tailwind: TaxDome 2026-10-31 сменил на tw-stretched-link.
PF_JOB = re.compile(r'<a class="(?:tw-)?stretched-link[^"]*"[^>]*href="(?P<href>(?:/careers)?/v/[^"]+)"[^>]*>'
                    r'(?P<title>[^<]{3,100})</a>')


# У Авиасейлс в карточке сначала отдел, потом должность, и общий linked_jobs
# берёт за название первое — в базу уезжало «Ticket» вместо «Team Lead».
# Разворачивать общее правило нельзя: у Findev и RED Global порядок обратный.
# Имена классов тут от CSS-модулей, хвост после дефиса меняется при пересборке
# сайта — цепляемся за стабильную часть, «team-» и «title-».
AVIASALES_CARD = re.compile(
    r'href="(?P<href>/about/vacancies/\d+)"'
    r'(?:(?!</a>)[\s\S])*?class="[^"]*\btitle-[^"]*"[^>]*>(?P<title>[^<]{3,80})<')


# Рядом с карточками страница несёт свой же JSON состоянием приложения, и там
# у вакансии есть workPlace. Заполняет его работодатель редко — на 2026-10-13
# четыре вакансии из 23, — но «Удалённо» в оценке стоит дороже пустой строки.
AVIASALES_PLACE = re.compile(r'"id":(\d+),"position":.*?"workPlace":(null|"[^"]*")')


def aviasales(s):
    """Карточки на своей странице: отдел и должность отдельными блоками.
    Место работы — в JSON состояния, в вёрстке карточки его нет."""
    html = get(s, want_json=False)
    if not html:
        return None
    root = re.match(r"https?://[^/]+", s)
    # \u002F в JSON мешает регулярке читать url и слова с «/»
    places = {m.group(1): m.group(2).strip('"')
              for m in AVIASALES_PLACE.finditer(html.replace("\\u002F", "/"))
              if m.group(2) != "null"}
    out, seen = [], set()
    for m in AVIASALES_CARD.finditer(html):
        full = root.group(0) + m.group("href")
        if full in seen:
            continue
        seen.add(full)
        out.append((full, html_mod.unescape(m.group("title")).strip(),
                    places.get(full.rsplit("/", 1)[-1], ""), None))
    return page_text(out, s) if out else None


def manatal(slug):
    """careers-page.com — это Manatal, и у него открытый API со всем сразу:
    локация в location_display, текст в description, пагинация в next.

    Разбор вёрстки давал ни локации, ни экономии: за текстом адаптер лез на
    страницу каждой вакансии, то есть шестьдесят лишних запросов у Hivex."""
    out, url = [], f"https://www.careers-page.com/api/v1.0/c/{slug}/jobs/"
    for _ in range(20):
        d = get(url)
        if not isinstance(d, dict):
            break
        for j in d.get("results") or []:
            h = j.get("hash")
            if not h:
                continue
            out.append((f"https://www.careers-page.com/{slug}/job/{h}",
                        j.get("position_name", ""), j.get("location_display") or "",
                        None, None, "", plain_text(j.get("description"))))
        url = d.get("next")
        if not url:
            break
    return out or None


def peopleforce(s):
    """PeopleForce под своим доменом: careers.taxdome.com. Вакансии в вёрстке,
    по десять на страницу, локации на списке нет — только отдел.

    Общая витрина careers-page.com — другой движок, Manatal, и читается своим
    API: слаг там вида www.careers-page.com/<клиент>."""
    host = s.split("/")[0]
    if host.endswith("careers-page.com") and "/" in s:
        return manatal(s.split("/", 1)[1])
    out, seen = [], set()
    for page in range(1, 9):                   # у Hivex 60 вакансий по десять
        url = f"https://{s}?page={page}" if "/" in s else f"https://{s}/?page={page}"
        html = get(url, want_json=False)
        if not html:
            break
        # Своя вёрстка на поддомене (TaxDome) и общая на careers-page.com
        # (Hivex) отличаются классами ссылки — вторую забирает linked_jobs.
        found = [(m.group("href"), html_mod.unescape(m.group("title")).strip())
                 for m in PF_JOB.finditer(html)]
        if not found:
            found = [(r[0], r[1]) for r in linked_jobs(html, f"https://{host}")]
        fresh = 0
        for href, title in found:
            full = href if href.startswith("http") else f"https://{host}{href}"
            if full in seen:
                continue
            seen.add(full)
            fresh += 1
            # Текста в списке нет, страница вакансии — обычный HTML без JS.
            # Шапка и подвал попадают в текст вместе с вакансией: отделять их
            # пришлось бы под каждую из двух вёрсток, а модели они не мешают.
            out.append((full, title, "", None, None, "",
                        plain_text(get(full, want_json=False))))
        if not fresh:
            break
    return out or None


SF_PAGE = 10          # строк на странице выдачи SuccessFactors, менять нельзя
SF_PAGES = 80         # потолок обхода: 800 вакансий, у Vestas сейчас 631


SF_ROW = re.compile(r'<tr class="data-row">(.*?)</tr>', re.S)
SF_LINK = re.compile(r'href="(/job/[^"]+)"[^>]*class="jobTitle-link">(.*?)</a>', re.S)
SF_PLACE = re.compile(r'<span class="jobLocation"[^>]*>(.*?)</span>', re.S)
SF_DATE = re.compile(r'(\d{1,2} [A-Za-z]{3,4} \d{4})')
SF_TOTAL = re.compile(r'Results 1 to \d+ of (\d+)')


def sf_date(txt):
    """«11 Oct 2026» к ISO. Просим страницу на en_GB, иначе месяц датский."""
    # «Sept» вместо «Sep» — так SuccessFactors пишет сентябрь, и на нём
    # молча терялась дата у каждой шестой вакансии.
    txt = txt.replace("Sept ", "Sep ")
    try:
        return datetime.strptime(txt, "%d %b %Y").date().isoformat()
    except ValueError:
        return None


COMEET_ITEM = re.compile(r'<li class="comeet-position[^"]*".*?</li>', re.S)
COMEET_LINK = re.compile(r'comeet-position-name[^>]*>\s*<a href="([^"]+)"[^>]*>(.*?)</a>', re.S)
COMEET_META = re.compile(r'comeet-position-meta[^>]*>(.*?)</', re.S)


# Страница вакансии у Comeet — это страница всего сайта с меню и подвалом.
# Текст вакансии лежит в своих блоках, и брать надо именно их: иначе в описание
# уедет каталог лекарств MEDvidi на одиннадцать тысяч символов.
COMEET_PARTS = re.compile(
    r'comeet-position-(?:description|responsibilities|requirements)[^>]*>(.*?)'
    r'(?=<div class="comeet-position-|</div>\s*</div>)', re.S)
COMEET_TEXT_MAX = 40  # описаний за обход: у Medvidi шесть вакансий, запас на рост


def comeet_text(url):
    page = get(url, want_json=False)
    if not isinstance(page, str):
        return None
    return plain_text(" ".join(COMEET_PARTS.findall(page))) or None


def comeet(s, have_text=()):
    """Comeet через WordPress-плагин: вакансии уже вшиты в страницу, API не нужен.

    Слаг — адрес страницы без схемы (medvidi.com/careers/co/remote-eu/all).
    Ссылки в разметке протокол-относительные («//medvidi.com/...»), поэтому
    склеиваем через urljoin, иначе в базу уедет битый url. Текста вакансии на
    странице списка нет."""
    page = get(f"https://{s}", want_json=False)
    if isinstance(page, str) and "COMPANY_POSITIONS_DATA" in page:
        return comeet_hosted(page)
    if not page or "comeet-position" not in page:
        return None
    out, left = [], COMEET_TEXT_MAX
    for item in COMEET_ITEM.findall(page):
        link = COMEET_LINK.search(item)
        if not link:
            continue
        meta = COMEET_META.search(item)
        # Мета-строка «Remote EU · Full-time · Senior»: место, занятость, грейд.
        # Грейд из неё в заголовок не тащим — его читает оценка по тексту.
        place = (plain_text(meta.group(1)) if meta else "") or ""
        url = urllib.parse.urljoin(f"https://{s}", link.group(1))
        text = None
        if url not in have_text and left:
            text = comeet_text(url)
            left -= 1
        out.append((url, plain_text(link.group(2)) or "",
                    place.split("·")[0].strip(),
                    None, None, "", text))
    return out or None


MICRO1_API = "https://prod-api.micro1.ai/api/v1/job/portal"
MICRO1_PAGE = 100     # столько же просит их собственная страница
MICRO1_TEXT_MAX = 40  # описаний за обход: у micro1 сейчас 36 вакансий
MICRO1_DESC = re.compile(r'"job_description":"\$([0-9a-f]+)"')


def micro1_text(url):
    """Страница вакансии на Next.js: текст лежит во flight-потоке отдельным
    блоком, на который ссылается поле job_description."""
    page = get(url, want_json=False)
    if not isinstance(page, str):
        return None
    stream = "".join(
        chunk for m in re.finditer(r"self\.__next_f\.push\(\[1,(\".*?\")\]\)", page, re.S)
        for chunk in [json_loads(m.group(1))] if isinstance(chunk, str))
    ref = MICRO1_DESC.search(stream)
    if not ref:
        return None
    raw = stream.encode()
    for m in FLIGHT_BLOCK.finditer(raw):
        if m.group(1).decode() == ref.group(1):
            return plain_text(raw[m.end():m.end() + int(m.group(2), 16)].decode("utf8", "replace")) or None
    return None


def micro1(s, have_text=()):
    """micro1: свой портал без ATS. Список — POST в их API, тот же запрос, что
    шлёт страница micro1.ai/careers; текста в нём нет, только навыки и вилка.

    В выдаче бывают вакансии клиентов micro1 — берём только их собственные
    (is_micro1_account), иначе это ровно тот кадровый поток, что реестру не нужен."""
    out, left = [], MICRO1_TEXT_MAX
    for page in range(1, 11):
        d = post_json(f"{MICRO1_API}?page={page}&limit={MICRO1_PAGE}&keyword=",
                      {"action": "get_all_jobs",
                       "filters": {"type": ["EXTENDED", "CORE_TEAM"]}}, ua=BROWSER_UA)
        rows = d.get("data") if isinstance(d, dict) else None
        if not isinstance(rows, list):
            return out or None
        for j in rows:
            if not j.get("is_micro1_account") or not j.get("job_name"):
                continue
            url = (j.get("apply_url") or "").split("?")[0] or \
                f"https://jobs.micro1.ai/post/{j.get('job_id')}"
            place = (j.get("location_type") or "").capitalize()
            if j.get("location_name"):
                place = f"{j['location_name']}, {place}".strip(", ")
            pay = None
            year, hour = j.get("ideal_yearly_compensation"), j.get("ideal_hourly_rate")
            if isinstance(year, dict) and year.get("min"):
                pay = f"{year['min']:.0f}–{year.get('max') or year['min']:.0f} USD год"
            elif isinstance(hour, dict) and hour.get("min"):
                pay = f"{hour['min']:.0f}–{hour.get('max') or hour['min']:.0f} USD час"
            text = None
            if url not in have_text and left:
                text = micro1_text(url)
                left -= 1
            out.append((url, j["job_name"], place, posted(j.get("date_posted")), pay, "", text))
        if len(rows) < MICRO1_PAGE or page * MICRO1_PAGE >= (d.get("total") or 0):
            break
    return out or None


DEEL_TEXT_MAX = 40   # страниц вакансий за обход: у Deel их 231, текст дочитываем частями
DEEL_JOB = "https://jobs.deel.com/deel/job-details/{}/overview"


def deel(s, have_text=None):
    """Deel: своя витрина поверх Ashby, публичная доска Ashby у них пустая.
    Все вакансии лежат во flight-потоке www.deel.com/careers объектами
    attributes с ashby_id — без текста. Текст — schema.org на странице
    вакансии jobs.deel.com, только тем, у кого его ещё нет. have_text=None —
    разведка: страниц не качаем.

    Место работы — all_locations целиком: location_name называет одну страну
    из пяти, и вакансия «UK, Испания, Португалия» выглядела бы британской."""
    page = get("https://www.deel.com/careers/", want_json=False)
    if not isinstance(page, str):
        return None
    stream = "".join(
        chunk for m in re.finditer(r"self\.__next_f\.push\(\[1,(\".*?\")\]\)", page, re.S)
        for chunk in [json_loads(m.group(1))] if isinstance(chunk, str))
    dec, seen, out = json.JSONDecoder(), set(), []
    left = DEEL_TEXT_MAX if have_text is not None else 0
    for m in re.finditer(r'"attributes":\{', stream):
        try:
            j, _ = dec.raw_decode(stream, m.end() - 1)
        except ValueError:
            continue
        jid = j.get("ashby_id")
        if not jid or not j.get("title") or j.get("is_listed") is False or jid in seen:
            continue
        seen.add(jid)
        url = DEEL_JOB.format(jid)
        places = j.get("all_locations") or [j.get("location_name") or ""]
        place = " · ".join(p for p in places[:6] if p)
        pay = j.get("compensation_tier_summary") \
            if j.get("should_display_compensation_on_Job_board") else None
        text = None
        if left and url not in have_text:
            rows = jsonld_jobs(get(url, want_json=False) or "")
            text = rows[0][6] if rows and len(rows[0]) > 6 else None
            left -= 1
        out.append((url, j["title"].strip(), place, posted(j.get("ashby_published_date")),
                    (pay or "").replace("$$", "$") or None, "", text))
    # пустой поток — сменилась вёрстка, а не закрылись все вакансии разом
    return out or None


COMEET_DATA = re.compile(r'COMPANY_POSITIONS_DATA\s*=\s*(\[.*?\]);\s*\n', re.S)


def comeet_hosted(page):
    """Своя витрина Comeet (comeet.com/jobs/<компания>/<id>): все вакансии одним
    JSON в странице, текст в custom_fields — отдельных запросов не нужно.
    У TripleTen так лежат 288 вакансий, разметки comeet-position там нет."""
    m = COMEET_DATA.search(page)
    try:
        data = json.loads(m.group(1)) if m else None
    except ValueError:
        return None
    out = []
    for p in data or []:
        url = p.get("url_comeet_hosted_page") or p.get("url_active_page")
        if not url or p.get("is_internal"):
            continue
        loc = p.get("location") or {}
        where = ", ".join(x for x in (loc.get("city"), loc.get("name")) if x)
        if p.get("workplace_type") == "Remote":
            where = f"Remote: {where}" if where else "Remote"
        details = (p.get("custom_fields") or {}).get("details") or []
        text = plain_text(" ".join(f"{d.get('name') or ''}: {d.get('value') or ''}"
                                   for d in details if d.get("value")))
        out.append((url, (p.get("name") or "").strip(), where,
                    None, None, "", text or None))
    return out or None


ORACLE_SIZE = 50      # больше за раз ORC не отдаёт


ORACLE_TEXT_MAX = 60  # описаний за обход: у Posten Bring 23 вакансии, запас
                      # на доски покрупнее. Хвост дочитают следующие проходы


def oracle_text(host, site, jid):
    """Описание лежит в отдельном ресурсе, и finder там с кавычками внутри:
    ById;Id="2466",siteNumber=CX_1. Без кавычек ответ пустой."""
    d = get(f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
            f"?expand=all&onlyData=true&finder=ById;Id=%22{jid}%22,siteNumber={site}")
    it = ((d or {}).get("items") or [{}])[0]
    parts = [it.get(k) for k in ("ExternalDescriptionStr", "ExternalResponsibilitiesStr",
                                 "ExternalQualificationsStr")]
    return plain_text(" ".join(x for x in parts if x))


def oracle(s, have_text=()):
    """Oracle Recruiting Cloud: слаг — «хост/сайт», например
    fa-evem-saasfaprod1.fa.ocs.oraclecloud.com/CX_1.

    Отдаёт JSON без ключа, но пагинация странная: limit и offset едут внутри
    finder, а не отдельными параметрами. Текста вакансии в списке нет, он за
    отдельным запросом на каждую — как у SuccessFactors, не берём."""
    host, _, site = s.partition("/")
    if not site:
        return None
    out, total, left = [], None, ORACLE_TEXT_MAX
    for page in range(20):
        # Без expand список приходит пустым, а TotalJobsCount — настоящим:
        # молчаливая разница, на которой адаптер сначала вернул ноль вакансий.
        d = get(f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
                f"?onlyData=true&expand=requisitionList"
                f"&finder=findReqs;siteNumber={site},"
                f"limit={ORACLE_SIZE},offset={page * ORACLE_SIZE},sortBy=POSTING_DATES_DESC")
        items = (d or {}).get("items") or []
        if not items:
            break
        block = items[0]
        if total is None:
            total = block.get("TotalJobsCount") or 0
        reqs = block.get("requisitionList") or []
        if not reqs:
            break
        for j in reqs:
            jid = j.get("Id")
            url = f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{jid}/"
            # Текст дочитываем только тем, у кого его ещё нет в базе: он не
            # меняется, а запрос на вакансию стоит столько же, сколько страница
            text = None
            if url not in have_text and left:
                text = oracle_text(host, site, jid)
                left -= 1
            out.append((url, j.get("Title", ""),
                        j.get("PrimaryLocation") or j.get("PrimaryLocationCountry") or "",
                        posted(j.get("PostedDate")), None, "", text))
        if total and len(out) >= total:
            break
    return out or None


SF_TEXT_MAX = 150     # описаний за один обход: у Vestas 631 вакансия, и тянуть
                      # их все в один проход — полчаса запросов к одному хосту.
                      # Хвост дочитывается следующими обходами, по 150 за раз


def sf_texts(rows, have_text):
    """Дочитать текст вакансии со страницы: в выдаче списка его нет.

    have_text — адреса, у которых описание уже в базе. Без этого отсечения
    каждый обход заново качал бы все 631 страницу ради текста, который не
    меняется. Лимит на проход держит обход в минутах, а не в получасе."""
    left = SF_TEXT_MAX
    out = []
    for r in rows:
        if left and r[0] not in have_text:
            page = get(r[0], want_json=False)
            text = plain_text(page) if isinstance(page, str) else None
            if text and len(text) >= 300:
                r = r[:6] + (text,)
                left -= 1
        out.append(r)
    return out


def successfactors(s, have_text=()):
    """Карьерный сайт SAP SuccessFactors (RMK): выдача — обычная HTML-таблица
    по десять строк, пагинация через startrow.

    Слаг — хост целиком (careers.vestas.com). Текста вакансии в выдаче нет, он
    только на странице вакансии: качать 631 страницу ради описаний дороже, чем
    оценивать по заголовку и локации, поэтому описание пустое."""
    out, total = [], None
    for page in range(SF_PAGES):
        html_txt = get(f"https://{s}/search/?q=&sortColumn=referencedate"
                       f"&sortDirection=desc&startrow={page * SF_PAGE}&locale=en_GB",
                       want_json=False)
        if not html_txt:
            break
        if total is None:
            m = SF_TOTAL.search(html_txt)
            total = int(m.group(1)) if m else 0
        rows = SF_ROW.findall(html_txt)
        if not rows and page == 0 and not total:
            # Ни таблицы, ни счётчика: сайт переведён на новую выдачу, которая
            # рисует список скриптом из JSON. У Vestas так с 23.11.2026.
            return sf_unified(s, have_text)
        if not rows:
            break
        for row in rows:
            link = SF_LINK.search(row)
            if not link:
                continue
            place = SF_PLACE.search(row)
            date = SF_DATE.search(re.sub(r"<[^>]+>", " ", row))
            out.append((urllib.parse.urljoin(f"https://{s}", html_mod.unescape(link.group(1))),
                        plain_text(link.group(2)) or "",
                        plain_text(place.group(1)) if place else "",
                        sf_date(date.group(1)) if date else None,
                        None, "", None))
        if total and len(out) >= total:
            break
    if total and len(out) < total - SF_PAGE:
        # Выдача оборвалась на середине: страница не ответила или пришла без
        # строк. Неполный список сборщик принял бы за честный и закрыл бы всё,
        # что не успели пролистать, — у Vestas так закрылось и вернулось 534
        # вакансии за четыре часа. Лучше пропустить обход, чем закрыть живые.
        return None
    return sf_texts(out, have_text) or None


SF_API_PAGES = 150    # потолок новой выдачи: по 10 строк, у Vestas 866
# Порядок новой выдачи нестабилен при любой сортировке: вакансии с одинаковым
# ключом переезжают между страницами, одни приходят дважды, другие ни разу.
# У Vestas 09.12.2026 проход дал 809 разных из 828, четыре прохода вместе — все.
SF_API_SORTS = ("recent", "title", "relevance", None)


def sf_unified(s, have_text=()):
    """Новая выдача SuccessFactors: POST /services/recruiting/v1/jobs, JSON по
    десять вакансий, счётчик totalJobs. Даты публикации в ответе нет.

    Адрес собираем как в старой таблице — /job/<urlTitle>/<id>/: по нему
    открывается карточка с текстом, тот же sf_texts его и дочитывает.
    Не добрали до счётчика — листаем заново с другой сортировкой и объединяем."""
    out, have, total = [], set(), 0
    for sort in SF_API_SORTS:
        for page in range(SF_API_PAGES):
            body = {"keywords": "", "locale": "en_GB", "location": "", "pageNumber": page}
            if sort:
                body["sortBy"] = sort
            d = get(f"https://{s}/services/recruiting/v1/jobs", data=json.dumps(body).encode())
            if not isinstance(d, dict):
                break
            total = d.get("totalJobs") or total
            rows = [x.get("response") or {} for x in d.get("jobSearchResult") or []]
            if not rows:
                break
            for j in rows:
                if not j.get("id") or not j.get("urlTitle"):
                    continue
                # urlTitle приходит с «&amp;»: модель вернула бы адрес с «&» и не нашла вакансию
                url = f"https://{s}/job/{html_mod.unescape(j['urlTitle'])}/{j['id']}/"
                if url in have:
                    continue
                have.add(url)
                out.append((url, plain_text(j.get("unifiedStandardTitle") or "") or "",
                            "; ".join(j.get("jobLocationShort") or []), None, None, "", None))
            if total and len(have) >= total:
                break
        if total and len(have) >= total:
            break
    if not total or len(out) < total - SF_PAGE:
        # Как и в таблице: оборванный список закрыл бы непролистанные вакансии
        return None
    return sf_texts(out, have_text) or None


WD_SIZE = 20          # больше Workday за раз не отдаёт: на 50 отвечает 400
WD_PAGES = 50         # потолок: тысяча вакансий
WD_TEXT_MAX = 60      # карточек за обход, хвост дочитают следующие проходы


def workday(s, have_text=()):
    """Workday: слаг — «хост/сайт», например acronis.wd502.myworkdayjobs.com/acronis_careers.
    Арендатор — первая часть хоста, список — POST /wday/cxs/<арендатор>/<сайт>/jobs.

    В списке вместо места «8 Locations» и дата словами («Posted 3 Days Ago»).
    Страны, точная дата и текст — в карточке вакансии, отдельным запросом.
    Дочитываем её только для новых: у Acronis удалёнка в Португалии стоит
    восьмой в additionalLocations, по одному заголовку её не видно."""
    host, _, site = s.partition("/")
    site = re.sub(r"^[a-z]{2}-[A-Z]{2}/", "", site)   # локаль из ссылки, en-US/...
    if not site or ".myworkdayjobs.com" not in host:
        return None
    api = f"https://{host}/wday/cxs/{host.split('.')[0]}/{site}"
    out, total, left = [], 0, WD_TEXT_MAX
    for page in range(WD_PAGES):
        d = get(api + "/jobs", data=json.dumps({
            "limit": WD_SIZE, "offset": page * WD_SIZE,
            "searchText": "", "appliedFacets": {}}).encode())
        if not isinstance(d, dict):
            break
        # total честный только на первой странице, дальше Workday шлёт 0
        total = total or d.get("total") or 0
        rows = d.get("jobPostings") or []
        if not rows:
            break
        for j in rows:
            path = j.get("externalPath")
            if not path:
                continue
            url = f"https://{host}/en-US/{site}{path}"
            where, date, text = j.get("locationsText") or "", None, None
            if url not in have_text and left:
                left -= 1
                info = (get(api + path) or {}).get("jobPostingInfo") or {}
                places = [info.get("location")] + (info.get("additionalLocations") or [])
                where = "; ".join(p for p in places if p) or where
                date = posted(info.get("startDate"))
                text = plain_text(info.get("jobDescription") or "") or None
            out.append((url, (j.get("title") or "").strip(), where, date, None, "", text))
        if total and len(out) >= total:
            break
    if not total or len(out) < total - WD_SIZE:
        # Оборванный список закрыл бы непролистанные вакансии, как у SuccessFactors
        return None
    return out


def phenom(s):
    """Карьерный сайт на Phenom: список отдаёт виджет, и только POST-ом.

    Слаг — это хост целиком (careers.genmab.com): Phenom живёт на домене
    компании, общего поддомена у него нет. Ссылка ведёт сразу в ATS, куда
    принимают отклик, — у Genmab это Workday.

    Текста вакансии виджет не отдаёт, только тизер в пару строк. Склеиваем его
    с распознанными навыками: это заметно беднее полного описания, но оценка по
    одному заголовку слепа к стеку."""
    # Порядок выдачи у виджета плавает между запросами, и страницы идут
    # внахлёст: у Genmab из 139 строк прохода уникальных 124, а пятнадцать
    # пропавших сборщик закрывал до следующего обхода. Добираем повторными
    # проходами, пока уникальных адресов не станет totalHits.
    out, have, total = [], set(), 0
    for _ in range(PHENOM_PASSES):
        rows, total = phenom_pass(s)
        if rows is None:
            return None
        for r in rows:
            if r[0] and r[0] not in have:
                have.add(r[0])
                out.append(r)
        if not rows or len(have) >= total:
            break
    return out or None


def phenom_pass(s):
    """Один проход по страницам виджета: строки и totalHits. Строк None —
    листание оборвалось, и обход компании надо пропустить целиком."""
    out, seen, total = [], 0, 0
    for _ in range(PHENOM_PAGES):
        d = get(f"https://{s}/widgets", data=json.dumps({
            "lang": "en_global", "deviceType": "desktop", "country": "global",
            "pageName": "search-results", "ddoKey": "refineSearch", "from": seen,
            "size": PHENOM_SIZE, "jobs": True, "counts": True, "global": True,
            "siteType": "external", "keywords": "", "sortBy": "",
            "all_fields": ["country", "state", "city", "category"]}).encode())
        rs = (d or {}).get("refineSearch") or {}
        total = rs.get("totalHits") or total
        jobs = (rs.get("data") or {}).get("jobs") or []
        if not jobs:
            break
        for j in jobs:
            skills = ", ".join(j.get("ml_skills") or [])
            text = " ".join(x for x in (j.get("descriptionTeaser"), skills) if x)
            out.append((j.get("applyUrl", ""), j.get("title", ""),
                        j.get("cityStateCountry") or j.get("location") or "",
                        posted(j.get("postedDate") or j.get("dateCreated")),
                        None, "", text or None))
        seen += len(jobs)
        if seen >= total:
            break
    if seen < total - PHENOM_SIZE:
        # Оборвалось посреди листания — как у SuccessFactors: неполный список
        # закрыл бы непролистанные вакансии. Пропускаем обход целиком.
        return None, total
    return out, total


def hibob(s):
    """HiBob: <клиент>.careers.hibob.com. API без ключа, но без заголовка
    companyIdentifier отвечает 401. Текст и вилка в том же ответе."""
    d = get(f"https://{s}.careers.hibob.com/api/job-ad", headers={"companyIdentifier": s})
    if not isinstance(d, dict):
        return None
    out = []
    for j in d.get("jobAdDetails") or []:
        lo, hi = j.get("payTransparencyMinSalary"), j.get("payTransparencyMaxSalary")
        pay = f"{lo}–{hi or lo} {j.get('payTransparencySalaryCurrency') or ''}".strip() if lo else None
        place = ", ".join(x for x in (j.get("site"), j.get("workspaceType")) if x)
        text = " ".join(j.get(k) or "" for k in ("description", "responsibilities", "requirements"))
        out.append((f"https://{s}.careers.hibob.com/jobs/{j['id']}", j["title"].strip(), place,
                    (j.get("publishedAt") or "")[:10] or None, pay, None, plain_text(text)))
    return out


def hrmanager(s):
    """HR Manager (candidate.hr-manager.net), слаг — customer из адреса списка.
    Текста в ответе нет — его дочитывает page_text со страницы объявления."""
    d = get(f"https://api.hr-manager.net/JobPortal.svc/{s}/PositionList/json/")
    if not isinstance(d, dict):
        return None
    out = [(j["AdvertisementUrlSecure"], j["Name"].strip(),
            (j.get("PositionLocation") or {}).get("Name") or "", None)
           for j in d.get("Items") or [] if j.get("AdvertisementUrlSecure")]
    return page_text(out, "") if out else out


TALEO_JOB = re.compile(r'<a href="(?P<href>[^"]*viewRequisition\?[^"]*)"[^>]*>(?P<title>[^<]+)</a>')


def taleo(s):
    """Taleo Business Edition, слаг — адрес searchResults без схемы. Ссылки
    на вакансии — viewRequisition?…&rid=N, текст на её странице."""
    html = get(f"https://{s}", want_json=False)
    if not html:
        return None
    out, seen = [], set()
    for m in TALEO_JOB.finditer(html):
        href = html_mod.unescape(m.group("href"))
        if href not in seen:
            seen.add(href)
            out.append((href, html_mod.unescape(m.group("title")).strip(), "", None))
    return page_text(out, "") if out else out


def mygames(s):
    """MY.GAMES: список отдаёт JSON-RPC about.my.games, город — id из
    справочника careers_getFilters. Слаг — язык витрины (ru-RU): на en-US
    карточек нет."""
    rpc = lambda method: (post_json("https://about.my.games/api/jsonrpc",
                                    {"id": 1, "jsonrpc": "2.0", "method": method, "params": {}})
                          or {}).get("result")
    d = rpc("careers_getVacancies")
    if not d:
        return None
    towns = {t["id"]: t["name"] for t in (rpc("careers_getFilters") or {}).get("towns_list") or []}
    out = [(f"https://careers.my.games/{s}/{j['id']}", j["job_title"].strip(),
            towns.get(j.get("town_id"), ""), None) for j in d.get("vacancies") or []]
    return page_text(out, "") if out else out


def luxoft(s):
    """Luxoft: список страница берёт с /ajax/filter-jobs, слаг — его фильтр
    (country[]=Portugal). Без фильтра API режет на сотне."""
    d = get(f"https://career.luxoft.com/ajax/filter-jobs?{s}")
    if not isinstance(d, list):
        return None
    out = [(f"https://career.luxoft.com/jobs/{j['slug']}", j["title"].strip(),
            j.get("city") or j.get("country") or "", None) for j in d if j.get("slug")]
    return page_text(out, "") if out else out


SVITLA_API = "https://svitla.com/career/api/v1/jobs/public?page={}"


def svitla(s):
    """Svitla Systems: своя витрина svitla.com/career, SPA поверх открытого
    /career/api/v1/jobs/public — по 12 вакансий на страницу, с текстом.

    Место работы собрано из options (REMOTE, HYBRID, ONSITE) и стран: города
    там почти всегда «Any city», а страна бывает и «Europe» — для гейта это
    главное. Без режима «Argentina» выглядела бы офисом."""
    out, seen = [], set()
    for page in range(1, 40):
        d = get(SVITLA_API.format(page))
        if not isinstance(d, dict) or not d.get("items"):
            break
        for j in d["items"]:
            slug = j.get("slug")
            if not slug or slug in seen or j.get("status", "active") != "active":
                continue
            seen.add(slug)
            places = [c["city"]["name"] + ", " + c["city"].get("country", "")
                      for c in j.get("jobCities") or []
                      if (c.get("city") or {}).get("name") not in (None, "", "Any city")]
            countries = [c["country"]["name"] for c in j.get("jobCountries") or []
                         if (c.get("country") or {}).get("name")]
            mode = "/".join(o["name"].capitalize() for o in j.get("options") or []
                            if o.get("name"))
            where = "; ".join(places or countries)
            loc = " — ".join(x for x in (mode, where) if x)
            text = plain_text(" ".join(
                [j.get("fullDescription") or ""] +
                [f"<h3>{x.get('title') or ''}</h3>{x.get('singleColumnContent') or ''}"
                 f"{x.get('leftColumnContent') or ''}{x.get('rightColumnContent') or ''}"
                 for x in j.get("sections") or [] if not x.get("isHidden")]))
            out.append((f"https://svitla.com/career/job/{slug}",
                        (j.get("position") or "").strip(), loc,
                        posted(j.get("creationDate")), None, "", text))
        if page >= (d.get("pages") or 0):
            break
    return out or None


LISTEE_TEXT = ("aboutTeam", "whatToDo", "whatWeExpect", "whatElseCool")


def listee(s, described=None):
    """Listee: своя витрина career.listee-team.com, SPA на Vue поверх открытого
    /api/vacancies — в HTML вакансий нет. В списке только формат и города,
    текст — в карточке /api/vacancies/<слаг>, качаем его тем, у кого текста
    ещё нет; described=None — разведка, карточек не трогаем.

    Место — формат плюс города: «worldwide» в списке стоит и у гибрида,
    без формата он выглядел бы удалёнкой."""
    d = get(f"https://{s}/api/vacancies")
    if not isinstance(d, dict) or not isinstance(d.get("items"), list):
        return None
    out, left = [], BREEZY_TEXT_MAX if described is not None else 0
    for j in d["items"]:
        slug = j.get("slug")
        if not slug:
            continue
        url = f"https://{s}/vacancies/{slug}"
        where = ", ".join(x.capitalize() for x in j.get("locations") or [])
        loc = " — ".join(x for x in ((j.get("workFormat") or "").capitalize(), where) if x)
        text = None
        if left and url not in described:
            card = get(f"https://{s}/api/vacancies/{slug}")
            tr = card.get("translation") if isinstance(card, dict) else None
            if isinstance(tr, dict):
                text = plain_text("\n\n".join(tr.get(k) or "" for k in LISTEE_TEXT)) or None
            left -= 1
        out.append((url, (j.get("title") or "").strip(), loc, None, None, "", text))
    return out or None


ADAPTERS = {"ashby": ashby, "phenom": phenom, "successfactors": successfactors,
            "oracle": oracle, "workday": workday, "comeet": comeet, "greenhouse": greenhouse, "lever": lever,
            "smartrecruiters": smartrecruiters, "workable": workable,
            "recruitee": recruitee, "teamtailor": teamtailor, "pinpoint": pinpoint,
            "personio": personio,
            "bamboohr": bamboohr,
            "wordpress": wordpress,
            "revolutpeople": revolutpeople,
            "revolut": revolut,
            "aristek": aristek,
            "atlassian": atlassian,
            "epam": epam,
            "peopleforce": peopleforce,
            "aviasales": aviasales,
            "micro1": micro1,
            "breezy": breezy,
            "jazzhr": jazzhr,
            "deel": deel,
            "hibob": hibob,
            "hrmanager": hrmanager,
            "taleo": taleo,
            "mygames": mygames,
            "luxoft": luxoft,
            "svitla": svitla,
            "listee": listee}


def own_teamtailor(url):
    """Teamtailor на своём домене компании: careers.tryhackme.com — имени
    провайдера в адресе нет, а tryhackme.teamtailor.com отдаёт 404. Узнаём по
    JSON Feed на /jobs.json; пустой фид не в счёт, как и в переборе по имени."""
    host = urllib.parse.urlparse(url).netloc
    if not host or host.endswith(".teamtailor.com"):
        return None
    d = get(f"https://{host}/jobs.json")
    ok = (isinstance(d, dict) and str(d.get("version", "")).startswith("https://jsonfeed.org")
          and d.get("items"))
    return ("teamtailor", host) if ok else None


def discover(name, url):
    """(ats, slug) по ссылке, иначе перебором по имени. None — своя страница."""
    hit = from_url(url) or own_teamtailor(url)
    if hit:
        return hit
    for s in slug_variants(name):
        for ats in ("ashby", "greenhouse", "lever", "smartrecruiters", "workable",
                    "recruitee", "teamtailor", "pinpoint", "personio",
                    "bamboohr", "breezy"):
            # Пустая доска — не доказательство, что это та самая компания:
            # Workable заводит аккаунты под кучу имён, и Atlassian с Revolut
            # получили чужие. Для discovery годится только доска с вакансиями.
            if not ADAPTERS[ats](s):
                continue
            owner = board_owner(ats, s)
            if owner and not same_company(name, owner):
                log_skip(name, ats, s, owner)
                continue
            if demo_board(ats, s):
                log_skip(name, ats, s, "пробный аккаунт")
                continue
            # у Workable вакансии бывают под суффиксом: в реестр — найденный аккаунт
            return ats, _wk_suffix.get(s, s) if ats == "workable" else s
    return None


def log_skip(name, ats, slug, owner):
    print(f"  пропуск: {name} -> {ats}/{slug} принадлежит «{owner}»", file=sys.stderr)


# Третья группа — место работы. Имя продукта в company.name (Walt, Tribute) местом
# не является: раньше оно попадало в location, а «Remote» терялось.
JOB_IN_PAYLOAD = re.compile(
    r'\\"id\\":\\"(\d+)\\",\\"position\\":\\"([^"\\]{3,80})\\"'
    r'(?:,\\"location\\":\\"([^"\\]{0,60})\\")?')


ASSET = re.compile(r"\.(?:png|jpe?g|gif|svg|webp|ico|pdf)$", re.I)


def next_data(html):
    """__NEXT_DATA__ целиком: у BETBY вакансии лежат там списком с готовыми
    ссылками на внешний ATS."""
    m = re.search(r'id="__NEXT_DATA__"[^>]*>(\{.*?\})</script>', html, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
    except ValueError:
        return None
    found = []

    def walk(node):
        if isinstance(node, dict):
            title = node.get("title") or node.get("position") or node.get("name")
            link = node.get("link") or node.get("url") or node.get("applyUrl")
            # Логотип тоже лежит парой name/url: у Scentbird «Logo Black.png» со
            # ссылкой на CDN, подпись в ней меняется — каждый обход новая «вакансия».
            if (isinstance(title, str) and isinstance(link, str) and link.startswith("http")
                    and not ASSET.search(title) and not ASSET.search(link.split("?")[0])):
                # Текст лежит рядом с заголовком: у BETBY сама карточка ведёт на
                # Sage HR за Cloudflare, и описание оттуда уже не достать.
                found.append((link, title.strip(), str(node.get("location") or
                                                       node.get("city") or "")[:60],
                              None, None, None,
                              plain_text(next((t for t in (node.get("content"), node.get("description"))
                                               if isinstance(t, str)), None))))
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(data)
    return found or None


# Вакансия как обычная ссылка на свой же сайт: /careers/7928089, /jobs/1234.
# Внутри ссылки название и локация отдельными кусками текста.
# Ссылка-кандидат: в пути есть «карьерный» сегмент. Что в хвосте — решает
# job_id_like: одной регуляркой это не выражается без ложных срабатываний.
# Окно тела 2000: у Findev карточка с грейдом и списком стран, и на 600 из
# восьми вакансий читались три; у Software Country список из 12 навыков,
# и даже без пробелов между тегами две карточки длиннее 1200.
# BrioHR (boards.briohr.com/<доска>/details/<24 hex>) карьерного слова в пути
# не держит вовсе — «details» берём только с id-хвостом, его проверит job_id_like.
LINKED_JOB = re.compile(
    r'<a[^>]+href="(?P<href>[^"]*/(?:[\w-]+-)?(?:careers?|jobs?|karriere|vacanc\w*|open-positions|positions?|details)/'
    r'[^"]*)"[^>]*>(?P<body>.{0,2000}?)</a>', re.S)
SEPARATORS = {"—", "-", "–", "·", "|", ",", ""}


# Ступень 3г: на своей странице только заголовок и кнопка «Apply now» на
# внешний ATS. Так устроен Surfe: текст ссылки бесполезен, название вакансии
# стоит в ближайшем заголовке перед ней. Хосты перечислены явно — ловить любой
# /apply/ значит собирать кнопки «откликнуться» со всего сайта.
APPLY_HOSTS = r"app\.dover\.com"
APPLY_LINK = re.compile(
    r"<h[1-4][^>]*>(?P<title>[^<]{3,80})</h[1-4]>"
    r"(?:(?!<h[1-4])[\s\S]){0,800}?"
    r'href="(?P<href>https://(?:' + APPLY_HOSTS + r')/apply/[^"]+)"')


LD_JSON = re.compile(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', re.S)


def ld_remote(j):
    """Для удалённой вакансии правда — не адрес офиса, а страны, из которых
    берут. У SDG в jobLocation стоит Лимасол, а нанимают в семи странах."""
    req = j.get("applicantLocationRequirements") or []
    if isinstance(req, dict):
        req = [req]
    names = [r.get("name") for r in req if isinstance(r, dict) and r.get("name")]
    return "Remote: " + ", ".join(names[:6]) if names else ""


def jsonld_jobs(html):
    """Ступень 3, стандартный случай: сайт публикует вакансии разметкой
    schema.org. Текст и дата лежат там же — дочитывать страницы не нужно."""
    out = []
    for block in LD_JSON.findall(html):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        for j in (data if isinstance(data, list) else [data]):
            if not isinstance(j, dict) or j.get("@type") != "JobPosting" or not j.get("url"):
                continue
            where = tt_place({"_jobposting": j})
            if not where or j.get("jobLocationType") == "TELECOMMUTE":
                where = ld_remote(j) or where
            out.append((j["url"], (j.get("title") or "").strip(), where,
                        posted(j.get("datePosted")), None, "",
                        plain_text(j.get("description"))))
    return out


def apply_links(html):
    out, seen = [], set()
    for m in APPLY_LINK.finditer(html):
        href = m.group("href")
        if href in seen:
            continue
        seen.add(href)
        out.append((href, html_mod.unescape(m.group("title")).strip(), "", None))
    return out


# Ступень 3д: Next.js App Router держит данные не в __NEXT_DATA__, а в потоке
# self.__next_f — JSON там экранирован дважды. У Kake вакансии лежат в блоке
# jobsList; вместо разбора всего потока выбираем тройки полей напрямую.
# Локация у них не указана вовсе, ближайшее к ней — timezone (GMT-6).
FLIGHT_JOB = re.compile(
    r'\\"id\\":\\"(?P<id>[0-9a-f-]{36})\\",'
    r'\\"title\\":\\"(?P<title>[^\\]{3,100})\\",'
    r'\\"timezone\\":\\"(?P<tz>[^\\]{0,20})\\"')


# Текст вакансии в потоке лежит отдельной строкой «<ref>:T<длина>,<html>», а в
# карточке стоит только ссылка на неё: "requirementsHtml":"$19". Длина задана в
# байтах — у Kake в тексте неразрывные пробелы, и по символам конец уезжает.
FLIGHT_BLOCK = re.compile(rb"([0-9a-f]+):T([0-9a-f]+),")
# [^{] держит поиск внутри одной карточки: с точкой он перескакивал на соседнюю
# и привязывал к вакансии чужой текст.
FLIGHT_REF = re.compile(r'"id":"([0-9a-f-]{36})"[^{]{0,600}?"requirementsHtml":"\$([0-9a-f]+)"')


def json_loads(text):
    try:
        return json.loads(text)
    except ValueError:
        return None


def flight_texts(html):
    """id вакансии -> её текст. Пусто, если поток устроен иначе."""
    stream = "".join(
        chunk for m in re.finditer(r"self\.__next_f\.push\(\[1,(\".*?\")\]\)", html, re.S)
        for chunk in [json_loads(m.group(1))] if isinstance(chunk, str))
    if not stream:
        return {}
    raw = stream.encode()
    blocks = {m.group(1).decode(): raw[m.end():m.end() + int(m.group(2), 16)].decode("utf8", "replace")
              for m in FLIGHT_BLOCK.finditer(raw)}
    return {jid: plain_text(blocks[ref])
            for jid, ref in FLIGHT_REF.findall(stream) if ref in blocks}


def flight_jobs(html, url):
    """Ссылка собирается как <корень>/<id>: у Kake карточка живёт на /jobs/<id>."""
    root = re.match(r"https?://[^/]+(?:/[^/?#]+)*", url)
    if not root:
        return []
    base = root.group(0).rstrip("/")
    texts = flight_texts(html)
    out, seen = [], set()
    for m in FLIGHT_JOB.finditer(html):
        if m.group("id") in seen:
            continue
        seen.add(m.group("id"))
        out.append((f"{base}/{m.group('id')}", html_mod.unescape(m.group("title")),
                    m.group("tz"), None, None, "", texts.get(m.group("id"))))
    return out


NOTION_JOB = re.compile(
    r'https://[a-z.-]*notion\.(?:com|so|site)/(?:p/)?(?:[A-Za-z0-9-]+/)?'
    r'(?P<slug>[A-Za-z0-9-]+?)-(?P<id>[0-9a-f]{32})')


def notion_jobs(html):
    """Ступень 3в: вакансия — страница в Notion. Так устроен Podscribe: на
    карьерной странице только ссылки в app.notion.com, своих карточек нет.
    Заголовок берём из слага, он же заголовок страницы."""
    out, seen = [], set()
    for m in NOTION_JOB.finditer(html):
        if m.group("id") in seen:
            continue
        seen.add(m.group("id"))
        out.append((m.group(0), m.group("slug").replace("-", " "), "", None))
    return out


def job_id_like(href):
    """Последний сегмент пути похож на id вакансии, а не на раздел сайта.

    Форматов три: голые цифры (/jobs/123456), слаг с числовым хвостом у Findev
    (senior-java-developer-storm-4256535) и буквенно-цифровой код у careers-page
    и RED Global (3W39VW58, 8qTvhsLE). Общее у них — цифра в сегменте, которой
    нет у разделов вроде /careers/about или /career/open-positions/filter."""
    path = href.split("?")[0].split("#")[0].rstrip("/")
    if "/apply/" in path:        # у RED Global та же вакансия ещё и как «Apply now»
        return False
    # Zoolatech: /career/vacancies/data-engineer-data-other-central-europe-263814-1.html —
    # расширение отбрасываем, а за id бывает номер копии той же вакансии в другом регионе.
    seg = re.sub(r"\.html?$", "", path.rsplit("/", 1)[-1])
    if not re.fullmatch(r"[A-Za-z0-9_-]{4,120}", seg) or not re.search(r"\d", seg):
        return False
    # Слаг без числового хвоста — это раздел: /jobs/web3-developer-2024-guide.
    return "-" not in seg or bool(re.search(r"-\d{4,}(?:-\d{1,2})?$", seg))


def linked_jobs(html, url, is_job=job_id_like):
    """Ступень 3, общий случай: сайт сам перечисляет вакансии ссылками.
    Так устроена Xata — доска у неё на Teamtailor, но публичного фида нет,
    зато собственная страница читается без всякого API."""
    root = re.match(r"https?://[^/]+", url)
    if not root:
        return []
    out, seen = [], set()
    # MODSEN: внутри каждой ссылки блок <style>, и она не влезала в окно 1200.
    # С 14.12 блоков нет, но атрибуты style и class раздувают карточку до 1443.
    html = re.sub(r"<style[^>]*>.*?</style>", "", html, flags=re.S)
    html = re.sub(r"""\s(?:style|class)=(?:"[^"]*"|'[^']*')""", "", html)
    # Software Country: в карточке список навыков, каждый с отступами в три
    # строки. Пустые промежутки между тегами всё равно выбрасываются ниже,
    # окно должно тратиться на текст, а не на пробелы.
    html = re.sub(r">\s+<", "><", html)
    for m in LINKED_JOB.finditer(html):
        parts = [t.strip() for t in re.split(r"<[^>]+>", m.group("body"))]
        parts = [t for t in parts if t not in SEPARATORS]
        # порядковый номер карточки «01/» перед названием (Wisebits) — не название
        while len(parts) > 1 and re.fullmatch(r"\d{1,3}[./)]?|/", parts[0]):
            parts.pop(0)
        # Plus8Soft: «Sales Development Representative (SDR» и «)» в соседних
        # <span> — закрывающая скобка с иконкой стрелки не должна стать локацией
        glued = []
        for t in parts:
            if glued and re.fullmatch(r"[)\]».,:;!?]+", t):
                glued[-1] += t
            else:
                glued.append(t)
        parts = glued
        if not parts:
            continue
        href = m.group("href").strip()     # Azur Games: «…/middle-go-developer/ »
        if not is_job(href):
            continue
        head = re.search(r"<h[1-4][^>]*>([^<]{3,120})</h[1-4]>", m.group("body"))
        if head and head.group(1).strip() != parts[0]:
            # карточка целиком в ссылке, а над заголовком тег «Engineering · 100%
            # Remote» (Leadnodes): название — заголовок, хвост — «View position →»
            parts = [head.group(1).strip()]
        if is_cta(parts[0]):             # «Apply» у CVAT, «Show more» у Mr Bit
            head = re.findall(r"<h[1-4][^>]*>([^<]{3,120})</h[1-4]>", html[max(0, m.start() - 3000):m.start()])
            seg = href.split("?")[0].split("#")[0].rstrip("/").rsplit("/", 1)[-1]
            if head:
                parts = [head[-1].strip()]
            elif re.fullmatch(r"[A-Za-z]+(?:[-_][A-Za-z0-9]+)+", seg):
                # Forrards (Webflow): название в <div>, в ссылке только «Apply Now» —
                # слаг /career/azure-devops-engineer честнее кнопки
                parts = [re.sub(r"[-_]+", " ", seg).capitalize()]
            # иначе как было: «Learn more» у Boosty Labs, слаг businessanalyst3
        if len(parts) > 1 and is_cta(parts[-1]):
            parts.pop()                  # «View role →» у Conveyor Finance — не локация
        full = href if href.startswith("http") else root.group(0) + href
        if full in seen:                 # одна вакансия часто и в списке, и в JSON страницы
            continue
        seen.add(full)
        out.append((full, parts[0], parts[-1] if len(parts) > 1 else "", None))
    return out


# Вакансия слагом без id: /vacancy/qa-lead у Huntflow, /job/devops-engineer у
# Webflow, /jobs/legal_counsel. Слаг стоит прямо под «карьерным» сегментом,
# но там же живут и разделы сайта — их отсекает NOT_JOBS.
# Valor Software кладёт слаг на уровень глубже: /careers/openings/python-developer.
SLUG_JOB = re.compile(r"/(?:[\w-]+-)?(?:careers?|jobs?|karriere|vacanc\w*|positions?)/(?:openings/)?"
                      r"[A-Za-z0-9_-]{2,80}/?$")
NOT_JOBS = {"about", "about-us", "all", "apply", "benefits", "culture", "faq", "how-we-work",
            "internship", "internships", "join-our-team", "join-us", "life", "open-positions",
            "openings", "privacy-notice", "search", "students", "talent-development", "team",
            "vacancies", "values"}
CTA = {"apply", "apply now", "show more", "read more", "learn more", "details", "view job",
       "подробнее", "откликнуться"}


def is_cta(text):
    """Текст кнопки, а не данные карточки: «Apply Now», «View role →», «View details»."""
    t = re.sub(r"[\s→›»>↗+]+$", "", text).strip().lower()
    return t in CTA or bool(re.fullmatch(r"view(?: \w+)?", t))


def slug_job(href):
    path = href.split("?")[0].split("#")[0]
    return (bool(SLUG_JOB.search(path))
            and path.rstrip("/").rsplit("/", 1)[-1].lower() not in NOT_JOBS)


def slug_jobs(html, url, least=2):
    """Последняя ступень разбора: слаги берутся, только если ничто другое на
    странице вакансий не нашло. Иначе у Kake, которую читает flight_jobs,
    сменились бы адреса всех 63 вакансий.

    ponytail: при разведке одиночная ссылка-слаг чаще пункт меню, чем
    вакансия, поэтому нужно хотя бы две. У компании, уже заведённой как
    embedded, страница проверена — там хватает одной: у A-Players из двух
    вакансий осталась одна, и доска стала «пустой», а закрытая висела открытой."""
    rows = linked_jobs(html, url, slug_job)
    return rows if len(rows) >= least else []


# Dover отдаёт пустую оболочку SPA, а карточку — своим API, без ключа.
# Путь подсмотрен в их же openapi-бандле: /apply/<клиент>/<id> ведёт сюда.
DOVER_JOB = re.compile(r"app\.dover\.com/apply/[^/]+/([0-9a-f-]{36})")


def dover_job(url):
    """(локация, текст) по ссылке на Dover. (None, None), если это не он."""
    m = DOVER_JOB.search(url)
    if not m:
        return None, None
    d = get(f"https://app.dover.com/api/v1/inbound/application-portal-job/{m.group(1)}")
    if not isinstance(d, dict):
        return None, None
    where = ", ".join(dict.fromkeys(
        l.get("name") for l in d.get("locations") or [] if l.get("name")))
    remote = any(l.get("location_type") == "REMOTE" for l in d.get("locations") or [])
    if remote and where:
        where = f"Remote: {where}"
    return where or None, plain_text(d.get("user_provided_description"))


def page_text(rows, listing):
    """Дочитать текст тем вакансиям, у которых его нет: страница вакансии —
    обычный HTML, и целиком она годится не хуже вырезанного куска.

    Только для известной компании, не при разведке: там половина «вакансий» —
    случайные ссылки, и запрос на каждую обошёлся бы дороже находки."""
    out = []
    for r in rows:
        r = tuple(r) + (None,) * (7 - len(r))
        if not r[6] and r[0] and r[0].startswith("http") and r[0].rstrip("/") != listing.rstrip("/"):
            where, text = dover_job(r[0])
            if where and not r[2]:
                r = r[:2] + (where,) + r[3:]
            if not text:
                page = get(r[0], want_json=False)
                text = plain_text(page) if isinstance(page, str) else None
            # ponytail: порог в 300 символов отсекает оболочку SPA («You need to
            # enable JavaScript»), какую отдаёт Dover у Surfe. Пустое поле честнее
            # мусора: по нему видно, что текста нет. Понадобится тоньше — смотреть
            # на долю букв в строке, а не на длину.
            r = r[:6] + (text if text and len(text) >= 300 else None,)
        out.append(r)
    return out


def embedded(url, with_text=False):
    """Ступень 3: вакансии лежат в HTML, а не в API. Так устроены top.co
    (свой формат), betby.com (__NEXT_DATA__) и xata.io (ссылки на свой сайт)."""
    html = get(url, want_json=False)
    if not html:
        return None
    base = url.rstrip("/")
    # «$undefined» — маркер Next.js для пустого поля, не место работы.
    out = [(f"{base}/{jid}", title.strip(), "" if place.startswith("$") else place.strip(), None)
           for jid, title, place in JOB_IN_PAYLOAD.findall(html)]
    rows = (out or jsonld_jobs(html) or next_data(html) or linked_jobs(html, url)
            or notion_jobs(html) or apply_links(html) or flight_jobs(html, url)
            or slug_jobs(html, url, 1 if with_text else 2))
    # Адрес из href приходит как в HTML: «&amp;» вместо «&». Такая ссылка ведёт
    # не туда, а модель возвращает её уже раскодированной — паспорт и оценка
    # не находили свою вакансию и запрашивались заново каждый проход.
    # Название и место тоже: у A-Players висело «Data &amp; Marketing Analyst».
    rows = [(*(html_mod.unescape(x or "") for x in r[:3]), *r[3:]) for r in rows or []] or rows
    return page_text(rows, url) if rows and with_text else rows


def diagnose(ats, slug, url):
    """Почему не ответило. Один запрос, только при неудаче: код говорит
    больше, чем факт молчания — 403 это Cloudflare, 404 сменившийся slug."""
    probe = {"ashby": f"https://api.ashbyhq.com/posting-api/job-board/{slug}",
             "greenhouse": f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs",
             "lever": f"https://api.lever.co/v0/postings/{slug}?mode=json",
             "smartrecruiters": f"https://api.smartrecruiters.com/v1/companies/{slug}/postings",
             "workable": f"https://apply.workable.com/api/v1/widget/accounts/{slug}",
             "recruitee": f"https://{slug}.recruitee.com/api/offers/",
             "teamtailor": f"https://{slug}.teamtailor.com/jobs.json",
             "pinpoint": f"https://{slug}.pinpointhq.com/postings.json",
             "bamboohr": f"https://{slug}.bamboohr.com/careers/list",
             "breezy": f"https://{slug}.breezy.hr/json"}.get(ats, url)
    if not probe:
        return "нет адреса для проверки"
    until = banned(probe)
    if until:
        return "HTTP 429, бан до " + datetime.fromtimestamp(until, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    try:
        urllib.request.urlopen(urllib.request.Request(probe, headers=UA), timeout=TIMEOUT).read()
        return "ответ есть, но разобрать не удалось — возможно, сменился формат"
    except urllib.error.HTTPError as e:
        return f"HTTP {e.code}"
    except Exception as e:
        return type(e).__name__


def page_hash(url):
    """Ступень 4: хеш текста без тегов. Не 'новая вакансия', а 'страница изменилась'."""
    html = get(url, want_json=False)
    if not html:
        return None
    # Комментарий убираем до тегов: внутри него бывает своя разметка
    # («<!--[if IE]><div>…»), и тогда от него остаётся хвост «-->» в тексте.
    txt = re.sub(r"<!--.*?-->", " ", html, flags=re.S)
    txt = re.sub(r"<script.*?</script>|<style.*?</style>", " ", txt, flags=re.S)
    txt = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", txt))
    return hashlib.md5(txt.encode()).hexdigest()


# --- база -------------------------------------------------------------------

def db():
    return storage.connect()


def collect(name, url, cache, known=(), described=()):
    """Один поток на компанию. Соединение SQLite между потоками не живёт, поэтому
    известные ats/slug и адреса известных вакансий читаются заранее. Discovery
    сюда не входит: Workable режет параллельные запросы, и компания молча
    теряется."""
    ats, slug = cache.get(name, (None, None))
    if ats == "embedded":
        return name, ats, slug, embedded(url, with_text=True) or [], None
    if ats == "wordpress":
        return name, ats, slug, wordpress(slug, known), None
    if ats == "successfactors":
        return name, ats, slug, successfactors(slug, described), None
    if ats == "oracle":
        return name, ats, slug, oracle(slug, described), None
    if ats == "workday":
        return name, ats, slug, workday(slug, described), None
    if ats == "comeet":
        return name, ats, slug, comeet(slug, described), None
    if ats == "micro1":
        return name, ats, slug, micro1(slug, described), None
    if ats == "breezy":
        return name, ats, slug, breezy(slug, described), None
    if ats == "jazzhr":
        return name, ats, slug, jazzhr(slug, described), None
    if ats == "deel":
        return name, ats, slug, deel(slug, described), None
    if ats == "listee":
        return name, ats, slug, listee(slug, described), None
    if ats == "atlassian":
        return name, ats, slug, atlassian(slug, described), None
    if ats == "workable":
        return name, ats, slug, workable(slug, probe=False), None
    if ats == "revolut":
        return name, ats, slug, revolut(slug, described), None
    if ats:
        # None (доска не ответила) не схлопывать в []: иначе 429 от Workable
        # попадает в отчёт как «доска вернула пустой список» и diagnose молчит
        return name, ats, slug, ADAPTERS[ats](slug), None
    jobs = embedded(url)          # вакансии внутри страницы — ступень 3
    if jobs:
        return name, "embedded", url, jobs, None
    host = urllib.parse.urlparse(url).netloc
    jobs = wordpress(host, known) if host else None   # ступень 3б: WP REST API сайта
    if jobs:
        return name, "wordpress", host, jobs, None
    return name, None, None, None, page_hash(url)


def collect_safe(name, url, cache, known=(), described=()):
    """Исключение в одном потоке пула ex.map отдаёт наружу и уносит весь обход:
    2026-12-22 одна вакансия Djinni с адресом списком сутки держала без сбора
    все 312 компаний. Сбой одной компании — её ответ None: доска не ответила,
    причину запишет diagnose, вакансии не закрываются."""
    try:
        return collect(name, url, cache, known, described)
    except Exception as e:
        print(f"{name}: {e!r}", file=sys.stderr)
        ats, slug = cache.get(name, (None, None))
        return name, ats, slug, None, None


# Бот перезапускается чаще, чем доски обновляются: сборщик стартует вместе с ним
# и гонит весь реестр заново. Компанию, проверенную недавно, пропускаем.
# Строго меньше интервала обхода (4 часа), иначе плановый запуск сочтёт свежим
# всё, что проверил предыдущий, и пройдёт вхолостую.
FRESH_HOURS = 3

# Доска отдаёт пустой список дольше этого срока — значит, вакансий там правда
# нет, и оставшиеся открытыми закрываем. Короче нельзя: разовый пустой ответ
# API случается, а вернувшаяся вакансия хоть и откроется снова, но уже без
# своей истории в сводке.
EMPTY_CLOSE_DAYS = 2


def rediscover_due(name, checked_at, now=None):
    """Компанию без доски перебором по ATS ищем сразу после добавления, а потом
    раз в неделю, в свой день, первым обходом этого дня. Каждый обход перебирал
    все 60 таких компаний: до девяти 404 у Workable на каждую, и 2026-12-04
    Workable закрыл 429 «too many requests for resources that do not exist»
    все настоящие доски на нём."""
    if not checked_at:
        return True
    now = now or datetime.now(timezone.utc)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")
    return zlib.crc32(name.encode()) % 7 == now.weekday() and checked_at < midnight


def run(only=None):
    """only — подстрока имени: гонять весь реестр ради одной компании незачем.
    По имени окно свежести не действует — явная просьба важнее экономии."""
    conn = db()
    companies = registry_db(conn)
    now = storage.now()
    skipped = 0
    if only:
        companies = [c for c in companies if only.lower() in c[0].lower()]
    else:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=FRESH_HOURS)).isoformat(timespec="seconds")
        fresh = {n for (n,) in conn.execute(
            "SELECT name FROM companies WHERE checked_at > ?", (cutoff,))}
        skipped = sum(1 for c in companies if c[0] in fresh)
        companies = [c for c in companies if c[0] not in fresh]
    cache = {n: (a, s) for n, a, s in conn.execute(
        "SELECT name, ats, slug FROM companies WHERE ats IS NOT NULL")}
    known = {u for (u,) in conn.execute("SELECT url FROM jobs")}
    described = {u for (u,) in conn.execute(
        "SELECT url FROM jobs WHERE description IS NOT NULL AND description <> ''")}
    checked = dict(conn.execute("SELECT name, checked_at FROM companies"))
    # discovery последовательно и один раз на компанию: параллельно ATS отдают 429
    for name, url in companies:
        if name not in cache and (only or rediscover_due(name, checked.get(name))):
            found = discover(name, url)
            if found:
                cache[name] = found
            time.sleep(0.3)
    with ThreadPoolExecutor(max_workers=5) as ex:
        results = list(ex.map(lambda c: collect_safe(c[0], c[1], cache, known, described), companies))

    new, changed, stats, closed, to_diagnose = [], [], [], [], []
    reopened = 0
    empty_cutoff = (datetime.now(timezone.utc)
                    - timedelta(days=EMPTY_CLOSE_DAYS)).isoformat(timespec="seconds")
    for (name, url), (_, ats, slug, jobs, phash) in zip(companies, results):
        # last_ok — последний непустой ответ доски; читать до UPDATE ниже
        row = conn.execute("SELECT last_ok FROM companies WHERE name=?", (name,)).fetchone()
        last_ok = row[0] if row else None
        # added_by/added_at только при вставке: обход не должен переписывать,
        # кто завёл компанию. DO UPDATE их намеренно не трогает.
        conn.execute("INSERT INTO companies(name,page_url,ats,slug,checked_at,added_by,added_at) "
                     "VALUES(?,?,?,?,?,'collector',?) "
                     "ON CONFLICT(name) DO UPDATE SET ats=excluded.ats, slug=excluded.slug, "
                     "checked_at=excluded.checked_at", (name, url, ats, slug, now, now))
        if ats:
            if jobs:
                conn.execute("UPDATE companies SET last_ok=?, last_count=?, last_error=NULL "
                             "WHERE name=?", (now, len(jobs), name))
            else:
                # diagnose ходит в сеть, и внутри открытой транзакции это держало
                # бы блокировку записи до 15 секунд на каждую молчащую доску.
                # Откладываем на после коммита, сюда пишем только счётчик.
                if jobs == []:
                    why = "доска вернула пустой список"
                else:
                    why, to_diagnose = None, to_diagnose + [(name, ats, slug, url)]
                conn.execute("UPDATE companies SET last_count=?, last_error=? WHERE name=?",
                             (0, why, name))
        if ats is None:
            old = conn.execute("SELECT hash FROM pages WHERE url=?", (url,)).fetchone()
            if phash and (not old or old[0] != phash):
                if old:
                    changed.append((name, url))
                conn.execute("INSERT INTO pages(url,hash,checked_at) VALUES(?,?,?) "
                             "ON CONFLICT(url) DO UPDATE SET hash=excluded.hash, checked_at=excluded.checked_at",
                             (url, phash, now))
            stats.append((name, "страница", 0))
            continue
        fresh = 0
        for row in jobs or []:
            j_url, title, loc = row[0], row[1], row[2]
            pub = row[3] if len(row) > 3 else None
            pay = row[4] if len(row) > 4 else None
            who = row[5] if len(row) > 5 else None
            # Текст вакансии: многие ATS отдают его в том же ответе, что и список.
            # Оценка по одним заголовку и локации слепа к стеку и требованиям.
            desc = row[6] if len(row) > 6 else None
            if not j_url:
                continue
            cur = conn.execute("INSERT OR IGNORE INTO jobs(url,company,title,location,source,first_seen,posted,salary,contact,dedup,description) "
                               "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                               (j_url, name, title, loc, ats, now, pub, pay, who,
                                storage.dedup_key(name, title), desc))
            if not cur.rowcount and who:
                conn.execute("UPDATE jobs SET contact=? WHERE url=? AND contact IS NULL", (who, j_url))
            if not cur.rowcount and loc:
                # локацию адаптер иногда узнаёт позже, чем саму вакансию:
                # у Surfe она пришла только после разбора API Dover
                conn.execute("UPDATE jobs SET location=? WHERE url=? "
                             "AND (location IS NULL OR location='')", (loc, j_url))
            if not cur.rowcount and pay:
                conn.execute("UPDATE jobs SET salary=? WHERE url=? AND salary IS NULL", (pay, j_url))
            if not cur.rowcount and desc:
                conn.execute("UPDATE jobs SET description=? WHERE url=? AND description IS NULL",
                             (desc, j_url))
            if not cur.rowcount and pub:      # вакансия известна, дату узнали позже
                conn.execute("UPDATE jobs SET posted=? WHERE url=? AND posted IS NULL", (pub, j_url))
            if not cur.rowcount:
                # Вернулась на доску под тем же адресом. Такое бывает после
                # разового сбоя выдачи: один проход не показал вакансию, мы её
                # закрыли, а она никуда не девалась. Без этого строка оставалась
                # закрытой навсегда — INSERT OR IGNORE её молча пропускает.
                # Новой не считаем: человек её уже видел, оценка в matches есть.
                reopened += conn.execute(
                    "UPDATE jobs SET closed_at=NULL, reopened_at=? "
                    "WHERE url=? AND closed_at IS NOT NULL", (now, j_url)).rowcount
            if cur.rowcount:
                fresh += 1
                new.append((name, title, f"{loc} · опубликована {pub}" if pub else loc, j_url))
        # Вакансия пропала с доски — помечаем закрытой. При непустом ответе
        # сразу: пустой список чаще означает сбой API, а не «всех наняли».
        # Но доска, пустая дольше EMPTY_CLOSE_DAYS, действительно пуста: без
        # этого последняя вакансия висела открытой неделями после снятия.
        if jobs:
            live = {j[0] for j in jobs if j and j[0]}
            marks = conn.execute(
                "UPDATE jobs SET closed_at=? WHERE company=? AND closed_at IS NULL "
                f"AND url NOT IN ({','.join('?' * len(live))})",
                [now, name, *live]).rowcount
            if marks:
                closed.append((name, marks))
        elif jobs == [] and (last_ok is None or last_ok < empty_cutoff):
            marks = conn.execute(
                "UPDATE jobs SET closed_at=? WHERE company=? AND closed_at IS NULL",
                (now, name)).rowcount
            if marks:
                closed.append((name, marks))
        stats.append((name, ats, fresh))

    conn.commit()
    # Причины отказов — после коммита: сеть и открытая транзакция не совмещаются.
    # Каждая запись своей короткой транзакцией, между ними база свободна.
    for name, ats, slug, url in to_diagnose:
        why = diagnose(ats, slug, url)
        conn.execute("UPDATE companies SET last_error=? WHERE name=?", (why, name))
        conn.commit()
    if not only:
        # Метка полного обхода — от неё бот считает следующий. Пишется в конце:
        # упавший сборщик её не двигает, и обход повторится.
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('collected_at', ?)", (now,))
        conn.commit()
    return new, changed, stats, skipped, reopened


if __name__ == "__main__":
    new, changed, stats, skipped, reopened = run(sys.argv[1] if len(sys.argv) > 1 else None)
    for name, ats, fresh in sorted(stats, key=lambda x: -x[2])[:15]:
        print(f"{fresh:4}  {name:24} {ats}")
    shut = db().execute("select count(*) from jobs where closed_at is not null").fetchone()[0]
    print(f"\nновых вакансий {len(new)}, страниц изменилось {len(changed)}, "
          f"компаний {len(stats)}, пропущено свежих {skipped}, "
          f"вернулось {reopened}, закрытых всего {shut}")
