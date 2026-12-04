"""Read publication feeds and select recent accidents explicitly located in Krasnodar."""

import re
import time
import tomllib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from xml.etree import ElementTree as XML


MAX_FEED_BYTES = 1024 * 1024
MAX_PUBLICATION_AGE = timedelta(hours=24)
FEED_TIMEOUT = 8
RESTRICTED = {401, 403, 404, 407, 410, 429, 451}
SOURCE_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
ROAD_EVENT = re.compile(r"\b(?:дтп|дорожно[-‑ ]транспортн\w+ происшеств\w+)\b")
ACCIDENT = re.compile(r"\b(?:авари(?:я|и|ю|ей|й)|столкну\w*|сбил[аи]?|врезал\w*|наехал\w*)\b")
VEHICLE = re.compile(r"\b(?:машин\w*|автомобил\w*|автобус\w*|легковуш\w*|грузовик\w*|"
                     r"мотоцикл\w*|самокат\w*|пешеход\w*|водител\w*)\b")
CITY = re.compile(r"\b(?:в (?:(?:городе|г\.) )?краснодаре\b|(?:г\.|город) краснодар\b|краснодар\s*:)")
OUTSIDE = re.compile(r"\b(?:под|близ|около|в районе|из|от|до|в направлении) краснодар(?:а|ом|у)?\b")
OTHER_CITY = re.compile(r"\b(?:[Вв]|под|близ) (?:(?:г\.|городе|пос[её]лке|станице) )?([А-ЯЁ][а-яё-]+)\b")
REPORTING = re.compile(r"\b(?:рассказа\w*|сообщи\w*|обсуди\w*|уточни\w*|прокомментирова\w*)\b")
UNRELATED = re.compile(
    r"\b(?:без дтп|дтп не (?:было|произошло)|не было дтп|не произошло дтп|как избежать|"
    r"профилактик\w*|учени(?:я|ях)|учебн\w*|трениров\w*|статистик\w*|количество дтп|число дтп|"
    r"за (?:сутки|неделю|месяц|год|минувш\w+ сутки)|(?:дня|недел\w*|год\w*) назад|в прошлом году|архив\w*|"
    r"приговор\w*|судеб\w*|суд|колони\w*|возбудил\w*|возбужден\w*|коммунальн\w*|"
    r"на (?:теплотрассе|электросет\w*|водопроводе))\b"
)


@dataclass(frozen=True)
class Feed:
    id: str
    name: str
    url: str
    interval_seconds: int


@dataclass(frozen=True)
class Channel:
    id: str
    name: str
    chat_id: int


@dataclass(frozen=True)
class Publication:
    identifier: str
    url: str
    published_at: datetime
    text: str


class FeedError(RuntimeError):
    def __init__(self, message, *, halt=False):
        super().__init__(message)
        self.halt = halt


def _https(url):
    parts = urlsplit(url)
    if (any(char.isspace() or ord(char) < 32 for char in url)
            or parts.scheme != "https" or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.port not in (443, None)):
        raise ValueError("Нужен HTTPS URL без учётных данных и нестандартного порта.")
    return parts


def load_sources(path):
    with path.open("rb") as handle:
        config = tomllib.load(handle)
    identifiers = set()
    feeds, channels = [], []
    for kind in ("feeds", "channels"):
        records = config.get(kind, [])
        if not isinstance(records, list):
            raise ValueError(f"Источники задаются как массив таблиц [[{kind}]].")
        for record in records:
            if not isinstance(record, dict) or type(record.get("enabled", True)) is not bool:
                raise ValueError(f"Некорректная запись в [[{kind}]].")
            if not record.get("enabled", True):
                continue
            identifier, name, basis = (record.get(field) for field in ("id", "name", "use_basis"))
            if (not isinstance(identifier, str) or not SOURCE_ID.fullmatch(identifier)
                    or identifier in identifiers or not isinstance(name, str) or not name.strip()
                    or not isinstance(basis, str) or not basis.strip()):
                raise ValueError(f"Для активного [[{kind}]] нужны уникальный id, name и подтверждённое use_basis.")
            identifiers.add(identifier)
            if kind == "feeds":
                url, period = record.get("url"), record.get("interval_seconds")
                if not isinstance(url, str) or type(period) is not int or period <= 0:
                    raise ValueError(f"Для ленты {identifier} нужны url и положительный interval_seconds.")
                part = _https(url)
                if part.fragment:
                    raise ValueError(f"Для ленты {identifier} укажите url без фрагмента.")
                feeds.append(Feed(identifier, name.strip(), url, period))
            else:
                chat_id = record.get("chat_id")
                if type(chat_id) is not int or chat_id >= 0 or any(c.chat_id == chat_id for c in channels):
                    raise ValueError(f"Для канала {identifier} нужен уникальный отрицательный chat_id.")
                channels.append(Channel(identifier, name.strip(), chat_id))
    return tuple(feeds), tuple(channels)


class _SameHost(HTTPRedirectHandler):
    max_redirections = 2
    max_repeats = 1

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            allowed = _https(newurl).hostname == _https(req.full_url).hostname
        except ValueError:
            allowed = False
        if not allowed:
            raise FeedError("Перенаправление за пределы HTTPS-хоста ленты. Проверьте адрес у источника.", halt=True)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _PlainText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = set()

    def handle_starttag(self, tag, _):
        if tag in ("script", "style", "noscript"):
            self.hidden.add(tag)

    def handle_endtag(self, tag):
        self.hidden.discard(tag)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _plain(text):
    parser = _PlainText()
    parser.feed(text)
    parser.close()
    return " ".join(" ".join(parser.parts).split())


