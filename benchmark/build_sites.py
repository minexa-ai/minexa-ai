"""Build benchmark site configs in sites.json (same shape as sites.SITES).

Each URL entry has original_url (the real page) and url (our frozen snapshot on CloudFront). The flow per site:

1. The site is added to sites.json with its original_urls (url empty, container empty, minexa_scraper_id null).
   list site: 1 trained URL. detail site: 4 trained URLs. Both: 5 test URLs (type "similar").
2. Snapshots, one of two ways:
     python build_sites.py snapshot <site>        plain HTTP fetch + upload to S3 (only for sites that serve
                                                 their pages to a plain client; sites with "capture": "browser"
                                                 are skipped)
     python build_sites.py add <site> '<json>'    adds the link of a copy saved in a real browser, where JavaScript
                                                 can run: {"original_url": "...", "url": "..."}. The browser snippet
                                                 that saved and uploaded these copies is not included
3. python build_sites.py container <site>         downloads the snapshots and finds container_xpath and
                                                 container_selector from the trained pages, then checks them on
                                                 every test page. Override with --xpath / --selector.
                                                 --xpath doesn't check that Minexa offers the container
4. python build_sites.py scraper <site>           creates the Minexa scraper (POST /scrapernew/, repeated until
                                                 the response has "request") and stores minexa_scraper_id
5. python build_sites.py validate <site>          runs the scraper on trained + test pages and checks it is set up
                                                 right (runs, rows, container coverage, dead columns); sets
                                                 "validated". Sites that fail are left out of the benchmark.
                                                 Not an accuracy check: it doesn't check whether values are right,
                                                 so a scraper that gets fields wrong can still pass.
6. python build_sites.py status [<site>]          what is still missing

S3 settings come from .env: S3_ACCESS_KEY_ID, S3_SECRET_ACCESS_KEY, S3_BUCKET, CF_HOST (all required to save page
copies) and S3_REGION (default us-east-1).
"""
import argparse
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import sys
import time
import urllib.robotparser
from collections import Counter
from pathlib import Path
from urllib.parse import urlparse

import html5lib
import httpx
from dotenv import load_dotenv
from lxml import html as lxml_html
from lxml.cssselect import CSSSelector

from services import minexa_rows

ROOT = Path(__file__).resolve().parent
SITES_JSON = ROOT / "sites.json"
load_dotenv(ROOT / ".env")

S3_REGION = os.getenv("S3_REGION", "").strip() or "us-east-1"
S3_BUCKET = os.getenv("S3_BUCKET", "").strip()
CF_HOST = os.getenv("CF_HOST", "").strip().rstrip("/")
USER_AGENT = "Mozilla/5.0 (compatible; MinexaBenchmark/1.0)"
BLOCK_MARKERS = ("captcha", "are you a robot", "access denied", "verify you are human", "cf-challenge")


# --- sites.json ------------------------------------------------------------------------------------------------

def load_sites() -> dict:
    return json.loads(SITES_JSON.read_text()) if SITES_JSON.exists() else {}


def save_sites(sites: dict) -> None:
    SITES_JSON.write_text(json.dumps(sites, indent=2, ensure_ascii=False) + "\n")


def entries(site: dict):
    for group in ("trained_urls", "test_urls"):
        for entry in site[group]:
            yield group, entry


# --- S3 upload (same key scheme as the browser snippet: uploaded_htmls/<md5>.html) -------------------------------

def _sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def _s3(method: str, key: str, body: bytes = b"", content_type: str | None = None) -> httpx.Response:
    access, secret = os.getenv("S3_ACCESS_KEY_ID", "").strip(), os.getenv("S3_SECRET_ACCESS_KEY", "").strip()
    if not access or not secret:
        sys.exit("S3_ACCESS_KEY_ID / S3_SECRET_ACCESS_KEY are not set in .env")
    host = f"{S3_BUCKET}.s3.{S3_REGION}.amazonaws.com"
    amz = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    date = amz[:8]
    scope = f"{date}/{S3_REGION}/s3/aws4_request"
    payload_hash = hashlib.sha256(body).hexdigest()
    headers = {"x-amz-content-sha256": payload_hash, "x-amz-date": amz}
    if content_type:
        headers["content-type"] = content_type
    signed_all = {**headers, "host": host}
    names = sorted(signed_all)
    canonical = "\n".join([method, "/" + key, "", *[f"{n}:{signed_all[n]}" for n in names], "",
                           ";".join(names), payload_hash])
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    k = _sign(("AWS4" + secret).encode(), date)
    for part in (S3_REGION, "s3", "aws4_request"):
        k = _sign(k, part)
    signature = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    headers["Authorization"] = (f"AWS4-HMAC-SHA256 Credential={access}/{scope}, "
                                f"SignedHeaders={';'.join(names)}, Signature={signature}")
    return httpx.request(method, f"https://{host}/{key}", headers=headers,
                         content=body if method == "PUT" else None, timeout=60)


