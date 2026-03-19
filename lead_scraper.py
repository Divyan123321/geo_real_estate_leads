#!/usr/bin/env python3
"""Fast real-estate lead scraper using Google Places API + normal requests crawl."""

import argparse
import os
import random
import re
import time
from typing import Dict, List, Optional, Set
from urllib.parse import urljoin, urlparse

import pandas as pd
import requests
from bs4 import BeautifulSoup
from tqdm import tqdm

EMAIL_REGEX = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
TEXT_SEARCH_URL = "https://maps.googleapis.com/maps/api/place/textsearch/json"
PLACE_DETAILS_URL = "https://maps.googleapis.com/maps/api/place/details/json"


CITIES_BY_COUNTRY: Dict[str, List[str]] = {
    "us": [
        "New York, NY, USA",
        "Los Angeles, CA, USA",
        "Chicago, IL, USA",
        "Houston, TX, USA",
        "Phoenix, AZ, USA",
        "Philadelphia, PA, USA",
        "San Antonio, TX, USA",
        "San Diego, CA, USA",
        "Dallas, TX, USA",
        "Austin, TX, USA",
        "Jacksonville, FL, USA",
        "San Jose, CA, USA",
        "Fort Worth, TX, USA",
        "Columbus, OH, USA",
        "Charlotte, NC, USA",
        "Indianapolis, IN, USA",
        "Seattle, WA, USA",
        "Denver, CO, USA",
        "Boston, MA, USA",
        "Nashville, TN, USA",
        "Miami, FL, USA",
        "Atlanta, GA, USA",
    ],
    "nz": [
        "Auckland, New Zealand",
        "Wellington, New Zealand",
        "Christchurch, New Zealand",
        "Hamilton, New Zealand",
        "Tauranga, New Zealand",
        "Dunedin, New Zealand",
        "Palmerston North, New Zealand",
        "Nelson, New Zealand",
    ],
    "ca": [
        "Toronto, Canada",
        "Vancouver, Canada",
        "Calgary, Canada",
        "Ottawa, Canada",
        "Edmonton, Canada",
    ],
    "au": [
        "Sydney, Australia",
        "Melbourne, Australia",
        "Brisbane, Australia",
        "Perth, Australia",
        "Adelaide, Australia",
    ],
    "uk": [
        "London, United Kingdom",
        "Manchester, United Kingdom",
        "Birmingham, United Kingdom",
        "Leeds, United Kingdom",
        "Glasgow, United Kingdom",
    ],
    "ie": [
        "Dublin, Ireland",
        "Cork, Ireland",
        "Galway, Ireland",
    ],
    "sg": [
        "Singapore",
    ],
}

DEVELOPED_SET = ["us", "nz", "ca", "au", "uk", "ie", "sg"]


