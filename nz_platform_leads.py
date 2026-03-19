#!/usr/bin/env python3
"""Collect NZ real-estate agent leads from platform.realestate.co.nz API."""

import argparse
import random
import re
import time
from typing import Dict, List, Optional, Set

import pandas as pd
import requests
from tqdm import tqdm

API_URL = "https://platform.realestate.co.nz/search/v1/agents"
EMAIL_REGEX = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


class NZPlatformLeads:
    def __init__(
        self,
        target: int,
        output: str,
        page_limit: int,
        delay_min: float,
        delay_max: float,
        debug: bool,
    ) -> None:
        self.target = target
        self.output = output
        self.page_limit = page_limit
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
                "Accept": "application/json",
            }
        )
        self.unique_emails: Set[str] = set()
        self.rows: List[Dict[str, str]] = []

    def log(self, msg: str) -> None:
        if self.debug:
            print(msg)

    def delay(self) -> None:
        time.sleep(random.uniform(self.delay_min, self.delay_max))

    @staticmethod
    def clean_email(raw: str) -> Optional[str]:
        if not raw:
            return None
        match = EMAIL_REGEX.search(raw.strip())
        if not match:
            return None
        email = match.group(0).lower().strip(".,;:!?)(")
        local, _, domain = email.partition("@")
        if not local or not domain:
            return None
        blocked_domains = {"example.com", "example.org", "test.com"}
        if domain in blocked_domains:
            return None
        blocked_locals = {"noreply", "no-reply", "donotreply", "test", "example"}
        if local in blocked_locals:
            return None
        return email

    def fetch_page(self, offset: int) -> Optional[Dict]:
        params = {
            "page[offset]": offset,
            "page[limit]": self.page_limit,
        }
        self.delay()
        try:
            response = self.session.get(API_URL, params=params, timeout=30)
        except requests.RequestException:
            return None
        self.log(f"[api] {response.url} -> {response.status_code}")
        if response.status_code != 200:
            return None
        try:
            return response.json()
        except ValueError:
            return None

    @staticmethod
    def office_map_from_included(included: List[Dict]) -> Dict[str, Dict]:
        out: Dict[str, Dict] = {}
        for obj in included:
            if obj.get("type") != "office":
                continue
            out[obj.get("id", "")] = obj.get("attributes", {}) or {}
        return out

    def extract_rows(self, payload: Dict) -> List[Dict[str, str]]:
        data = payload.get("data", []) or []
        included = payload.get("included", []) or []
        offices = self.office_map_from_included(included)
        rows: List[Dict[str, str]] = []

        for agent in data:
            attrs = agent.get("attributes", {}) or {}
            email = self.clean_email(attrs.get("email", ""))
            if not email:
                continue

            office_id = ""
            office_rel = (agent.get("relationships", {}) or {}).get("office", {}) or {}
            office_data = office_rel.get("data", {}) or {}
            office_id = office_data.get("id", "")
            office_attrs = offices.get(office_id, {})

            name = (attrs.get("name") or "").strip()
            brokerage = (
                office_attrs.get("name")
                or attrs.get("office-name")
                or ""
            ).strip()

            physical = office_attrs.get("physical-address", {}) or {}
            postal = office_attrs.get("postal-address", {}) or {}
            city = (physical.get("address3") or postal.get("address3") or "").strip()
            website = (office_attrs.get("website-url") or "").strip()

            rows.append(
                {
                    "name": name,
                    "brokerage": brokerage,
                    "city": city,
                    "website": website,
                    "email": email,
                }
            )
        return rows

    def run(self) -> None:
        run_start = time.perf_counter()
        last_lead_time = run_start
        progress = tqdm(total=self.target, desc="Unique emails", unit="email")
        try:
            offset = 0
            while len(self.unique_emails) < self.target:
                payload = self.fetch_page(offset)
                if not payload:
                    break
                rows = self.extract_rows(payload)
                if not rows:
                    break

                for row in rows:
                    if len(self.unique_emails) >= self.target:
                        break
                    email = row["email"]
                    if email in self.unique_emails:
                        continue
                    self.unique_emails.add(email)
                    self.rows.append(row)

                    now = time.perf_counter()
                    lead_num = len(self.unique_emails)
                    lead_secs = now - last_lead_time
                    elapsed = now - run_start
                    avg = elapsed / lead_num if lead_num else 0
                    print(
                        f"[timing] lead #{lead_num}: {lead_secs:.2f}s "
                        f"(avg {avg:.2f}s/lead, elapsed {elapsed:.2f}s)"
                    )
                    last_lead_time = now
                    progress.update(1)

                offset += self.page_limit
                total_results = (payload.get("meta", {}) or {}).get("totalResults")
                if isinstance(total_results, int) and offset >= total_results:
                    break
        finally:
            progress.close()

        df = pd.DataFrame(self.rows, columns=["name", "brokerage", "city", "website", "email"])
        df.drop_duplicates(subset=["email"], inplace=True)
        df.to_csv(self.output, index=False)
        print(f"Saved {len(df)} unique leads to {self.output}. Target was {self.target}.")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="NZ platform real-estate leads scraper.")
    parser.add_argument("--target", type=int, default=100, help="Unique email target.")
    parser.add_argument("--output", default="real_estate_leads.csv", help="Output CSV path.")
    parser.add_argument("--page-limit", type=int, default=100, help="API page size.")
    parser.add_argument("--delay-min", type=float, default=0.05, help="Minimum API delay.")
    parser.add_argument("--delay-max", type=float, default=0.2, help="Maximum API delay.")
    parser.add_argument("--debug", action="store_true", help="Enable debug logs.")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    scraper = NZPlatformLeads(
        target=args.target,
        output=args.output,
        page_limit=args.page_limit,
        delay_min=args.delay_min,
        delay_max=args.delay_max,
        debug=args.debug,
    )
    scraper.run()


if __name__ == "__main__":
    main()