def upload(html: str) -> str:
    if not S3_BUCKET or not CF_HOST:
        sys.exit("S3_BUCKET / CF_HOST are not set in .env")
    body = html.encode()
    key = f"uploaded_htmls/{hashlib.md5(body).hexdigest()}.html"
    for attempt in range(3):  # S3 sometimes times out: retry
        try:
            if _s3("HEAD", key).status_code != 200:
                response = _s3("PUT", key, body, "text/html; charset=utf-8")
                if response.status_code != 200:
                    sys.exit(f"S3 upload failed: {response.status_code} {response.text[:300]}")
            return f"{CF_HOST}/{key}"
        except httpx.TransportError as e:
            print(f"  S3 {type(e).__name__}, retrying ({attempt + 1}/3)")
            time.sleep(5)
    sys.exit("S3 upload failed 3 times")


# --- snapshot / add --------------------------------------------------------------------------------------------

def looks_blocked(status: int, text: str) -> str | None:
    if status != 200:
        return f"HTTP {status}"
    if len(text) < 5000:
        return f"only {len(text)} bytes"
    # ignore script contents: they can mention "captcha" on pages that are not blocked
    low = re.sub(r"(?is)<script\b.*?</script>", " ", text)[:200000].lower()
    for marker in BLOCK_MARKERS:
        if marker in low:
            return f"page contains '{marker}'"
    return None


def robots_allows(client: httpx.Client, url: str, cache: dict) -> bool:
    origin = "{0.scheme}://{0.netloc}".format(urlparse(url))
    if origin not in cache:
        parser = urllib.robotparser.RobotFileParser()
        response = client.get(origin + "/robots.txt")
        parser.parse(response.text.splitlines() if response.status_code == 200 else [])
        cache[origin] = parser
    return cache[origin].can_fetch(USER_AGENT, url)


def browser_dom(raw: str) -> str:
    """The page as a browser's DOM serializes it (what document.documentElement.outerHTML gives), not the raw
    source: broken HTML is repaired with HTML5 rules once, here, so Minexa and the benchmark parse the same
    structure (raw broken HTML is repaired differently by different parsers, and absolute XPaths then miss)."""
    dom = html5lib.parse(raw, treebuilder="etree")
    body = html5lib.serialize(dom, tree="etree", omit_optional_tags=False, quote_attr_values="always",
                              minimize_boolean_attributes=False, resolve_entities=False)
    return "<!DOCTYPE html>\n" + body


def cmd_snapshot(sites: dict, name: str, force: bool, delay: float = 1.5) -> None:
    site = sites[name]
    if site.get("capture") == "browser":
        sys.exit(f"{name} is marked capture=browser: save its pages from a browser and use `add`")
    robots: dict = {}
    with httpx.Client(headers={"User-Agent": USER_AGENT}, follow_redirects=True, timeout=60) as client:
        for group, entry in entries(site):
            if entry["url"] and not force:
                continue
            if not robots_allows(client, entry["original_url"], robots):
                print(f"  ROBOTS   {entry['original_url']}  (disallowed by robots.txt)")
                continue
            origin = "{0.scheme}://{0.netloc}".format(urlparse(entry["original_url"]))
            time.sleep(max(delay, float(robots[origin].crawl_delay(USER_AGENT) or 0)))  # be polite: robots Crawl-delay
            response = client.get(entry["original_url"])
            problem = looks_blocked(response.status_code, response.text)
            if problem:
                print(f"  BLOCKED  {entry['original_url']}  ({problem})")
                continue
            entry["url"] = upload(browser_dom(response.text))
            print(f"  ok       {entry['original_url']}  ->  {entry['url']}")
            save_sites(sites)


def _norm(url: str) -> tuple[str, str]:
    p = urlparse(url)
    return p.netloc.lower().removeprefix("www."), p.path.rstrip("/")


