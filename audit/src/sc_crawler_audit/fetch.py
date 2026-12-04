"""Download official vendor pages and convert them to Markdown for extraction.

Pages are stored as-is next to a Markdown rendering and a metadata file
(final URL, HTTP status, hash, timestamp), so every audit finding can be
traced back to the exact content it was based on.
"""

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import List, Optional
from urllib.parse import urldefrag, urljoin, urlsplit

import requests

from . import __version__
from .parsers import URL_RESOLVERS
from .schema import PageKind, SourcePage, VendorSources
from .sources import (
    child_page,
    discovered_children,
    discovered_path,
    is_allowed,
    page_slug,
    pages_dir,
)

USER_AGENT = f"sc-crawler-audit/{__version__} (+https://sparecores.com)"


@dataclass
class BrowserResponse:
    """The parts of a `requests.Response` used by `fetch_page`."""

    url: str
    status_code: int
    content: bytes
    headers: dict

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")


class Browser:
    """Headless Chromium (Playwright) for pages marked `browser` in sources.yaml.

    Runs unmodified, with its default user agent (HeadlessChrome), without
    stealth patches, and never solves bot challenges: a page answering with a
    challenge stays an error, to be saved manually (see `import_page`). Pages
    (and their redirect targets) disallowed by the site's robots.txt for
    `ROBOTS_AGENT` are refused; the page's own subrequests are not checked, as
    in any browser. Started on first use; needs `playwright install chromium`
    once.
    """

    ROBOTS_AGENT = "HeadlessChrome"

    def __init__(self):
        self._playwright = None
        self._browser = None
        # robots.txt parser per site, e.g. "https://www.oracle.com"
        self._robots = {}

    def allowed(self, context, url: str) -> bool:
        """Whether the robots.txt of the URL's site allows fetching it.

        robots.txt is read with the browser too, as some sites refuse it to
        non-browser clients. Missing (4xx): all allowed; refused (401/403) or
        unavailable: nothing allowed, as `urllib.robotparser` does.
        """
        from urllib.robotparser import RobotFileParser

        parts = urlsplit(url)
        site = f"{parts.scheme}://{parts.netloc}"
        if site not in self._robots:
            parser = RobotFileParser()
            tab = context.new_page()
            try:
                response = tab.goto(f"{site}/robots.txt", timeout=60_000)
                status = response.status if response else 0
                robots = response.text() if status == 200 else None
            finally:
                tab.close()
            if robots is not None:
                parser.parse(robots.splitlines())
            elif 400 <= status < 500 and status not in (401, 403):
                parser.allow_all = True
            else:
                parser.disallow_all = True
            self._robots[site] = parser
        return self._robots[site].can_fetch(self.ROBOTS_AGENT, url)

    def get(self, url: str, timeout: float = 120) -> BrowserResponse:
        from playwright.sync_api import Error, sync_playwright
        from playwright.sync_api import TimeoutError as PlaywrightTimeout

        try:
            if self._browser is None:
                self._playwright = sync_playwright().start()
                self._browser = self._playwright.chromium.launch()
            context = self._browser.new_context()
            try:
                if not self.allowed(context, url):
                    raise ValueError(f"Disallowed by robots.txt: {url}")
                tab = context.new_page()
                response = tab.goto(url, wait_until="load", timeout=timeout * 1000)
                if response is None:
                    raise ValueError(f"No response from {url}")
                final_url = urldefrag(tab.url)[0]
                if not self.allowed(context, final_url):
                    raise ValueError(
                        f"Redirected to a URL disallowed by robots.txt: {final_url}"
                    )
                headers = response.headers
                # as in fetch_page: a .json URL is saved as JSON whatever its type
                if "json" in headers.get("content-type", "") or url.endswith(".json"):
                    content = response.body()
                else:
                    try:
                        # prices are often loaded after the load event
                        tab.wait_for_load_state("networkidle", timeout=20_000)
                    except PlaywrightTimeout:
                        pass  # e.g. analytics keep the network busy
                    content = tab.content().encode("utf-8")
                return BrowserResponse(final_url, response.status, content, headers)
            finally:
                context.close()
        except Error as e:
            if self._browser is not None and not self._browser.is_connected():
                # e.g. crashed: start a new one for the next page
                self.close()
            raise ValueError(f"Browser: {e}") from e

    def close(self):
        if self._browser is not None:
            if self._browser.is_connected():
                self._browser.close()
            self._playwright.stop()
            self._browser = self._playwright = None


