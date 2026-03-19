# Geo Real Estate Leads

This project includes two modes:

- `lead_scraper.py`: fast Google Places API mode (requires Google API key)
- `chromium_realtor_scraper.py`: Chromium Realtor mode (no Google API key)

## What this does

- Targets only selected countries (default: `US + NZ`)
- Finds real estate agencies/agents from Google Places
- Pulls official website from place details
- Scrapes website pages for emails:
  - homepage
  - `/contact`
  - `/about`
  - `/team`
- Saves results to CSV fields:
  - `name`
  - `brokerage`
  - `city`
  - `website`
  - `email`

## Why this is faster

- No Playwright / Chromium
- Lower request delays (configurable)
- Keeps only best email(s) per site by default

## Setup

```powershell
cd C:\CODE\geo_real_estate_leads
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

## Run Chromium Mode (No Google Key)

```powershell
cd C:\CODE\geo_real_estate_leads
pip install -r requirements.txt
python -m playwright install chromium
python chromium_realtor_scraper.py --target 200 --output real_estate_leads.csv --debug --max-emails-per-website 1
```

## Run NZ Platform Mode (Working, No Google Key)

```powershell
cd C:\CODE\geo_real_estate_leads
python nz_platform_leads.py --target 100 --output real_estate_leads.csv
```

## Run API Mode (US + NZ)

```powershell
$env:GOOGLE_MAPS_API_KEY="YOUR_KEY"
python lead_scraper.py --target 200 --countries us,nz --output real_estate_leads.csv --debug
```

## Run API Mode (Developed-country set)

```powershell
python lead_scraper.py --target 200 --countries developed --output real_estate_leads.csv --debug
```

## Speed tuning

```powershell
python lead_scraper.py --target 200 --countries us,nz --max-emails-per-site 1 --api-delay-min 0.5 --api-delay-max 1.0 --site-delay-min 0.1 --site-delay-max 0.4
```

## Notes

- You need a valid Google Maps API key with Places API enabled.
- Output CSV opens directly in Excel.