def cmd_add(sites: dict, name: str, lines: list[str]) -> None:
    site = sites[name]
    for line in lines:
        data = json.loads(line)
        host, path = _norm(data["original_url"])
        match = None
        for _, entry in entries(site):
            if entry["original_url"] == data["original_url"]:
                match = entry
                break
        if match is None:  # the browser may have redirected to a longer or shorter path
            for _, entry in entries(site):
                e_host, e_path = _norm(entry["original_url"])
                if e_host == host and e_path and (path.endswith(e_path) or e_path.endswith(path)):
                    match = entry
                    break
        if match is None:
            print(f"  no entry in {name} for {data['original_url']}")
            continue
        match["url"] = data["url"]
        print(f"  ok       {match['original_url']}  ->  {data['url']}")
    save_sites(sites)


# --- container detection ---------------------------------------------------------------------------------------

SKIP_TAGS = {"script", "style", "noscript", "head", "svg", "template", "iframe", "link", "meta"}


def parse(html: str):
    """The snapshot parsed the way the benchmark does (services.parse_html), scripts and styles removed."""
    tree = lxml_html.document_fromstring(html.encode("utf-8"), parser=lxml_html.HTMLParser(encoding="utf-8"))
    for bad in tree.xpath("//script|//style|//noscript|//template"):
        bad.drop_tree()
    return tree


def css(tree, selector: str) -> list:
    """CSS select on any lxml element (html5lib's tree has plain etree elements, without .cssselect())."""
    return CSSSelector(selector)(tree)


def text_of(el) -> str:
    return "".join(el.itertext())


def _stable(token: str) -> bool:
    """Class names / ids that look generated (hashes, long numbers) change between pages or deploys."""
    return bool(token) and not re.search(r"\d{3,}|[a-z0-9]*[A-Z][a-z0-9]*[A-Z]|__[a-zA-Z0-9]{5,}$|^[a-z]{1,2}\d", token) \
        and len(token) < 40


def _simple_selector(el) -> list[str]:
    """Candidate CSS selectors for one element, most specific first."""
    tag = el.tag
    out = []
    el_id = el.get("id")
    if el_id and _stable(el_id) and re.fullmatch(r"[A-Za-z][\w-]*", el_id):
        out.append(f"{tag}#{el_id}")
    classes = [c for c in (el.get("class") or "").split() if _stable(c) and re.fullmatch(r"-?[A-Za-z_][\w-]*", c)]
    if classes:
        out.append(tag + "".join(f".{c}" for c in classes[:3]))
    return out


def css_selector(el, trees: list) -> str | None:
    """Shortest selector built from the element and its ancestors that matches exactly one element on every page."""
    chain = []
    node = el
    while node is not None and node.tag not in ("html", "body"):
        chain.append(node)
        node = node.getparent()
    own = _simple_selector(el) or [el.tag]
    for sel in own:
        if all(len(css(t, sel)) == 1 for t in trees):
            return sel
    for ancestor in chain[1:]:
        for a_sel in _simple_selector(ancestor):
            for sel in own:
                full = f"{a_sel} {sel}"
                if all(len(css(t, full)) == 1 for t in trees):
                    return full
    return None


def _sig(el) -> tuple:
    return el.tag, tuple(sorted(c for c in (el.get("class") or "").split() if _stable(c)))


def find_list_container(tree):
    """The element whose children are the largest group of same-shaped, text-carrying siblings."""
    best, best_score = None, 0.0
    for el in tree.iter():
        if not isinstance(el.tag, str) or el.tag in SKIP_TAGS:
            continue
        children = [c for c in el if isinstance(c.tag, str)]
        if len(children) < 3:
            continue
        groups = Counter(_sig(c) for c in children)
        sig, count = groups.most_common(1)[0]
        if count < 3:
            continue
        members = [c for c in children if _sig(c) == sig]
        texts = [len(" ".join(text_of(c).split())) for c in members]
        with_text = sum(1 for t in texts if t >= 15)
        if with_text < 3:
            continue
        avg = sum(texts) / len(texts)
        score = with_text * min(avg, 400) ** 0.5 * (count / len(children))
        if score > best_score:
            best, best_score = el, score
    return best


def _text_nodes(tree):
    """(element, text) for every visible text chunk of the body."""
    body = tree.find("body")
    if body is None:
        return []
    out = []
    for el in body.iter():
        if not isinstance(el.tag, str) or el.tag in SKIP_TAGS:
            continue
        for chunk in (el.text, *(c.tail for c in el if isinstance(c.tag, str))):
            chunk = " ".join((chunk or "").split())
            if len(chunk) >= 2:
                out.append((el, chunk))
    return out


