# LinkedIn Company Scraper

Scrapes companies filtered by:
- **Headcount** > 500 employees
- **Revenue** > 300 crores INR (~$36M USD)
- **Region** = North India (Delhi, Haryana, Punjab, Rajasthan, UP, Uttarakhand, HP, J&K, Ladakh, Chandigarh)

Works with both **LinkedIn Sales Navigator** (recommended — has revenue filter) and regular **LinkedIn** (headcount + location only).

---

## Setup

### 1. Install dependencies
```powershell
pip install -r requirements.txt
```

### 2. Launch Chrome with remote debugging

**Close all Chrome windows first**, then run:

```powershell
# Windows PowerShell
Start-Process "chrome.exe" -ArgumentList "--remote-debugging-port=9222 --user-data-dir=C:\ChromeDebug"
```

Or if Chrome is not in PATH:
```powershell
& "C:\Program Files\Google\Chrome\Application\chrome.exe" --remote-debugging-port=9222 --user-data-dir=C:\ChromeDebug
```

### 3. Log in to LinkedIn
In the Chrome window that just opened, go to [linkedin.com](https://linkedin.com) and log in.

If you have **Sales Navigator**, also visit [linkedin.com/sales](https://linkedin.com/sales) and confirm you can see the dashboard.

### 4. Run the scraper
```powershell
python scraper.py
```

---

## Output

| File | Description |
|------|-------------|
| `companies_north_india.xlsx` | Main Excel output |
| `companies_north_india.csv` | CSV backup |
| `scraper.log` | Full log of the run |

---

## Configuration (`config.py`)

| Setting | Default | Description |
|---------|---------|-------------|
| `CHROME_DEBUG_PORT` | `9222` | Port Chrome is debugged on |
| `MIN_HEADCOUNT` | `500` | Minimum employees |
| `MIN_REVENUE_CRORES` | `300` | Minimum revenue (INR crores) |
| `NORTH_INDIA_REGIONS` | 10 states | Regions to include |
| `MAX_PAGES` | `None` | Page limit (`None` = all pages) |
| `PAGE_DELAY_SECONDS` | `3` | Delay between page loads |

---

## Notes

- **Sales Navigator** is strongly recommended — it has dedicated revenue and headcount filters.
- On regular LinkedIn, **revenue data is not available**; only headcount bands and location can be filtered.
- Revenue mapping: 300 crores INR ≈ $36M USD → scraper selects bands `$10M–$50M`, `$50M–$200M`, `$200M–$1B`, `$1B+`.
- Respect LinkedIn's Terms of Service. Use delays and avoid running this continuously.
