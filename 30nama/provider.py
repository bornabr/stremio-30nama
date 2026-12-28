"""Read-only title lookup and file listing using a user-approved 30nama session."""

import re
from collections import OrderedDict
from time import monotonic, sleep
from urllib.parse import urlsplit

import requests
from sinama import LoginRequired, MemoryStore, NotFound, RateLimited, SinamaError, WebClient, WebTransport, direct
from sinama.web import web_check

VIDEO_NAME = re.compile(r"\.(mkv|mp4|m4v|webm|avi|mov|ts|m2ts|mpg|mpeg|wmv|flv|3gp|vob|ogv)$", re.I)
TITLE_ID = re.compile(r"tt\d{5,12}")
EPISODE_ID = re.compile(r"(tt\d{5,12}):(\d{1,3}):(\d{1,5})")
EPISODE_NAME = re.compile(r"(?<![a-z0-9])s(\d{1,3})[ ._-]*e(\d{1,5})(?!\d)", re.I)
FILE_CACHE_SECONDS = 90


class CoolingDown(SinamaError):
    """30nama asked the app to pause its requests."""


class RequestPacer:
    """Allow two consecutive calls after idle time, with a sustained rate of 24 per minute."""

    def __init__(self, clock=monotonic, wait=sleep):
        self.clock = clock
        self.wait = wait
        self.next_slot = 0.0
        self.pause_until = 0.0

    def run(self, request):
        now = self.clock()
        if now < self.pause_until:
            raise CoolingDown("30nama requests are paused")
        delay = self.next_slot - 2.5 - now
        if delay > 0:
            self.wait(delay)
        self.next_slot = max(self.next_slot, self.clock()) + 2.5
        return request()

    def pause(self, seconds):
        self.pause_until = max(self.pause_until, self.clock() + seconds)


class NoRedirects(requests.Session):
    def request(self, method, url, **kwargs):
        kwargs["allow_redirects"] = False
        reply = super().request(method, url, **kwargs)
        if 300 <= reply.status_code < 400:
            raise requests.RequestException("Unexpected redirect", response=reply)
        return reply


def number(value):
    if re.fullmatch(r"\d+", str(value)):
        return int(value)
    return None


def parse_id(kind, video_id):
    if kind == "movie" and TITLE_ID.fullmatch(video_id):
        return video_id, None
    if kind == "series" and (match := EPISODE_ID.fullmatch(video_id)):
        return match[1], (int(match[2]), int(match[3]))
    return None


def imdb_id(post):
    flat = str(post.get("imdb_id") or "")
    if TITLE_ID.fullmatch(flat):
        return flat
    score = post.get("score") or {}
    imdb = score.get("imdb") or {}
    link = str(imdb.get("link", ""))
    match = re.search(r"/title/(tt\d+)(?:[/#?]|$)", link)
    return match[1] if match else None


def check_qr(client, code):
    reply = client.call(f"qrlogin/code/{code}", retry=False)
    message = reply.get("msg")
    if not reply.get("success") and (message is None or message == "null"):
        return False
    result = web_check("qrlogin", reply)
    token = (result or {}).get("usertoken")
    if not token:
        raise ValueError("QR approval did not return a session")
    client.set_session(token)
    return True


def files_for(result, episode):
    """Read file entries in upstream order. Match series by explicit episode metadata first."""
    downloads = result.get("download") if isinstance(result, dict) else None
    files = []
    seen = set()

    def visit(item, group=None, season=None):
        if isinstance(item, list):
            for value in item:
                visit(value, group, season)
            return
        if not isinstance(item, dict):
            return

        item_season = number(item.get("season_int"))
        if item_season is None:
            item_season = number(item.get("season"))
        if item_season is not None:
            season = item_season

        url = item.get("dl")
        if isinstance(url, str):
            try:
                parsed = urlsplit(url)
            except ValueError:
                return
            filename = direct.fname(url)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                return
            if not filename or ('.' in filename and not VIDEO_NAME.search(filename) and not item.get("id")):
                return

            if episode is not None:
                ep = number(item.get("episode"))
                filename_episode = EPISODE_NAME.search(filename)
                if filename_episode:
                    if season is None:
                        season = int(filename_episode[1])
                    if ep is None:
                        ep = int(filename_episode[2])
                if (season, ep) != episode:
                    return

            key = str(item["id"]) if item.get("id") is not None else (parsed.netloc, parsed.path, parsed.query)
            if key in seen:
                return
            seen.add(key)
            quality = item.get("quality") or (group or {}).get("quality") or ""
            size = direct.fmt_size(item.get("size") or item.get("file_size"))
            details = direct.label(direct.parse(url, str(quality)), size)
            if not details:
                details = str(quality)
            name = filename if VIDEO_NAME.search(filename) else str(quality or filename)
            files.append({"name": "30nama", "description": "\n".join(filter(None, [details, name])), "url": url,
                          "behaviorHints": {"filename": filename}})
            return

        if isinstance(item.get("link"), (list, dict)):
            visit(item["link"], item, season)
            return
        for key, value in item.items():
            season_key = re.fullmatch(r"s(\d+)", key, re.I)
            visit(value, group, int(season_key[1]) if season_key else season)

    visit(downloads)
    return files