def find_detail_container(trees: list):
    """On a detail page the data is the text that differs between the trained pages. Returns, on the first page,
    the deepest element holding >= 75% of that varying text (by characters) on every trained page, located on the
    other pages through its CSS selector."""
    per_page = [_text_nodes(t) for t in trees]
    counts = Counter()
    for nodes in per_page:
        counts.update({text for _, text in nodes})
    shared = {text for text, n in counts.items() if n == len(trees)}

    def coverage(tree_nodes, root):
        total = inside = 0
        for el, text in tree_nodes:
            if text in shared:
                continue
            total += len(text)
            node = el
            while node is not None and node is not root:
                node = node.getparent()
            if node is root:
                inside += len(text)
        return inside / total if total else 0.0

    first = trees[0]
    candidates = []
    for el in first.find("body").iter():
        if isinstance(el.tag, str) and el.tag not in SKIP_TAGS and coverage(per_page[0], el) >= 0.75:
            candidates.append(el)
    for el in sorted(candidates, key=lambda e: -len(list(e.iterancestors()))):  # deepest first
        selector = css_selector(el, trees)
        if not selector:
            continue
        if all(coverage(nodes, css(t, selector)[0]) >= 0.75 for nodes, t in zip(per_page[1:], trees[1:])):
            return el, selector
    return first.find("body"), "body"


MINEXA_DETECT_URL = "https://api.minexa.ai/detect_page/"


def minexa_candidates(site: dict) -> list[dict]:
    """The container XPaths Minexa offers for the first trained page, best ranked first (--xpath skips this check):
    [{"xpath", "ranking", "scoring": {"nbr_rows"}, ...}]."""
    first = site["trained_urls"][0]
    body = {"action": "init_mapping", "url_file": first["url"], "page_url_current": first["original_url"],
            "sub_actions": ["main_list_containers" if site["kind"] == "list" else "main_detail_containers"]}
    headers = {"api-key": os.getenv("MINEXA_API_KEY", "").strip(), "Content-Type": "application/json"}
    response = httpx.post(MINEXA_DETECT_URL, headers=headers, json=body, timeout=120)
    if response.status_code >= 400:
        sys.exit(f"/detect_page/ failed: HTTP {response.status_code} {response.text[:500]}")
    found = []
    for interaction in response.json().get("guessed_ai_interactions") or []:
        for candidate in (interaction.get("values") or {}).get("container_xpath") or []:
            if isinstance(candidate, dict) and candidate.get("xpath") and candidate.get("status", "included") == "included":
                found.append(candidate)
    return sorted(found, key=lambda c: -float(c.get("ranking") or 0))


def pick_candidate(candidates: list[dict], ours, trees: list) -> dict | None:
    """The Minexa candidate for our container: the same element if Minexa offers it, else the best ranked one that
    contains it or sits inside it. It must match exactly one element on every page."""
    tree0 = trees[0]

    def related(el):
        return el is ours or ours in el.iterancestors() or el in ours.iterancestors()

    usable = [c for c in candidates if all(len(t.xpath(c["xpath"])) == 1 for t in trees)]
    for c in usable:
        if tree0.xpath(c["xpath"])[0] is ours:
            return c
    for c in usable:
        if related(tree0.xpath(c["xpath"])[0]):
            return c
    return None


