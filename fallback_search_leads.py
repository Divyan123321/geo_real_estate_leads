#!/usr/bin/env python3
"""Fallback real-estate email lead scraper using web search + site crawling."""

import argparse
import concurrent.futures
import random
import re
import time
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import parse_qs, quote_plus, urljoin, urlparse

import base64

import pandas as pd
import requests
from bs4 import BeautifulSoup
from tqdm import tqdm

EMAIL_REGEX = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
REQUEST_TIMEOUT = 20

SEARCH_BASE = "https://www.bing.com/search?q={query}&first={offset}"

REAL_ESTATE_KEYWORDS = {
    "real estate",
    "realtor",
    "broker",
    "property",
    "homes for sale",
    "listing agent",
    "buyers agent",
}

BLOCKED_DOMAINS = {
    "google.com",
    "bing.com",
    "youtube.com",
    "facebook.com",
    "instagram.com",
    "x.com",
    "twitter.com",
    "linkedin.com",
    "wikipedia.org",
    "yelp.com",
    "zillow.com",
    "realtor.com",
    "trulia.com",
}

CITY_QUERIES = [
    # USA
    "Dallas TX USA",
    "Houston TX USA",
    "Austin TX USA",
    "San Diego CA USA",
    "Los Angeles CA USA",
    "Phoenix AZ USA",
    "Seattle WA USA",
    "Denver CO USA",
    "Boston MA USA",
    "Miami FL USA",
    "Orlando FL USA",
    "Atlanta GA USA",
    "Nashville TN USA",
    "Charlotte NC USA",
    "Chicago IL USA",
    "New York NY USA",
    "Philadelphia PA USA",
    "San Jose CA USA",
    "Portland OR USA",
    "Las Vegas NV USA",
    # New Zealand
    "Auckland New Zealand",
    "Wellington New Zealand",
    "Christchurch New Zealand",
    "Hamilton New Zealand",
    "Tauranga New Zealand",
    "Dunedin New Zealand",
    # Other developed countries
    "Sydney Australia",
    "Melbourne Australia",
    "Toronto Canada",
    "Vancouver Canada",
    "London United Kingdom",
    "Manchester United Kingdom",
    "Dublin Ireland",
    "Singapore",
]


@dataclass(frozen=True)
class CandidateSite:
    city: str
    url: str


