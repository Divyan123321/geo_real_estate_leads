#!/usr/bin/env python3
"""Chromium-based Realtor scraper (no Google API key required)."""

import argparse
import json
import random
import re
import time
from typing import Any, Dict, Iterable, List, Optional, Set
from urllib.parse import urljoin, urlparse

import pandas as pd
import requests
from bs4 import BeautifulSoup
from tqdm import tqdm

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

EMAIL_REGEX = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
BASE_DIRECTORY_URL = "https://www.realtor.com/realestateagents"
REQUEST_TIMEOUT = 25

DEFAULT_CITY_SLUGS = [
    "new-york_ny",
    "los-angeles_ca",
    "chicago_il",
    "houston_tx",
    "phoenix_az",
    "philadelphia_pa",
    "dallas_tx",
    "austin_tx",
    "miami_fl",
    "atlanta_ga",
    "seattle_wa",
    "denver_co",
    "boston_ma",
    "nashville_tn",
    "auckland_nz",
    "wellington_nz",
    "christchurch_nz",
]


class ChromiumRealtorScraper:
    def __init__(
        self,
        target: int,
        output: str,
        city_slugs: List[str],
        max_pages_per_city: int,
        max_emails_per_website: int,
        delay_min: float,
        delay_max: float,
        debug: bool,
    ) -> None:
        self.target = target
        self.output = output
        self.city_slugs = city_slugs
        self.max_pages_per_city = max_pages_per_city
        self.max_emails_per_website = max(1, max_emails_per_website)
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
        self.seen_profiles: Set[str] = set()
        self.website_cache: Dict[str, Set[str]] = {}
        self.rows: List[Dict[str, str]] = []

        self._playwright = None
        self._browser = None
        self._context = None

    def log(self, message: str) -> None:
        if self.debug:
            print(message)

    def random_delay(self) -> None:
        time.sleep(random.uniform(self.delay_min, self.delay_max))

    def start_browser(self) -> None:
        if self._context is not None:
            return
        self._playwright = sync_playwright().start()
        self._browser = self._playwright.chromium.launch(headless=True)
        self._context = self._browser.new_context(
            user_agent=self.session.headers.get("User-Agent"),
            locale="en-US",
        )

    def close_browser(self) -> None:
        if self._context is not None:
            self._context.close()
            self._context = None
        if self._browser is not None:
            self._browser.close()
            self._browser = None
        if self._playwright is not None:
            self._playwright.stop()
            self._playwright = None

    @staticmethod
    def is_block_page(html: str) -> bool:
        lowered = html.lower()
        block_tokens = [
            "support@realtor-help.invalid",
            "request could not be processed",
            "reference id",
        ]
        return any(token in lowered for token in block_tokens)

    def chromium_get(self, url: str, retries: int = 3) -> Optional[str]:
        self.start_browser()
        if self._context is None:
            return None

        for attempt in range(1, retries + 1):
            self.random_delay()
            page = self._context.new_page()
            try:
                response = page.goto(url, wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(500)
                html = page.content()
                status = response.status if response else "unknown"
                self.log(f"[chromium] {url} -> {status}")
                if response and response.status == 200 and not self.is_block_page(html):
                    return html
                if response and response.status not in {403, 429, 500, 502, 503, 504}:
                    return None
            except PlaywrightTimeoutError:
                self.log(f"[chromium] timeout {url}")
            except Exception as exc:
                self.log(f"[chromium] error {url}: {exc}")
            finally:
                page.close()

            if attempt < retries:
                time.sleep(attempt * 0.5)
        return None

    def requests_get(self, url: str, retries: int = 2) -> Optional[str]:
        for attempt in range(1, retries + 1):
            self.random_delay()
            try:
                response = self.session.get(url, timeout=REQUEST_TIMEOUT)
            except requests.RequestException:
                continue
            self.log(f"[requests] {url} -> {response.status_code}")
            if response.status_code == 200:
                return response.text
            if response.status_code not in {403, 429, 500, 502, 503, 504}:
                return None
            if attempt < retries:
                time.sleep(attempt * 0.5)
        return None

    @staticmethod
    def slug_to_city_name(city_slug: str) -> str:
        city = city_slug.split("_")[0]
        return city.replace("-", " ").title()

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

    def is_realtor_profile_url(self, profile_url: str, city_slug: str) -> bool:
        parsed = urlparse(profile_url)
        if "realtor.com" not in parsed.netloc.lower():
            return False
        if not parsed.path.startswith("/realestateagents/"):
            return False
        slug = parsed.path.replace("/realestateagents/", "", 1).strip("/")
        if not slug:
            return False
        if slug.lower() == city_slug.lower():
            return False
        if slug.lower().startswith("pg-"):
            return False
        return True

    @staticmethod
    def looks_like_name(value: str) -> bool:
        text = value.strip()
        if len(text) < 3 or len(text) > 80:
            return False
        if not re.search(r"[A-Za-z]", text):
            return False
        blocked = ["view profile", "next", "previous", "contact", "see more"]
        lower = text.lower()
        return not any(item in lower for item in blocked)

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
        blocked_domains = {"realtor-help.invalid", "example.com", "example.org", "test.com"}
        if domain in blocked_domains:
            return None
        blocked_locals = {"noreply", "no-reply", "donotreply", "test", "example"}
        if local in blocked_locals:
            return None
        return normalized

    def extract_emails(self, text: str) -> Set[str]:
        found = set()
        for match in EMAIL_REGEX.findall(text):
            cleaned = self.clean_email(match)
            if cleaned:
                found.add(cleaned)
        return found

    def _extract_agent_record_from_dict(
        self, data: Dict[str, Any], city_slug: str
    ) -> Optional[Dict[str, str]]:
        url_fields = ["url", "href", "profileUrl", "profile_url", "agentUrl", "agent_url"]
        profile_url = ""
        for key in url_fields:
            value = data.get(key)
            if isinstance(value, str) and "/realestateagents/" in value:
                candidate = self.normalize_url(value, "https://www.realtor.com")
                if candidate and self.is_realtor_profile_url(candidate, city_slug):
                    profile_url = candidate
                    break
        if not profile_url:
            return None

        name_fields = ["name", "fullName", "displayName", "agentName"]
        website_fields = ["website", "agentWebsite", "personalWebsite", "site"]
        brokerage_fields = ["brokerage", "brokerageName", "officeName", "company"]

        def pick_str(fields: Iterable[str]) -> str:
            for field in fields:
                value = data.get(field)
                if isinstance(value, str) and value.strip():
                    return value.strip()
                if isinstance(value, dict):
                    nested = value.get("name")
                    if isinstance(nested, str) and nested.strip():
                        return nested.strip()
            return ""

        name = pick_str(name_fields)
        brokerage = pick_str(brokerage_fields)
        website = ""
        for field in website_fields:
            value = data.get(field)
            if isinstance(value, str):
                candidate = self.normalize_url(value, profile_url)
                if candidate and "realtor.com" not in urlparse(candidate).netloc.lower():
                    website = candidate
                    break

        return {"name": name, "brokerage": brokerage, "profile_url": profile_url, "website": website}

    def _walk_json_for_agents(
        self, node: Any, city_slug: str, out: List[Dict[str, str]]
    ) -> None:
        if isinstance(node, dict):
            maybe = self._extract_agent_record_from_dict(node, city_slug)
            if maybe:
                out.append(maybe)
            for value in node.values():
                self._walk_json_for_agents(value, city_slug, out)
        elif isinstance(node, list):
            for value in node:
                self._walk_json_for_agents(value, city_slug, out)

    def extract_agents_from_json(self, soup: BeautifulSoup, city_slug: str) -> List[Dict[str, str]]:
        out: List[Dict[str, str]] = []
        for script in soup.find_all("script"):
            if not script.string:
                continue
            script_type = script.get("type", "")
            script_id = script.get("id", "")
            if script_type != "application/ld+json" and script_id != "__NEXT_DATA__":
                continue
            try:
                payload = json.loads(script.string)
            except json.JSONDecodeError:
                continue
            self._walk_json_for_agents(payload, city_slug, out)
        return out

    def extract_agents_from_html(self, soup: BeautifulSoup, city_slug: str) -> List[Dict[str, str]]:
        out: List[Dict[str, str]] = []
        for anchor in soup.select('a[href*="/realestateagents/"]'):
            profile_url = self.normalize_url(anchor.get("href", ""), "https://www.realtor.com")
            if not profile_url or not self.is_realtor_profile_url(profile_url, city_slug):
                continue
            card = anchor.find_parent(["article", "li", "div", "section"])
            name = anchor.get_text(" ", strip=True)
            brokerage = ""
            website = ""
            if card:
                if not self.looks_like_name(name):
                    heading = card.select_one("h1, h2, h3, h4")
                    if heading:
                        maybe_name = heading.get_text(" ", strip=True)
                        if self.looks_like_name(maybe_name):
                            name = maybe_name

                card_text = card.get_text(" ", strip=True)
                broker_match = re.search(
                    r"Broker(?:ed)? by\s+([A-Za-z0-9&.,' -]{2,80})",
                    card_text,
                    flags=re.IGNORECASE,
                )
                if broker_match:
                    brokerage = broker_match.group(1).strip(" -|,")

                for link in card.select('a[href^="http"], a[href^="//"]'):
                    candidate = self.normalize_url(link.get("href", ""), profile_url)
                    if not candidate:
                        continue
                    if "realtor.com" in urlparse(candidate).netloc.lower():
                        continue
                    website = candidate
                    break

            if not self.looks_like_name(name):
                name = ""
            out.append(
                {
                    "name": name,
                    "brokerage": brokerage,
                    "profile_url": profile_url,
                    "website": website,
                }
            )
        return out

    @staticmethod
    def dedupe_agents(agents: List[Dict[str, str]]) -> List[Dict[str, str]]:
        deduped: Dict[str, Dict[str, str]] = {}
        for agent in agents:
            profile_url = agent.get("profile_url", "").strip()
            if not profile_url:
                continue
            if profile_url not in deduped:
                deduped[profile_url] = agent
                continue
            for key in ("name", "brokerage", "website"):
                if not deduped[profile_url].get(key) and agent.get(key):
                    deduped[profile_url][key] = agent[key]
        return list(deduped.values())

    def extract_agents_from_page(self, html: str, city_slug: str) -> List[Dict[str, str]]:
        soup = BeautifulSoup(html, "html.parser")
        agents = self.extract_agents_from_json(soup, city_slug)
        agents.extend(self.extract_agents_from_html(soup, city_slug))
        return self.dedupe_agents(agents)

    def fetch_city_page_agents(self, city_slug: str, page_number: int) -> List[Dict[str, str]]:
        urls = []
        if page_number == 1:
            urls.append(f"{BASE_DIRECTORY_URL}/{city_slug}")
        else:
            urls.append(f"{BASE_DIRECTORY_URL}/{city_slug}/pg-{page_number}")
            urls.append(f"{BASE_DIRECTORY_URL}/{city_slug}?pg={page_number}")

        for url in urls:
            html = self.chromium_get(url)
            if not html:
                continue
            agents = self.extract_agents_from_page(html, city_slug)
            if agents:
                return agents
        return []

    @staticmethod
    def is_external_site(candidate_url: str) -> bool:
        blocked = {
            "realtor.com",
            "facebook.com",
            "instagram.com",
            "linkedin.com",
            "x.com",
            "twitter.com",
            "youtube.com",
            "zillow.com",
            "trulia.com",
        }
        domain = urlparse(candidate_url).netloc.lower().replace("www.", "")
        return all(not domain.endswith(item) for item in blocked)

    def parse_profile_page(self, html: str, profile_url: str) -> Dict[str, str]:
        soup = BeautifulSoup(html, "html.parser")
        profile = {"name": "", "brokerage": "", "website": ""}

        for selector in ("h1", "h2", '[data-testid*="name"]'):
            node = soup.select_one(selector)
            if node:
                maybe = node.get_text(" ", strip=True)
                if self.looks_like_name(maybe):
                    profile["name"] = maybe
                    break

        page_text = soup.get_text(" ", strip=True)
        broker_match = re.search(
            r"Broker(?:ed)? by\s+([A-Za-z0-9&.,' -]{2,80})",
            page_text,
            flags=re.IGNORECASE,
        )
        if broker_match:
            profile["brokerage"] = broker_match.group(1).strip(" -|,")

        for anchor in soup.select("a[href]"):
            candidate = self.normalize_url(anchor.get("href", ""), profile_url)
            if not candidate or not self.is_external_site(candidate):
                continue
            text = anchor.get_text(" ", strip=True).lower()
            if "website" in text or "visit" in text:
                profile["website"] = candidate
                break

        if not profile["website"]:
            for anchor in soup.select("a[href]"):
                candidate = self.normalize_url(anchor.get("href", ""), profile_url)
                if candidate and self.is_external_site(candidate):
                    profile["website"] = candidate
                    break

        return profile

    def enrich_agent(self, agent: Dict[str, str]) -> Dict[str, str]:
        profile_url = agent.get("profile_url", "")
        if not profile_url:
            return agent
        html = self.chromium_get(profile_url)
        if not html:
            return agent
        parsed = self.parse_profile_page(html, profile_url)
        for key in ("name", "brokerage", "website"):
            if not agent.get(key) and parsed.get(key):
                agent[key] = parsed[key]
        return agent

    def scrape_website_for_emails(self, website: str) -> Set[str]:
        if not website:
            return set()
        if website in self.website_cache:
            return self.website_cache[website]

        found: Set[str] = set()
        home = self.requests_get(website)
        if home:
            found.update(self.extract_emails(home))

        if len(found) < self.max_emails_per_website:
            for path in ("/contact", "/about", "/team"):
                page_url = urljoin(f"{website.rstrip('/')}/", path.lstrip("/"))
                html = self.requests_get(page_url)
                if not html:
                    continue
                found.update(self.extract_emails(html))
                if len(found) >= self.max_emails_per_website:
                    break

        self.website_cache[website] = found
        return found

    @staticmethod
    def name_tokens(name: str) -> Set[str]:
        blocked = {"team", "group", "homes", "realty", "real", "estate"}
        return {
            token
            for token in re.findall(r"[a-z]+", name.lower())
            if len(token) >= 3 and token not in blocked
        }

    def email_score(self, agent_name: str, website: str, email: str) -> int:
        local, domain = email.split("@", 1)
        score = 0
        site_domain = urlparse(website).netloc.lower().replace("www.", "")
        email_domain = domain.lower().replace("www.", "")
        if site_domain and email_domain == site_domain:
            score += 60
        elif email_domain in {"gmail.com", "yahoo.com", "hotmail.com", "outlook.com"}:
            score += 8

        role_locals = {"info", "contact", "support", "hello", "office", "team", "admin", "sales"}
        if local in role_locals:
            score -= 5

        for token in self.name_tokens(agent_name):
            if token in local:
                score += 20
        return score

    def select_best_emails(self, agent_name: str, website: str, emails: Set[str]) -> List[str]:
        ranked = sorted(emails, key=lambda e: self.email_score(agent_name, website, e), reverse=True)
        return ranked[: self.max_emails_per_website]

    def process_city(self, city_slug: str, progress: tqdm, run_started: float, last_lead_at: float) -> float:
        city_name = self.slug_to_city_name(city_slug)
        for page_number in range(1, self.max_pages_per_city + 1):
            if len(self.unique_emails) >= self.target:
                return last_lead_at

            agents = self.fetch_city_page_agents(city_slug, page_number)
            if not agents:
                break
            self.log(f"[city] {city_slug} page {page_number}: {len(agents)} agents")

            for agent in agents:
                if len(self.unique_emails) >= self.target:
                    return last_lead_at

                profile_url = agent.get("profile_url", "")
                if not profile_url or profile_url in self.seen_profiles:
                    continue
                self.seen_profiles.add(profile_url)

                if not agent.get("website") or not agent.get("name") or not agent.get("brokerage"):
                    agent = self.enrich_agent(agent)

                website = agent.get("website", "")
                if not website:
                    continue

                emails = self.scrape_website_for_emails(website)
                selected = self.select_best_emails(agent.get("name", ""), website, emails)
                for email in selected:
                    if email in self.unique_emails:
                        continue
                    self.unique_emails.add(email)
                    self.rows.append(
                        {
                            "name": agent.get("name", ""),
                            "brokerage": agent.get("brokerage", ""),
                            "city": city_name,
                            "website": website,
                            "email": email,
                        }
                    )
                    now = time.perf_counter()
                    lead_num = len(self.unique_emails)
                    lead_secs = now - last_lead_at
                    elapsed = now - run_started
                    avg = elapsed / lead_num if lead_num else 0.0
                    print(
                        f"[timing] lead #{lead_num}: {lead_secs:.2f}s "
                        f"(avg {avg:.2f}s/lead, elapsed {elapsed:.2f}s)"
                    )
                    last_lead_at = now
                    progress.update(1)
                    if len(self.unique_emails) >= self.target:
                        return last_lead_at
        return last_lead_at

    def run(self) -> None:
        self.start_browser()
        run_started = time.perf_counter()
        last_lead_at = run_started
        progress = tqdm(total=self.target, desc="Unique emails", unit="email")
        try:
            for city_slug in self.city_slugs:
                if len(self.unique_emails) >= self.target:
                    break
                last_lead_at = self.process_city(city_slug, progress, run_started, last_lead_at)
        except KeyboardInterrupt:
            print("\nInterrupted by user. Saving current results...")
        finally:
            progress.close()
            self.close_browser()

        df = pd.DataFrame(self.rows, columns=["name", "brokerage", "city", "website", "email"])
        df.drop_duplicates(subset=["email"], inplace=True)
        df.to_csv(self.output, index=False)
        print(f"Saved {len(df)} unique leads to {self.output}. Target was {self.target}.")


def load_city_slugs(cities_file: Optional[str]) -> List[str]:
    if not cities_file:
        return DEFAULT_CITY_SLUGS
    with open(cities_file, "r", encoding="utf-8") as handle:
        return [line.strip() for line in handle if line.strip() and not line.startswith("#")]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Chromium Realtor lead scraper.")
    parser.add_argument("--target", type=int, default=200, help="Unique email target.")
    parser.add_argument("--output", default="real_estate_leads.csv", help="Output CSV path.")
    parser.add_argument("--max-pages-per-city", type=int, default=10, help="Max pages to crawl per city.")
    parser.add_argument("--cities-file", default=None, help="Optional file with city slugs.")
    parser.add_argument("--max-emails-per-website", type=int, default=1, help="Max emails kept per website.")
    parser.add_argument("--delay-min", type=float, default=1.0, help="Minimum delay per request.")
    parser.add_argument("--delay-max", type=float, default=2.0, help="Maximum delay per request.")
    parser.add_argument("--debug", action="store_true", help="Enable debug logs.")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    scraper = ChromiumRealtorScraper(
        target=args.target,
        output=args.output,
        city_slugs=load_city_slugs(args.cities_file),
        max_pages_per_city=args.max_pages_per_city,
        max_emails_per_website=args.max_emails_per_website,
        delay_min=args.delay_min,
        delay_max=args.delay_max,
        debug=args.debug,
    )
    scraper.run()


if __name__ == "__main__":
    main()