def cmd_container(sites: dict, name: str, xpath: str | None, selector: str | None) -> None:
    site = sites[name]
    missing = [e["original_url"] for _, e in entries(site) if not e["url"]]
    if missing:
        sys.exit(f"{name}: {len(missing)} snapshot(s) missing, e.g. {missing[0]}")
    with httpx.Client(follow_redirects=True, timeout=60) as client:
        trained = [parse(client.get(e["url"]).text) for e in site["trained_urls"]]
        tests = [parse(client.get(e["url"]).text) for e in site["test_urls"]]

    if xpath or selector:
        el = (trained[0].xpath(xpath) or [None])[0] if xpath else css(trained[0], selector)[0]
        selector = selector or css_selector(el, trained + tests)
    elif site["kind"] == "list":
        el = find_list_container(trained[0])
        selector = css_selector(el, trained + tests) if el is not None else None
    else:
        el, selector = find_detail_container(trained)
    if el is None:
        sys.exit("no container found; pass --xpath or --selector")
    if not xpath:
        candidates = minexa_candidates(site)
        print(f"  Minexa offers {len(candidates)} container XPaths; ours: {el.getroottree().getpath(el)}")
        chosen = pick_candidate(candidates, el, trained + tests)
        if chosen is None:
            for c in candidates[:10]:
                print(f"    {c.get('ranking')}  rows={(c.get('scoring') or {}).get('nbr_rows')}  {c['xpath']}")
            sys.exit("  none of Minexa's XPaths is our container (or it does not match on every page); "
                     "pick one of the above with --xpath")
        rank = candidates.index(chosen) + 1
        print(f"  chosen Minexa candidate #{rank} (ranking {chosen.get('ranking')}, "
              f"rows {(chosen.get('scoring') or {}).get('nbr_rows')})")
        xpath = chosen["xpath"]
        el = trained[0].xpath(xpath)[0]
        selector = css_selector(el, trained + tests)

    print(f"  container_xpath    {xpath}")
    print(f"  container_selector {selector}")
    bad = 0
    for label, tree_list, urls in (("trained", trained, site["trained_urls"]), ("test", tests, site["test_urls"])):
        for tree, entry in zip(tree_list, urls):
            by_xpath = len(tree.xpath(xpath))
            by_css = len(css(tree, selector)) if selector else 0
            node = (tree.xpath(xpath) or css(tree, selector) or [None])[0] if (by_xpath or by_css) else None
            size = len(" ".join(text_of(node).split())) if node is not None else 0
            items = len([c for c in node if isinstance(c.tag, str)]) if node is not None else 0
            # Minexa gets only the XPath, so the CSS selector can't make up for an XPath that doesn't match
            flag = "ok " if by_xpath == 1 and size else "BAD"
            bad += flag == "BAD"
            print(f"  {flag} {label:7} xpath={by_xpath} css={by_css} children={items:4} text={size:7}  "
                  f"{entry['original_url']}")
    if bad:
        sys.exit(f"  not saved: the XPath must match exactly one element, with text, on every page ({bad} BAD)")
    if site.get("minexa_scraper_id") and site.get("container_xpath") and site["container_xpath"] != xpath:
        print(f"  container changed: scraper {site['minexa_scraper_id']} was built on the old one, cleared "
              f"(run `scraper` and `validate` again)")
        site["minexa_scraper_id"] = None
        site.pop("validated", None)
    site["container_xpath"], site["container_selector"] = xpath, selector
    save_sites(sites)


MINEXA_SCRAPER_URL = "https://api.minexa.ai/scrapernew/"


BLOCK_TAGS = {"address", "article", "aside", "blockquote", "dd", "details", "dialog", "div", "dl", "dt", "fieldset",
              "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li",
              "main", "nav", "ol", "p", "pre", "section", "summary", "table", "tr", "ul", "br", "caption",
              "thead", "tbody", "tfoot", "option", "select", "button", "label"}


def inner_text(el) -> str:
    """Close to the browser's innerText: inline text stays on one line, block elements start new lines,
    table cells are separated by tabs."""
    parts: list[str] = []

    def walk(node):
        if not isinstance(node.tag, str) or node.tag in SKIP_TAGS:
            return
        block = node.tag in BLOCK_TAGS
        if block:
            parts.append("\n")
        if node.tag in ("td", "th"):
            parts.append("\t")
        if node.text:
            parts.append(node.text)
        for child in node:
            walk(child)
            if child.tail:
                parts.append(child.tail)
        if block:
            parts.append("\n")

    walk(el)
    lines = []
    for line in "".join(parts).split("\n"):
        cells = [" ".join(c.split()) for c in line.split("\t")]
        line = "\t".join(c for c in cells if c)
        if line:
            lines.append(line)
    return "\n".join(lines)


def scraper_body(site: dict) -> dict:
    first = site["trained_urls"][0]
    with httpx.Client(follow_redirects=True, timeout=60) as client:
        tree = parse(client.get(first["url"]).text)
    nodes = tree.xpath(site["container_xpath"])
    if len(nodes) != 1 and site.get("container_selector"):
        nodes = css(tree, site["container_selector"])
    if len(nodes) != 1:
        sys.exit("container not found on the first trained page; run `container` first")
    return {
        "scraping": {"js_render": False, "proxy": "verified", "provider": "service3"},
        "look_for": inner_text(nodes[0]),
        "mode": site["kind"],
        "urls": [e["original_url"] for e in site["trained_urls"]],
        "xpath": site["container_xpath"],
        "file_urls": [e["url"] for e in site["trained_urls"]],
    }