# page kinds expected to contain tabular data
TABULAR_KINDS = {
    PageKind.SERVER_SPECS,
    PageKind.SERVER_PRICES,
    PageKind.COMPONENT_RATES,
    PageKind.GPU,
    PageKind.DB_SPECS,
    PageKind.DB_PRICES,
}


@dataclass
class FetchResult:
    vendor: str
    page_id: str
    url: str
    final_url: str
    status: int
    content_type: str
    sha256: str
    fetched_at: str
    raw_bytes: int
    markdown_chars: int
    table_rows: int
    js_suspect: bool
    no_tables: bool = False
    error: Optional[str] = None
    cached: bool = False
    manual: bool = False


def html_to_markdown(html: str | bytes) -> str:
    """Strip page chrome and convert the remaining HTML to Markdown."""
    from bs4 import BeautifulSoup
    from markdownify import markdownify

    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "iframe", "form"]):
        tag.decompose()
    for tag in soup.find_all(["nav", "footer", "header"]):
        tag.decompose()
    # some sites have multiple (e.g. an empty) main elements, so pick the largest
    candidates = soup.find_all(["main", "article"]) or [soup.body or soup]
    body = max(candidates, key=lambda tag: len(tag.get_text(strip=True)))
    markdown = markdownify(str(body), heading_style="ATX", strip=["img"])
    return re.sub(r"\n{3,}", "\n\n", markdown).strip() + "\n"


def extract_links(html: str, base_url: str) -> List[str]:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    links = []
    for a in soup.find_all("a", href=True):
        url = urldefrag(urljoin(base_url, a["href"]))[0]
        if url not in links:
            links.append(url)
    return links


def count_table_rows(markdown: str) -> int:
    return sum(1 for line in markdown.splitlines() if line.lstrip().startswith("|"))