class FallbackLeadScraper:
    def __init__(
        self,
        target: int,
        output: str,
        search_pages: int,
        max_candidates: int,
        workers: int,
        max_emails_per_site: int,
        delay_min: float,
        delay_max: float,
        debug: bool,
    ) -> None:
        self.target = target
        self.output = output
        self.search_pages = search_pages
        self.max_candidates = max_candidates
        self.workers = workers
        self.max_emails_per_site = max(1, max_emails_per_site)
        self.delay_min = min(delay_min, delay_max)
        self.delay_max = max(delay_min, delay_max)
        self.debug = debug

        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "en-US,en;q=0.9",
            }
        )

        self.unique_emails: Set[str] = set()
        self.unique_sites: Set[str] = set()
        self.rows: List[Dict[str, str]] = []
        self.site_cache: Dict[str, Set[str]] = {}

    def log(self, msg: str) -> None:
        if self.debug:
            print(msg)

    def delay(self) -> None:
        time.sleep(random.uniform(self.delay_min, self.delay_max))

    @staticmethod
    def normalize_url(url: str, base_url: str = "") -> Optional[str]:
        if not url:
            return None
        cleaned = url.strip()
        if cleaned.startswith("mailto:") or cleaned.startswith("tel:"):
            return None
        if cleaned.startswith("//"):
            cleaned = f"https:{cleaned}"
        if cleaned.startswith("/"):
            cleaned = urljoin(base_url, cleaned)
        parsed = urlparse(cleaned)
        if not parsed.scheme:
            cleaned = f"https://{cleaned}"
            parsed = urlparse(cleaned)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return None
        return f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")

    @staticmethod
    def domain(url: str) -> str:
        return urlparse(url).netloc.lower().replace("www.", "")

    def is_blocked_domain(self, url: str) -> bool:
        d = self.domain(url)
        return any(d.endswith(blocked) for blocked in BLOCKED_DOMAINS)

    @staticmethod
    def decode_bing_link(url: str) -> str:
        parsed = urlparse(url)
        if "bing.com" not in parsed.netloc.lower() or not parsed.path.startswith("/ck/"):
            return url

        qs = parse_qs(parsed.query)
        u_values = qs.get("u", [])
        if not u_values:
            return url
        raw = u_values[0]

        if raw.startswith("http://") or raw.startswith("https://"):
            return raw

        # Bing often packs destination in base64 under "u=a1...".
        encoded = raw[2:] if raw.startswith("a1") else raw
        encoded = encoded.replace("-", "+").replace("_", "/")
        padded = encoded + "=" * (-len(encoded) % 4)
        try:
            decoded = base64.b64decode(padded).decode("utf-8", errors="ignore")
        except Exception:
            return url
        if decoded.startswith("http://") or decoded.startswith("https://"):
            return decoded
        return url

    def get_html(self, url: str, retries: int = 2) -> Optional[str]:
        for attempt in range(1, retries + 1):
            self.delay()
            try:
                resp = self.session.get(url, timeout=REQUEST_TIMEOUT)
            except requests.RequestException:
                continue
            if self.debug:
                self.log(f"[http] {url} -> {resp.status_code}")
            if resp.status_code == 200:
                return resp.text
            if resp.status_code not in {403, 429, 500, 502, 503, 504}:
                return None
            if attempt < retries:
                time.sleep(0.4 * attempt)
        return None

    def build_queries(self) -> List[str]:
        templates = [
            '"real estate agent" "{city}" "contact us"',
            '"realtor" "{city}" "email"',
            '"brokerage" "{city}" "team"',
        ]
        queries = []
        for city in CITY_QUERIES:
            for template in templates:
                queries.append(template.format(city=city))
        return queries

    def search_bing(self, query: str, page_index: int) -> List[str]:
        offset = 1 + (page_index * 10)
        url = SEARCH_BASE.format(query=quote_plus(query), offset=offset)
        html = self.get_html(url, retries=2)
        if not html:
            return []
        soup = BeautifulSoup(html, "html.parser")
        links: List[str] = []
        for anchor in soup.select("li.b_algo h2 a"):
            href = anchor.get("href", "")
            if not href:
                continue
            decoded = self.decode_bing_link(href)
            normalized = self.normalize_url(decoded, "https://www.bing.com")
            if not normalized:
                continue
            if self.is_blocked_domain(normalized):
                continue
            links.append(normalized)
        return links

    def discover_candidate_sites(self) -> List[CandidateSite]:
        queries = self.build_queries()
        candidates: List[CandidateSite] = []
        seen_urls: Set[str] = set()
        for query in tqdm(queries, desc="Search queries", unit="query"):
            city_hint = ""
            for city in CITY_QUERIES:
                if city in query:
                    city_hint = city
                    break
            for page_idx in range(self.search_pages):
                links = self.search_bing(query, page_idx)
                for link in links:
                    site = self.normalize_url(link)
                    if not site or site in seen_urls:
                        continue
                    seen_urls.add(site)
                    candidates.append(CandidateSite(city=city_hint, url=site))
                    if len(candidates) >= self.max_candidates:
                        return candidates
        return candidates

    @staticmethod
    def clean_email(email: str) -> Optional[str]:
        normalized = email.strip().strip(".,;:!?)(").lower()
        if not normalized or "@" not in normalized:
            return None
        local, domain = normalized.split("@", 1)
        if not local or not domain:
            return None
        if normalized.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico")):
            return None
        blocked_domains = {"example.com", "example.org", "test.com", "realtor-help.invalid"}
        if domain in blocked_domains:
            return None
        blocked_locals = {"noreply", "no-reply", "donotreply", "test", "example"}
        if local in blocked_locals:
            return None
        return normalized

    def extract_emails(self, text: str) -> Set[str]:
        emails = set()
        for raw in EMAIL_REGEX.findall(text):
            cleaned = self.clean_email(raw)
            if cleaned:
                emails.add(cleaned)
        return emails

    def is_real_estate_relevant(self, text: str) -> bool:
        lowered = text.lower()
        return any(keyword in lowered for keyword in REAL_ESTATE_KEYWORDS)

    @staticmethod
    def score_email(website: str, email: str) -> int:
        local, domain = email.split("@", 1)
        site_domain = urlparse(website).netloc.lower().replace("www.", "")
        email_domain = domain.lower().replace("www.", "")
        score = 0
        if site_domain and email_domain == site_domain:
            score += 70
        elif email_domain in {"gmail.com", "yahoo.com", "hotmail.com", "outlook.com"}:
            score += 5
        role_locals = {"info", "contact", "support", "hello", "office", "team", "admin", "sales"}
        if local in role_locals:
            score -= 5
        if "." in local:
            score += 3
        return score

    @staticmethod
    def extract_name_and_brokerage(soup: BeautifulSoup, site_url: str) -> Tuple[str, str]:
        title = soup.title.get_text(" ", strip=True) if soup.title else ""
        h1 = soup.select_one("h1")
        heading = h1.get_text(" ", strip=True) if h1 else ""
        name = heading or title or urlparse(site_url).netloc
        brokerage = title or heading or urlparse(site_url).netloc
        # Clean oversized strings.
        name = re.sub(r"\s+", " ", name).strip()[:120]
        brokerage = re.sub(r"\s+", " ", brokerage).strip()[:120]
        return name, brokerage

    def scrape_site(self, candidate: CandidateSite) -> List[Dict[str, str]]:
        base_site = self.normalize_url(candidate.url)
        if not base_site:
            return []
        if base_site in self.site_cache:
            emails = self.site_cache[base_site]
            if not emails:
                return []
            # Use cached emails but we still need display fields.
            try:
                html = self.get_html(base_site, retries=1) or ""
                soup = BeautifulSoup(html, "html.parser")
            except Exception:
                soup = BeautifulSoup("", "html.parser")
            name, brokerage = self.extract_name_and_brokerage(soup, base_site)
            selected = sorted(emails, key=lambda e: self.score_email(base_site, e), reverse=True)[
                : self.max_emails_per_site
            ]
            return [
                {
                    "name": name,
                    "brokerage": brokerage,
                    "city": candidate.city,
                    "website": base_site,
                    "email": email,
                }
                for email in selected
            ]

        html = self.get_html(base_site, retries=2)
        if not html:
            self.site_cache[base_site] = set()
            return []

        soup = BeautifulSoup(html, "html.parser")
        page_text = soup.get_text(" ", strip=True)
        if not self.is_real_estate_relevant(page_text):
            self.site_cache[base_site] = set()
            return []

        found = set(self.extract_emails(html + " " + page_text))
        if len(found) < self.max_emails_per_site:
            for path in ("/contact", "/about", "/team"):
                sub_url = urljoin(f"{base_site.rstrip('/')}/", path.lstrip("/"))
                sub_html = self.get_html(sub_url, retries=1)
                if not sub_html:
                    continue
                sub_soup = BeautifulSoup(sub_html, "html.parser")
                found.update(self.extract_emails(sub_html + " " + sub_soup.get_text(" ", strip=True)))
                if len(found) >= self.max_emails_per_site:
                    break

        self.site_cache[base_site] = found
        if not found:
            return []

        selected = sorted(found, key=lambda e: self.score_email(base_site, e), reverse=True)[
            : self.max_emails_per_site
        ]
        name, brokerage = self.extract_name_and_brokerage(soup, base_site)

        out = []
        for email in selected:
            out.append(
                {
                    "name": name,
                    "brokerage": brokerage,
                    "city": candidate.city,
                    "website": base_site,
                    "email": email,
                }
            )
        return out

    def run(self) -> None:
        run_started = time.perf_counter()
        last_lead_time = run_started

        candidates = self.discover_candidate_sites()
        self.log(f"Discovered {len(candidates)} candidate sites.")

        progress = tqdm(total=self.target, desc="Unique emails", unit="email")
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=self.workers) as executor:
                future_map = {executor.submit(self.scrape_site, candidate): candidate for candidate in candidates}
                for future in concurrent.futures.as_completed(future_map):
                    rows = future.result()
                    if not rows:
                        continue
                    for row in rows:
                        if len(self.unique_emails) >= self.target:
                            break
                        email = row["email"]
                        website = row["website"]
                        if email in self.unique_emails:
                            continue
                        self.unique_emails.add(email)
                        self.unique_sites.add(website)
                        self.rows.append(row)

                        now = time.perf_counter()
                        lead_num = len(self.unique_emails)
                        lead_secs = now - last_lead_time
                        elapsed = now - run_started
                        avg = elapsed / lead_num if lead_num else 0
                        print(
                            f"[timing] lead #{lead_num}: {lead_secs:.2f}s "
                            f"(avg {avg:.2f}s/lead, elapsed {elapsed:.2f}s)"
                        )
                        last_lead_time = now
                        progress.update(1)
                    if len(self.unique_emails) >= self.target:
                        break
        finally:
            progress.close()

        df = pd.DataFrame(self.rows, columns=["name", "brokerage", "city", "website", "email"])
        df.drop_duplicates(subset=["email"], inplace=True)
        df.to_csv(self.output, index=False)
        print(
            f"Saved {len(df)} unique leads to {self.output}. "
            f"Target was {self.target}. Unique websites: {len(self.unique_sites)}."
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fallback scraper: search web for real-estate websites and extract emails."
    )
    parser.add_argument("--target", type=int, default=100, help="Unique email target.")
    parser.add_argument("--output", default="real_estate_leads.csv", help="Output CSV path.")
    parser.add_argument("--search-pages", type=int, default=1, help="Bing pages per query.")
    parser.add_argument("--max-candidates", type=int, default=1200, help="Max websites to crawl.")
    parser.add_argument("--workers", type=int, default=16, help="Concurrent website workers.")
    parser.add_argument("--max-emails-per-site", type=int, default=2, help="Max emails per website.")
    parser.add_argument("--delay-min", type=float, default=0.15, help="Minimum request delay in seconds.")
    parser.add_argument("--delay-max", type=float, default=0.5, help="Maximum request delay in seconds.")
    parser.add_argument("--debug", action="store_true", help="Enable debug logs.")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    scraper = FallbackLeadScraper(
        target=args.target,
        output=args.output,
        search_pages=args.search_pages,
        max_candidates=args.max_candidates,
        workers=args.workers,
        max_emails_per_site=args.max_emails_per_site,
        delay_min=args.delay_min,
        delay_max=args.delay_max,
        debug=args.debug,
    )
    scraper.run()


if __name__ == "__main__":
    main()