def cmd_scraper(sites: dict, name: str, force: bool, interval: float, max_tries: int, suffix: str = "") -> None:
    """POST /scrapernew/ again and again until the response has a "request" key; the scraper id is response.id."""
    site = sites[name]
    if site.get("minexa_scraper_id") and not force:
        sys.exit(f"{name} already has scraper {site['minexa_scraper_id']} (use --force for a new one)")
    if not site.get("container_xpath") or any(not e["url"] for e in site["trained_urls"]):
        sys.exit(f"{name}: snapshots or container missing")
    api_key = os.getenv("MINEXA_API_KEY", "").strip()
    if not api_key:
        sys.exit("MINEXA_API_KEY is not set in .env")
    body = scraper_body(site)
    if suffix:  # makes the body differ from an earlier build; the same look_for goes out on every call of this build
        body["look_for"] += suffix
        print(f"  look_for suffix: {suffix!r}")
    start = time.monotonic()
    print(f"  look_for: {len(body['look_for'])} chars, {body['look_for'].count(chr(10)) + 1} lines; "
          f"{len(body['urls'])} trained URL(s), mode {body['mode']}")
    headers = {"api-key": api_key, "Content-Type": "application/json"}
    for attempt in range(1, max_tries + 1):
        try:
            # reset: true on the first call only (starts a fresh build); the follow-up calls poll without it
            payload = {**body, "reset": True} if attempt == 1 else body
            response = httpx.post(MINEXA_SCRAPER_URL, headers=headers, json=payload, timeout=120)
            data = response.json()
        except Exception as e:  # network error, timeout or non-JSON answer: try again
            print(f"  [{attempt}] error: {e}")
            time.sleep(interval)
            continue
        inner = data.get("response") if isinstance(data.get("response"), dict) else data
        progress = {k: data[k] for k in ("status", "step") if k in data}
        print(f"  [{attempt}] {time.monotonic() - start:6.1f}s HTTP {response.status_code}  "
              + (json.dumps(progress, ensure_ascii=False) if progress else f"keys={sorted(data)}"))
        if response.status_code >= 400:  # an error answer will not change by asking again
            sys.exit(f"  /scrapernew/ error: {json.dumps(data)[:1000]}")
        if "request" in data or (isinstance(inner, dict) and "request" in inner):
            scraper_id = inner.get("id") if isinstance(inner, dict) else None
            if scraper_id is None:
                sys.exit(f"'request' found but no response.id: {json.dumps(data)[:1000]}")
            site["minexa_scraper_id"] = int(scraper_id)
            # the report's Training (s) for Minexa: first /scrapernew/ call to scraper id
            site["minexa_build_s"] = round(time.monotonic() - start, 1)
            save_sites(sites)
            # keep what was sent and what came back, next to the other scrapers' files
            body_path = ROOT / f"{name}_scraper_{scraper_id}_body.json"
            body_path.write_text(json.dumps(body, indent=2, ensure_ascii=False), encoding="utf-8")
            response_path = ROOT / f"{name}_scraper_{scraper_id}_response.json"
            response_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
            print(f"  scraper id {scraper_id} after {time.monotonic() - start:.1f}s")
            print(f"  saved {body_path.name} and {response_path.name}")
            return
        time.sleep(interval)
    sys.exit(f"no 'request' key after {max_tries} tries; last response: {json.dumps(data)[:1000]}")


MINEXA_DATA_URL = "https://api.minexa.ai/data/"
VALIDATION_DIR = ROOT / "validation"
MIN_COVERAGE = 0.30      # share of the container text (by characters) found in the scraper's values
LIST_COUNT_TOLERANCE = 0.10


def _flatten(value) -> list[str]:
    if isinstance(value, dict):
        return [s for v in value.values() for s in _flatten(v)]
    if isinstance(value, list):
        return [s for v in value for s in _flatten(v)]
    return [] if value is None else [str(value)]


def _norm_text(text: str) -> str:
    return " ".join(text.lower().split())


def _filled(value) -> bool:
    return any(s.strip() for s in _flatten(value))


def minexa_data(scraper_id: int, entries_: list[dict], api_key: str) -> list[dict]:
    """POST /data/ for these URL entries (following meta.next), returns the response entries in request order."""
    body = {"batches": [{"scraper_id": scraper_id, "columns": ["top_500"],
                         "urls": [e["original_url"] for e in entries_], "file_urls": [e["url"] for e in entries_]}],
            "threads": 4}
    headers = {"api-key": api_key, "Content-Type": "application/json"}
    out, token = [], None
    while True:
        response = httpx.post(MINEXA_DATA_URL, headers=headers, json={**body, "next": token} if token else body,
                              timeout=300)
        payload = response.json()
        if response.status_code >= 400:
            sys.exit(f"/data/ failed: HTTP {response.status_code} {json.dumps(payload)[:500]}")
        out += [b for b in payload.get("response") or [] if isinstance(b, dict)]
        token = (payload.get("meta") or {}).get("next")
        if not token:
            return out