def _fields(node, names):
    for child in node:
        if child.tag.rsplit("}", 1)[-1] in names:
            yield child


def _field(node, *names):
    child = next(_fields(node, names), None)
    if child is None:
        return ""
    # RSS usually contains escaped HTML. Atom can contain actual XHTML nodes.
    if child.get("type") == "xhtml":
        parts, stack = [], [(child, False)]
        while stack:
            element, tail = stack.pop()
            if tail:
                parts.append(element.tail or "")
            elif element.tag.rsplit("}", 1)[-1] not in ("script", "style", "noscript"):
                parts.append(element.text or "")
                for nested in reversed(element):
                    stack.extend(((nested, True), (nested, False)))
        return " ".join(parts).strip()
    return (child.text or "").strip()


def _publication_date(text):
    try:
        result = datetime.fromisoformat(text)
    except ValueError:
        try:
            result = parsedate_to_datetime(text)
        except (ValueError, TypeError, OverflowError):
            return None
    if result is None or result.utcoffset() is None:
        return None
    try:
        return result.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _parse_feed(body, url):
    if b"\x00" in body or re.search(br"<!\s*(?:DOCTYPE|ENTITY)\b", body, re.IGNORECASE):
        raise FeedError("Лента содержит неподдерживаемый XML или DTD.", halt=True)
    try:
        root = XML.fromstring(body)
    except XML.ParseError as error:
        line, column = error.position
        raise FeedError(f"Неполный или некорректный XML (строка {line}, позиция {column}).") from error
    except LookupError as error:
        raise FeedError("Полученный документ не удалось прочитать как XML.") from error
    kind = root.tag.rsplit("}", 1)[-1]
    if kind == "rss" and (channel := next(_fields(root, ("channel",)), None)) is not None:
        entries = _fields(channel, ("item",))
    elif kind == "feed":
        entries = _fields(root, ("entry",))
    else:
        raise FeedError("Полученный документ не является RSS или Atom.", halt=True)
    publications = []
    for entry in entries:
        published = _publication_date(_field(entry, "pubDate", "published", "date"))
        title = _plain(_field(entry, "title"))
        lead = _plain(_field(entry, "description", "summary", "content"))
        if published is None or not title:
            continue
        for link in _fields(entry, ("link",)):
            if link.get("rel", "alternate") != "alternate":
                continue
            try:
                parts = _https(urljoin(url, (link.get("href") or link.text or "").strip()))
                if parts.hostname.removeprefix("www.") != urlsplit(url).hostname.removeprefix("www."):
                    continue
                publication_url = urlunsplit(parts._replace(fragment=""))
            except ValueError:
                continue
            if publication_url != url:
                identifier = _field(entry, "guid", "id") or publication_url
                publications.append(Publication(identifier, publication_url, published, f"{title[:320]}\n{lead[:480]}"))
                break
    return tuple(publications)


def read_feed(feed):
    _https(feed.url)
    opener = build_opener(_SameHost())
    request = Request(feed.url, headers={"User-Agent": "ROADSignal/1.0 (RSS reader)",
                                         "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml",
                                         "Accept-Encoding": "identity"})
    deadline = time.monotonic() + 2 * FEED_TIMEOUT
    try:
        with opener.open(request, timeout=FEED_TIMEOUT) as response:
            body = bytearray()
            while time.monotonic() < deadline:
                chunk = response.read1(min(65536, MAX_FEED_BYTES + 1 - len(body)))
                if not chunk:
                    return _parse_feed(body, response.url)
                body.extend(chunk)
                if len(body) > MAX_FEED_BYTES:
                    raise FeedError("Лента превышает лимит загрузки 1 МиБ.", halt=True)
            raise FeedError("Истекло время чтения ленты.")
    except HTTPError as error:
        with error:
            halt = error.code in RESTRICTED or bool(error.headers.get("Retry-After")) or 300 <= error.code < 400
        raise FeedError(f"HTTP {error.code} при получении ленты.", halt=halt) from None
    except (URLError, OSError, HTTPException) as error:
        raise FeedError(f"Ошибка соединения с лентой ({type(error).__name__}).") from None


def classify(publication, now):
    if (publication.published_at.utcoffset() is None or now.utcoffset() is None
            or not timedelta(minutes=-5) <= now - publication.published_at <= MAX_PUBLICATION_AGE):
        return None
    text = publication.text[:800].casefold().replace("ё", "е")
    if OUTSIDE.search(text) or UNRELATED.search(text):
        return None
    # Require the accident and the city in the same clause of the title or lead.
    for raw_part in re.split(r"[!?;\r\n]|(?<!\b[гГ])\.(?:\s|$)", publication.text[:800]):
        other_cities = (match.casefold().replace("ё", "е") for match in OTHER_CITY.findall(raw_part))
        if any(city != "краснодаре" for city in other_cities):
            continue
        part = " ".join(raw_part.casefold().replace("ё", "е").split())
        city = CITY.search(part)
        accident = ROAD_EVENT.search(part) or (VEHICLE.search(part) and ACCIDENT.search(part))
        if (city and accident and abs(city.start() - accident.start()) <= 100
                and not REPORTING.search(part[city.end():accident.start()])):
            return "Краснодар (по сообщению источника)"
    return None