class GoogleRealEstateLeads:
    def __init__(
        self,
        api_key: str,
        target: int,
        output: str,
        countries: List[str],
        max_pages_per_city: int,
        max_emails_per_site: int,
        api_delay_min: float,
        api_delay_max: float,
        site_delay_min: float,
        site_delay_max: float,
        timeout_seconds: int,
        max_retries: int,
        debug: bool,
    ) -> None:
        self.api_key = api_key
        self.target = target
        self.output = output
        self.countries = countries
        self.max_pages_per_city = max_pages_per_city
        self.max_emails_per_site = max(1, max_emails_per_site)
        self.api_delay_min = min(api_delay_min, api_delay_max)
        self.api_delay_max = max(api_delay_min, api_delay_max)
        self.site_delay_min = min(site_delay_min, site_delay_max)
        self.site_delay_max = max(site_delay_min, site_delay_max)
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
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
        self.seen_place_ids: Set[str] = set()
        self.site_cache: Dict[str, Set[str]] = {}
        self.rows: List[Dict[str, str]] = []

    def log(self, message: str) -> None:
        if self.debug:
            print(message)

    def api_delay(self) -> None:
        time.sleep(random.uniform(self.api_delay_min, self.api_delay_max))

    def site_delay(self) -> None:
        time.sleep(random.uniform(self.site_delay_min, self.site_delay_max))

    @staticmethod
    def normalize_url(url: str, base: str = "") -> Optional[str]:
        if not url:
            return None
        cleaned = url.strip()
        if cleaned.startswith("mailto:") or cleaned.startswith("tel:"):
            return None
        if cleaned.startswith("//"):
            cleaned = f"https:{cleaned}"
        if cleaned.startswith("/"):
            cleaned = urljoin(base, cleaned)
        parsed = urlparse(cleaned)
        if not parsed.scheme:
            cleaned = f"https://{cleaned}"
            parsed = urlparse(cleaned)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return None
        return f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")

    @staticmethod
    def _name_tokens(name: str) -> Set[str]:
        raw = re.findall(r"[a-z]+", name.lower())
        blocked = {"real", "estate", "realty", "team", "group", "homes"}
        return {token for token in raw if len(token) >= 3 and token not in blocked}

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

    def extract_emails(self, html: str) -> Set[str]:
        soup = BeautifulSoup(html, "html.parser")
        text = soup.get_text(" ", strip=True)
        candidates = EMAIL_REGEX.findall(text + " " + html)
        found: Set[str] = set()
        for email in candidates:
            cleaned = self.clean_email(email)
            if cleaned:
                found.add(cleaned)
        return found

    def api_get(self, url: str, params: Dict[str, str]) -> Optional[Dict]:
        payload = dict(params)
        payload["key"] = self.api_key
        for attempt in range(1, self.max_retries + 1):
            self.api_delay()
            try:
                response = self.session.get(url, params=payload, timeout=self.timeout_seconds)
            except requests.RequestException:
                continue
            self.log(f"[maps] {response.url} -> {response.status_code}")
            if response.status_code != 200:
                if attempt < self.max_retries:
                    time.sleep(attempt * 0.5)
                continue
            try:
                return response.json()
            except ValueError:
                return None
        return None

    def search_places(self, city_query: str) -> List[Dict[str, str]]:
        places: List[Dict[str, str]] = []
        next_page_token = None
        for page in range(self.max_pages_per_city):
            params = {"query": f"real estate agent in {city_query}"}
            if next_page_token:
                # Google needs a short wait before pagetoken becomes valid.
                time.sleep(2.2)
                params["pagetoken"] = next_page_token

            payload = self.api_get(TEXT_SEARCH_URL, params)
            if not payload:
                break
            status = payload.get("status", "")
            if status in {"REQUEST_DENIED", "INVALID_REQUEST"}:
                self.log(f"[maps] {city_query} failed: {status} {payload.get('error_message', '')}")
                break

            for item in payload.get("results", []):
                place_id = item.get("place_id", "")
                if not place_id or place_id in self.seen_place_ids:
                    continue
                self.seen_place_ids.add(place_id)
                places.append(
                    {
                        "place_id": place_id,
                        "name": item.get("name", "").strip(),
                        "city": city_query,
                    }
                )

            next_page_token = payload.get("next_page_token")
            if not next_page_token:
                break

            self.log(f"[maps] {city_query} page {page + 1}: +{len(payload.get('results', []))} places")
        return places

    def place_details(self, place_id: str) -> Dict[str, str]:
        payload = self.api_get(
            PLACE_DETAILS_URL,
            {"place_id": place_id, "fields": "name,website,formatted_address"},
        )
        if not payload:
            return {"name": "", "website": "", "formatted_address": ""}
        result = payload.get("result", {})
        return {
            "name": result.get("name", "").strip(),
            "website": result.get("website", "").strip(),
            "formatted_address": result.get("formatted_address", "").strip(),
        }

    def fetch_html(self, url: str) -> Optional[str]:
        for attempt in range(1, self.max_retries + 1):
            self.site_delay()
            try:
                response = self.session.get(url, timeout=self.timeout_seconds)
            except requests.RequestException:
                continue
            self.log(f"[site] {url} -> {response.status_code}")
            if response.status_code == 200:
                return response.text
            if response.status_code not in {403, 429, 500, 502, 503, 504}:
                return None
            if attempt < self.max_retries:
                time.sleep(attempt * 0.5)
        return None

    def score_email(self, place_name: str, website: str, email: str) -> int:
        local, domain = email.split("@", 1)
        score = 0
        website_domain = urlparse(website).netloc.lower().replace("www.", "")
        email_domain = domain.lower().replace("www.", "")
        if website_domain and email_domain == website_domain:
            score += 60
        elif email_domain in {"gmail.com", "yahoo.com", "hotmail.com", "outlook.com"}:
            score += 10

        role_locals = {"info", "contact", "support", "hello", "office", "admin", "team", "sales"}
        if local in role_locals:
            score -= 5

        for token in self._name_tokens(place_name):
            if token in local:
                score += 20
        return score

    def select_best_emails(self, place_name: str, website: str, emails: Set[str]) -> List[str]:
        if not emails:
            return []
        ranked = sorted(
            emails,
            key=lambda e: self.score_email(place_name, website, e),
            reverse=True,
        )
        return ranked[: self.max_emails_per_site]

    def scrape_site_for_emails(self, website: str) -> Set[str]:
        if website in self.site_cache:
            return self.site_cache[website]

        found: Set[str] = set()
        home = self.fetch_html(website)
        if home:
            found.update(self.extract_emails(home))

        if len(found) < self.max_emails_per_site:
            for path in ("/contact", "/about", "/team"):
                page_url = urljoin(f"{website.rstrip('/')}/", path.lstrip("/"))
                html = self.fetch_html(page_url)
                if not html:
                    continue
                found.update(self.extract_emails(html))
                if len(found) >= self.max_emails_per_site:
                    break

        self.site_cache[website] = found
        return found

    def city_queries(self) -> List[str]:
        queries: List[str] = []
        seen = set()
        for country in self.countries:
            for city in CITIES_BY_COUNTRY.get(country, []):
                if city not in seen:
                    seen.add(city)
                    queries.append(city)
        return queries

    def run(self) -> None:
        cities = self.city_queries()
        if not cities:
            raise SystemExit("No valid city list found for selected countries.")

        run_started = time.perf_counter()
        last_lead_timestamp = run_started
        progress = tqdm(total=self.target, desc="Unique emails", unit="email")
        try:
            for city in cities:
                if len(self.unique_emails) >= self.target:
                    break
                places = self.search_places(city)
                for place in places:
                    if len(self.unique_emails) >= self.target:
                        break

                    details = self.place_details(place["place_id"])
                    site = self.normalize_url(details.get("website", ""))
                    if not site:
                        continue

                    emails = self.scrape_site_for_emails(site)
                    selected = self.select_best_emails(
                        details.get("name", "") or place["name"],
                        site,
                        emails,
                    )
                    for email in selected:
                        if email in self.unique_emails:
                            continue
                        self.unique_emails.add(email)
                        agency_name = details.get("name", "") or place["name"]
                        self.rows.append(
                            {
                                "name": agency_name,
                                "brokerage": agency_name,
                                "city": place["city"],
                                "website": site,
                                "email": email,
                            }
                        )
                        now = time.perf_counter()
                        lead_number = len(self.unique_emails)
                        lead_seconds = now - last_lead_timestamp
                        elapsed_seconds = now - run_started
                        avg_seconds = elapsed_seconds / lead_number if lead_number else 0.0
                        print(
                            f"[timing] lead #{lead_number}: {lead_seconds:.2f}s "
                            f"(avg {avg_seconds:.2f}s/lead, elapsed {elapsed_seconds:.2f}s)"
                        )
                        last_lead_timestamp = now
                        progress.update(1)
                        if len(self.unique_emails) >= self.target:
                            break
        finally:
            progress.close()

        df = pd.DataFrame(self.rows, columns=["name", "brokerage", "city", "website", "email"])
        df.drop_duplicates(subset=["email"], inplace=True)
        df.to_csv(self.output, index=False)
        print(f"Saved {len(df)} unique leads to {self.output}. Target was {self.target}.")