def list_item_count(container) -> int:
    """Items of the main kind: same tag as the most common kind, sharing at least one class with it (featured,
    boosted or promoted items carry extra classes but are still items). Without classes, the same tag."""
    children = [c for c in container if isinstance(c.tag, str)]
    if not children:
        return 0
    tag, classes = Counter(_sig(c) for c in children).most_common(1)[0][0]
    return sum(1 for c in children if c.tag == tag and (not classes or set(classes) & set(_sig(c)[1])))


def cmd_validate(sites: dict, name: str, verbose: bool = False) -> None:
    """Runs the scraper on the trained and the test pages and checks that it is SET UP right (it runs, returns rows,
    reads the container). It does not check whether values are right: a scraper that gets fields wrong can still pass."""
    site = sites[name]
    if not site.get("minexa_scraper_id"):
        sys.exit(f"{name} has no minexa_scraper_id; run `scraper` first")
    api_key = os.getenv("MINEXA_API_KEY", "").strip()
    trained, tests = site["trained_urls"], site["test_urls"]
    answer = minexa_data(int(site["minexa_scraper_id"]), trained + tests, api_key)
    VALIDATION_DIR.mkdir(exist_ok=True)
    (VALIDATION_DIR / f"{name}.json").write_text(json.dumps(answer, indent=2, ensure_ascii=False))

    failures, warnings, low_coverage = [], [], []
    if len(answer) != len(trained) + len(tests):
        failures.append(f"{len(answer)} response entries for {len(trained) + len(tests)} URLs")
    rows_by_page = []
    for i, entry in enumerate(trained + tests):
        got = answer[i] if i < len(answer) else {}
        rows = [r for r in (got.get("results") or []) if isinstance(r, dict)] if isinstance(got, dict) else []
        # empty rows (Minexa sets error NO_COLUMNS_EXTRACTED on them) are dropped, as the benchmark does
        rows_by_page.append(minexa_rows(rows))

    with httpx.Client(follow_redirects=True, timeout=60) as client:
        print(f"  {'page':7} {'rows':>5} {'items':>5} {'coverage':>8}  url")
        for i, entry in enumerate(trained + tests):
            label = "trained" if i < len(trained) else "test"
            rows = rows_by_page[i]
            tree = parse(client.get(entry["url"]).text)
            nodes = tree.xpath(site["container_xpath"]) or css(tree, site["container_selector"])
            container = nodes[0]
            values = _norm_text(" | ".join(s for r in rows for s in _flatten(r)))
            # table cells are tab-separated on one line: check each cell on its own
            lines = [_norm_text(cell) for line in inner_text(container).split("\n") for cell in line.split("\t")]

            def _cov(chunks):
                total = sum(len(c) for c in chunks)
                return sum(len(c) for c in chunks if c in values) / total if total else 0.0
            # the higher of: all text, and each distinct text once (repeated labels such as "Result Win" x6 would
            # otherwise dominate; on other pages repeated text is real data)
            coverage = max(_cov(lines), _cov(list(dict.fromkeys(lines))))
            items = 1 if site["kind"] == "detail" else list_item_count(container)
            print(f"  {label:7} {len(rows):5} {items:5} {coverage:8.0%}  {entry['original_url']}")
            if label != "test":
                continue
            error = answer[i].get("error") if i < len(answer) and isinstance(answer[i], dict) else None
            if error:
                failures.append(f"error on {entry['original_url']}: {error}")
            if not rows:
                failures.append(f"0 rows on {entry['original_url']}")
            elif site["kind"] == "list" and abs(len(rows) - items) > max(1, LIST_COUNT_TOLERANCE * items):
                if len(rows) < items:  # items missed: wrong container or a broken scraper
                    failures.append(f"{len(rows)} rows but {items} items in the container on {entry['original_url']}")
                else:  # every item plus extra rows (ads, buttons, footnotes...): an accuracy issue, scored later
                    print(f"  WARN  {len(rows)} rows for {items} items (extra non-item rows) on {entry['original_url']}")
            if rows and coverage < MIN_COVERAGE:
                # a list whose row count matches the page exactly reads the right container: low coverage there is
                # missed columns (accuracy), so only a warning
                if site["kind"] == "list" and len(rows) == items:
                    print(f"  WARN  coverage {coverage:.0%} < {MIN_COVERAGE:.0%} but rows match on {entry['original_url']}")
                else:
                    low_coverage.append(f"coverage {coverage:.0%} < {MIN_COVERAGE:.0%} on {entry['original_url']}")

    # a wrong container reads little on every page; low coverage on a minority of test pages is the scraper
    # generalising badly to those pages (accuracy), so only a warning
    if len(low_coverage) > len(tests) / 2:
        failures += low_coverage
    else:
        for w in low_coverage:
            print(f"  WARN  {w} (minority of test pages)")
    columns = sorted({k for rows in rows_by_page for r in rows for k in r})
    n_tr = len(trained)

    def fill(pages):
        return {c: sum(1 for rows in pages if any(_filled(r.get(c)) for r in rows)) for c in columns}

    fill_tr, fill_te = fill(rows_by_page[:n_tr]), fill(rows_by_page[n_tr:])
    print(f"\n  {len(columns)} columns; filled on trained / test pages" + ("" if verbose else " (problem columns only, -v for all)"))
    for c in columns:
        flag = ""
        if fill_tr[c] == 0 and fill_te[c] == 0:
            flag = "  <- empty everywhere"
            warnings.append(f"column {c!r} empty on every page")
        elif fill_tr[c] >= 0.75 * n_tr and fill_te[c] == 0:
            flag = "  <- filled when trained, empty on every test page"
            warnings.append(f"column {c!r} filled on trained pages but empty on all test pages")
        if verbose or flag:
            print(f"    {c[:60]:60} {fill_tr[c]}/{n_tr}  {fill_te[c]}/{len(tests)}{flag}")
    column_warnings = [w for w in warnings if w.startswith("column ")]
    if columns and len(column_warnings) > len(columns) / 2:
        failures.append(f"{len(warnings)} of {len(columns)} columns are dead on the test pages")

    for f in failures:
        print(f"  FAIL  {f}")
    site["validated"] = not failures
    save_sites(sites)
    print(f"\n  {name}: {'VALIDATED' if not failures else 'NOT validated'} "
          f"(raw answer in validation/{name}.json)")