def _read_meta(meta_path: Path) -> dict:
    """Metadata of a stored page, empty if missing or unreadable (e.g. truncated)."""
    try:
        meta = json.loads(meta_path.read_text())
    except (OSError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def _has_good_snapshot(meta_path: Path) -> bool:
    meta = _read_meta(meta_path)
    return not meta.get("error") and meta.get("status") == 200


def _is_fresh(meta_path: Path, ttl: timedelta) -> bool:
    if not _has_good_snapshot(meta_path):
        return False
    meta = _read_meta(meta_path)
    fetched_at = datetime.fromisoformat(meta["fetched_at"])
    return datetime.now(UTC) - fetched_at < ttl


def fetch_page(
    vendor_id: str,
    vendor: VendorSources,
    page: SourcePage,
    out_dir: Path,
    ttl: timedelta = timedelta(hours=24),
    dry_run: bool = False,
    session: Optional[requests.Session] = None,
    browser: Optional[Browser] = None,
) -> FetchResult:
    """Fetch a single page (or reuse a fresh cached copy) and store it."""
    target = pages_dir(out_dir, vendor_id)
    slug = page_slug(page.id)
    meta_path = target / f"{slug}.meta.json"
    if not dry_run and _is_fresh(meta_path, ttl):
        return FetchResult(**{**_read_meta(meta_path), "cached": True})
    # keep pages saved manually from a browser (see `import_page`)
    if _read_meta(meta_path).get("manual"):
        return FetchResult(**{**_read_meta(meta_path), "cached": True})

    now = datetime.now(UTC).isoformat()
    session = session or requests.Session()
    try:
        url = page.url
        if page.parser in URL_RESOLVERS:
            url = URL_RESOLVERS[page.parser]()
        if page.browser:
            own_browser = Browser() if browser is None else None
            try:
                response = (browser or own_browser).get(url)
            finally:
                if own_browser:
                    own_browser.close()
        else:
            headers = {"User-Agent": USER_AGENT}
            try:
                response = session.get(url, headers=headers, timeout=120)
            except requests.exceptions.ChunkedEncodingError:
                # some large pages break with compressed transfer
                headers["Accept-Encoding"] = "identity"
                response = session.get(url, headers=headers, timeout=300)
    except (requests.RequestException, ValueError) as e:
        return FetchResult(
            vendor_id, page.id, page.url, page.url, 0, "", "", now, 0, 0, 0, True,
            error=str(e),
        )  # fmt: skip

    error = None
    if not is_allowed(response.url, vendor.allowed_domains):
        error = f"Redirected outside allowed domains: {response.url}"
    elif response.status_code != 200:
        error = f"HTTP {response.status_code}"

    content_type = response.headers.get("content-type", "").split(";")[0].strip()
    is_json = "json" in content_type or page.url.endswith(".json")
    if is_json:
        markdown = ""
    elif error is None:
        # pass bytes so that the page's own <meta charset> is used, as servers
        # often omit the charset in the header (e.g. AWS docs)
        markdown = html_to_markdown(response.content)
    else:
        markdown = ""
    table_rows = count_table_rows(markdown)
    js_suspect = not is_json and len(markdown) < 1500
    no_tables = not is_json and bool(set(page.kinds) & TABULAR_KINDS) and table_rows < 3

    result = FetchResult(
        vendor=vendor_id,
        page_id=page.id,
        url=page.url,
        final_url=response.url,
        status=response.status_code,
        content_type=content_type,
        sha256=hashlib.sha256(response.content).hexdigest(),
        fetched_at=now,
        raw_bytes=len(response.content),
        markdown_chars=len(markdown),
        table_rows=table_rows,
        js_suspect=js_suspect,
        no_tables=no_tables,
        error=error,
    )
    if dry_run:
        return result

    target.mkdir(parents=True, exist_ok=True)
    # keep the last good snapshot if this fetch failed (e.g. an error page)
    if error is None:
        raw_path = target / f"{slug}.{'json' if is_json else 'html'}"
        raw_path.write_bytes(response.content)
        # drop the snapshot of an earlier fetch in the other format
        raw_path.with_suffix(".html" if is_json else ".json").unlink(missing_ok=True)
    if markdown:
        header = (
            f"<!-- source: {response.url} | fetched_at: {now} | "
            f"sha256: {result.sha256} -->\n\n"
        )
        (target / f"{slug}.md").write_text(header + markdown, encoding="utf-8")
    # the metadata must keep describing the snapshot kept above after a failed fetch
    failed_path = target / f"{slug}.failed.json"
    if error is not None and _has_good_snapshot(meta_path):
        failed_path.write_text(json.dumps(asdict(result), indent=2))
    else:
        meta_path.write_text(json.dumps(asdict(result), indent=2))
    if error is None:
        failed_path.unlink(missing_ok=True)

    if page.follow and error is None:
        pattern = re.compile(page.follow.pattern)
        if page.follow.url_template:
            # e.g. one price feed per region of a region list
            children = {}
            for match in pattern.finditer(response.text):
                url = page.follow.url_template.format(**match.groupdict())
                children[url] = {"url": url, "region": match.groupdict().get("region")}
            children = [
                child
                for child in children.values()
                if is_allowed(child["url"], vendor.allowed_domains)
            ][: page.follow.max_pages]
        else:
            if is_json:
                # e.g. a docs table of contents with (relative) "href" values
                links = [
                    urldefrag(urljoin(response.url, href))[0]
                    for href in re.findall(r'"href"\s*:\s*"([^"]+)"', response.text)
                ]
            else:
                links = extract_links(response.text, response.url)
            children = list(
                dict.fromkeys(
                    url
                    for url in links
                    if pattern.search(url) and is_allowed(url, vendor.allowed_domains)
                )
            )[: page.follow.max_pages]
        path = discovered_path(out_dir, vendor_id)
        discovered = json.loads(path.read_text()) if path.exists() else {}
        discovered[page.id] = children
        path.write_text(json.dumps(discovered, indent=2))
    return result


def fetch_vendor(
    vendor_id: str,
    vendor: VendorSources,
    out_dir: Path,
    ttl: timedelta = timedelta(hours=24),
    dry_run: bool = False,
    page_filter: Optional[str] = None,
    progress=None,
) -> List[FetchResult]:
    """Fetch all pages of a vendor, including child pages linked from `follow` pages."""
    session = requests.Session()
    browser = Browser()
    results = []
    queue = [
        page
        for page in vendor.pages
        if not page_filter or re.search(page_filter, page.id)
    ]
    seen = {page.url for page in queue}
    try:
        while queue:
            page = queue.pop(0)
            result = fetch_page(
                vendor_id, vendor, page, out_dir, ttl, dry_run, session, browser
            )
            results.append(result)
            if progress:
                progress(result)
            path = discovered_path(out_dir, vendor_id)
            if page.follow and not dry_run and not result.error and path.exists():
                discovered = json.loads(path.read_text())
                for child in discovered_children(discovered, page.id):
                    if child["url"] not in seen:
                        seen.add(child["url"])
                        queue.append(child_page(page, **child))
    finally:
        browser.close()
    return results


def import_page(
    vendor_id: str, page: SourcePage, source: Path, out_dir: Path
) -> FetchResult:
    """Store a page saved manually from a browser as if it was fetched.

    For official pages that block automated clients: a person opens the page in
    a browser, saves it (HTML, or JSON for a data feed with a `.json` URL), and
    imports it here. Marked as `manual` in the metadata, with the file's
    modification time as the capture time.
    """
    source = Path(source)
    content = source.read_bytes()
    captured = datetime.fromtimestamp(source.stat().st_mtime, UTC).isoformat()
    is_json = page.url.endswith(".json")
    if is_json:
        # e.g. an HTML error page saved instead of the feed would break the parser
        try:
            json.loads(content)
        except ValueError as e:
            raise ValueError(f"{source} is not valid JSON: {e}") from e
    markdown = "" if is_json else html_to_markdown(content)
    table_rows = count_table_rows(markdown)
    result = FetchResult(
        vendor=vendor_id,
        page_id=page.id,
        url=page.url,
        final_url=page.url,
        status=200,
        content_type="application/json" if is_json else "text/html",
        sha256=hashlib.sha256(content).hexdigest(),
        fetched_at=captured,
        raw_bytes=len(content),
        markdown_chars=len(markdown),
        table_rows=table_rows,
        js_suspect=not is_json and len(markdown) < 1500,
        no_tables=(
            not is_json and bool(set(page.kinds) & TABULAR_KINDS) and table_rows < 3
        ),
        manual=True,
    )
    target = pages_dir(out_dir, vendor_id)
    target.mkdir(parents=True, exist_ok=True)
    slug = page_slug(page.id)
    (target / f"{slug}.{'json' if is_json else 'html'}").write_bytes(content)
    if not is_json:
        header = (
            f"<!-- source: {page.url} | manually saved: {captured} | "
            f"sha256: {result.sha256} -->\n\n"
        )
        (target / f"{slug}.md").write_text(header + markdown, encoding="utf-8")
    (target / f"{slug}.meta.json").write_text(json.dumps(asdict(result), indent=2))
    return result