def parse_country_arg(countries_arg: str) -> List[str]:
    raw = [token.strip().lower() for token in countries_arg.split(",") if token.strip()]
    if not raw:
        return ["us", "nz"]
    if raw == ["developed"]:
        return DEVELOPED_SET
    allowed = set(CITIES_BY_COUNTRY.keys()) | {"developed"}
    for token in raw:
        if token not in allowed:
            raise SystemExit(
                f"Unsupported country token '{token}'. Use comma list from: "
                f"{', '.join(sorted(CITIES_BY_COUNTRY.keys()))} or 'developed'."
            )
    expanded: List[str] = []
    for token in raw:
        if token == "developed":
            expanded.extend(DEVELOPED_SET)
        else:
            expanded.append(token)
    # preserve order, remove duplicates
    deduped: List[str] = []
    seen = set()
    for token in expanded:
        if token not in seen:
            seen.add(token)
            deduped.append(token)
    return deduped


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Collect real-estate-agent emails from Google Places websites."
    )
    parser.add_argument("--api-key", default=os.getenv("GOOGLE_MAPS_API_KEY"), help="Google Maps API key.")
    parser.add_argument("--target", type=int, default=200, help="Unique email target.")
    parser.add_argument("--output", default="real_estate_leads.csv", help="Output CSV path.")
    parser.add_argument(
        "--countries",
        default="us,nz",
        help="Country codes (comma separated), e.g. us,nz or developed.",
    )
    parser.add_argument("--max-pages-per-city", type=int, default=3, help="Max Google pages per city.")
    parser.add_argument("--max-emails-per-site", type=int, default=1, help="Max emails kept per website.")
    parser.add_argument("--api-delay-min", type=float, default=0.7, help="Min delay between Maps API calls.")
    parser.add_argument("--api-delay-max", type=float, default=1.5, help="Max delay between Maps API calls.")
    parser.add_argument("--site-delay-min", type=float, default=0.2, help="Min delay between website requests.")
    parser.add_argument("--site-delay-max", type=float, default=0.8, help="Max delay between website requests.")
    parser.add_argument("--timeout", type=int, default=20, help="HTTP timeout in seconds.")
    parser.add_argument("--retries", type=int, default=2, help="Retries per request.")
    parser.add_argument("--debug", action="store_true", help="Print request logs.")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if not args.api_key:
        raise SystemExit("Missing Google Maps key. Set GOOGLE_MAPS_API_KEY or pass --api-key.")

    scraper = GoogleRealEstateLeads(
        api_key=args.api_key,
        target=args.target,
        output=args.output,
        countries=parse_country_arg(args.countries),
        max_pages_per_city=args.max_pages_per_city,
        max_emails_per_site=args.max_emails_per_site,
        api_delay_min=args.api_delay_min,
        api_delay_max=args.api_delay_max,
        site_delay_min=args.site_delay_min,
        site_delay_max=args.site_delay_max,
        timeout_seconds=args.timeout,
        max_retries=args.retries,
        debug=args.debug,
    )
    scraper.run()


if __name__ == "__main__":
    main()