class Provider:
    def __init__(self, token=None):
        session = NoRedirects()
        session.trust_env = False
        self.http = session
        self.scheduler = RequestPacer()
        self.client = WebClient(
            token=token, store=MemoryStore(), persist=False,
            transport=WebTransport(session=session, scheduler=self.scheduler, timeout=9, backoff=()),
        )
        self.titles = OrderedDict()
        self.downloads = OrderedDict()
        self.phase = "initialization"

    def read(self, request, *args, **kwargs):
        """Retry one dropped connection for read operations on a fresh socket."""
        try:
            return request(*args, **kwargs)
        except (SinamaError, requests.RequestException) as error:
            connection = error if isinstance(error, requests.RequestException) else error.__cause__
            if not isinstance(connection, (requests.ConnectionError, requests.ReadTimeout)):
                raise
            if isinstance(connection, (requests.exceptions.SSLError, requests.exceptions.ProxyError)):
                raise
            self.http.close()
            return request(*args, **kwargs)

    def match_title(self, kind, title_id):
        if title_id in self.titles:
            self.titles.move_to_end(title_id)
            return self.titles[title_id]
        self.phase = "Cinemeta lookup"
        response = self.read(
            self.http.get, f"https://v3-cinemeta.strem.io/meta/{kind}/{title_id}.json", timeout=5,
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        meta = response.json().get("meta") or {}
        if meta.get("imdb_id", meta.get("id")) != title_id or not meta.get("name"):
            return None

        name = meta["name"]
        queries = [name, re.sub(r"[^\w\s]", " ", name)]
        year = str(meta.get("year") or meta.get("releaseInfo") or "")[:4]
        if re.fullmatch(r"\d{4}", year):
            queries.append(f"{name} {year}")
        names = dict.fromkeys(" ".join(query.split()) for query in queries if query.strip())
        self.phase = "30nama title search"
        for name in names:
            result = self.read(self.client.search, name)
            posts = result.get("posts") or []
            matches = [str(post["id"]) for post in posts if post.get("id") and imdb_id(post) == title_id]
            matches = list(dict.fromkeys(matches))
            if len(matches) == 1:
                self.titles[title_id] = matches[0]
                if len(self.titles) > 512:
                    self.titles.popitem(last=False)
                return matches[0]
            if matches:
                return None
        return None

    def streams(self, kind, identity):
        title_id, episode = identity
        if not self.client.token:
            return []
        try:
            post_id = self.match_title(kind, title_id)
            if not post_id:
                return []
            cached = self.downloads.get(post_id)
            if cached and monotonic() - cached[0] < FILE_CACHE_SECONDS:
                self.downloads.move_to_end(post_id)
                return files_for(cached[1], episode)
            self.phase = "30nama file listing"
            result = self.read(self.client.download, post_id)
            self.downloads[post_id] = (monotonic(), result)
            self.downloads.move_to_end(post_id)
            if len(self.downloads) > 24:
                self.downloads.popitem(last=False)
            return files_for(result, episode)
        except NotFound:
            return []
        except LoginRequired:
            self.downloads.clear()
            raise
        except RateLimited as exc:
            self.scheduler.pause(max(60, exc.retry_after or 0))
            raise


def failure_category(error):
    """Log the response status and exception types without URLs, headers or account details."""
    status = getattr(error, "status", None)
    cause = error
    labels = []
    for _ in range(6):
        if not isinstance(cause, BaseException):
            break
        labels.append(type(cause).__name__)
        response = getattr(cause, "response", None)
        if response is not None:
            status = response.status_code
        child = cause.__cause__ or getattr(cause, "reason", None)
        if child is None:
            child = next((value for value in cause.args if isinstance(value, BaseException)), None)
        if child is cause:
            break
        cause = child
    return " / ".join(labels) + (f", HTTP {status}" if isinstance(status, int) else "")