def cmd_status(sites: dict, names: list[str]) -> None:
    for name in names or sites:
        site = sites[name]
        snap = sum(1 for _, e in entries(site) if e["url"])
        total = sum(1 for _ in entries(site))
        print(f"{name:32} {site['kind']:6} snapshots {snap}/{total}  "
              f"container {'yes' if site.get('container_xpath') else 'no ':3}  "
              f"scraper {site.get('minexa_scraper_id') or '-'}  validated {site.get('validated', '-')}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("snapshot"); p.add_argument("site"); p.add_argument("--force", action="store_true")
    p.add_argument("--delay", type=float, default=1.5, help="seconds between page fetches (robots Crawl-delay wins if larger)")
    p = sub.add_parser("add"); p.add_argument("site"); p.add_argument("lines", nargs="*",
                                                                     help="JSON lines; read from stdin if none")
    p = sub.add_parser("container"); p.add_argument("site"); p.add_argument("--xpath"); p.add_argument("--selector")
    p = sub.add_parser("scraper"); p.add_argument("site"); p.add_argument("--force", action="store_true")
    p.add_argument("--interval", type=float, default=5.0); p.add_argument("--max-tries", type=int, default=60)
    p.add_argument("--suffix", default="", help="text appended to look_for (same on every call), to force a fresh build")
    p = sub.add_parser("validate"); p.add_argument("site"); p.add_argument("-v", "--verbose", action="store_true")
    p = sub.add_parser("status"); p.add_argument("sites", nargs="*")
    args = parser.parse_args()

    sites = load_sites()
    if getattr(args, "site", None) and args.site not in sites:
        sys.exit(f"unknown site {args.site}; known: {', '.join(sites)}")
    if args.cmd == "snapshot":
        cmd_snapshot(sites, args.site, args.force, args.delay)
    elif args.cmd == "add":
        lines = args.lines or [line for line in sys.stdin.read().splitlines() if line.strip()]
        cmd_add(sites, args.site, lines)
    elif args.cmd == "container":
        cmd_container(sites, args.site, args.xpath, args.selector)
    elif args.cmd == "validate":
        cmd_validate(sites, args.site, args.verbose)
    elif args.cmd == "scraper":
        cmd_scraper(sites, args.site, args.force, args.interval, args.max_tries, args.suffix)
    else:
        cmd_status(sites, args.sites)


if __name__ == "__main__":
    main()
