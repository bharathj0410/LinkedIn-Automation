"""
Flask dashboard to view scraped LinkedIn company data.
Run:  python app.py
Then open:  http://localhost:5000
"""

import os
import sys
import json
import subprocess
import threading
import time
import io
import mimetypes
from pathlib import Path

import pandas as pd
from flask import Flask, render_template, jsonify, request, Response, send_file

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024  # 50 MB upload limit
UPLOAD_DIR = Path(__file__).parent / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)

DATA_PATTERNS = ["*.json", "*.xlsx", "*.csv"]
DATA_DIR = Path(__file__).parent
RUNTIME_CONFIG_PATH = DATA_DIR / "runtime_config.json"
RUN_LOG_PATH = DATA_DIR / "run_output.log"

# ── Scraper process state ──────────────────────────────────────────────────────
_scraper_proc: subprocess.Popen | None = None
_scraper_lock = threading.Lock()

# ── Enrichment process state ───────────────────────────────────────────────────
_enrich_proc: subprocess.Popen | None = None
_enrich_lock = threading.Lock()
ENRICH_LOG_PATH = DATA_DIR / "enrich_output.log"


# ── Config helpers ─────────────────────────────────────────────────────────────

ALL_REGIONS = [
    "Delhi",
    "Haryana",
    "Himachal Pradesh",
    "Jammu and Kashmir",
    "Ladakh",
    "Punjab",
    "Rajasthan",
    "Uttar Pradesh",
    "Uttarakhand",
    "Chandigarh",
]

# All Indian regions grouped by zone, with LinkedIn GeoURNs
REGION_GROUPS = {
    "North India": {
        "Delhi":              "105556991",
        "Haryana":            "100025711",
        "Himachal Pradesh":   "103556400",
        "Jammu and Kashmir":  "100025415",
        "Ladakh":             "104697827",
        "Punjab":             "103641578",
        "Rajasthan":          "103688848",
        "Uttar Pradesh":      "102316672",
        "Uttarakhand":        "104015428",
        "Chandigarh":         "102713980",
    },
    "South India": {
        "Andhra Pradesh":     "104265193",
        "Karnataka":          "103091266",
        "Kerala":             "101197838",
        "Tamil Nadu":         "102140233",
        "Telangana":          "100925562",
        "Puducherry":         "104264681",
        "Lakshadweep":        "104696839",
    },
    "West India": {
        "Goa":                "104882086",
        "Gujarat":            "100928699",
        "Maharashtra":        "103131572",
        "Dadra & Nagar Haveli": "104696838",
    },
    "East India": {
        "Bihar":              "104859234",
        "Jharkhand":          "104591045",
        "Odisha":             "103832882",
        "West Bengal":        "101525804",
        "Andaman & Nicobar":  "104696837",
    },
    "Central India": {
        "Chhattisgarh":       "104359346",
        "Madhya Pradesh":     "103663018",
    },
    "Northeast India": {
        "Arunachal Pradesh":  "104696836",
        "Assam":              "104597179",
        "Manipur":            "104696835",
        "Meghalaya":          "104696834",
        "Mizoram":            "104696833",
        "Nagaland":           "104696832",
        "Sikkim":             "104696831",
        "Tripura":            "104696830",
    },
}

# Flat list of all region names (for backward compat)
ALL_REGIONS = [r for group in REGION_GROUPS.values() for r in group.keys()]

# India's country-level LinkedIn GeoURN — used when many/all regions are selected.
# Using this single URN is far more reliable than listing all 36 state URNs in the
# search URL, and lets the Sales Navigator geography filter search for "India" (one
# lookup) rather than typing each state name individually (36 lookups, ~90 seconds).
INDIA_COUNTRY_URN = "102713980"
# Threshold: if the user selects more than this many regions we collapse to the
# country-level URN for speed and reliability.
INDIA_REGION_COLLAPSE_THRESHOLD = 6

DEFAULT_CONFIG = {
    "min_headcount": 500,
    "min_revenue_crores": 300,
    "max_revenue_crores": None,
    "regions": list(REGION_GROUPS["North India"].keys()),  # default to North India
    "max_pages": None,
    "page_delay_seconds": 3,
    "custom_search_url": "",  # if set, scraper uses this URL directly instead of building one
}


def load_runtime_config() -> dict:
    if RUNTIME_CONFIG_PATH.exists():
        try:
            return json.loads(RUNTIME_CONFIG_PATH.read_text())
        except Exception:
            pass
    return dict(DEFAULT_CONFIG)


def save_runtime_config(cfg: dict) -> None:
    RUNTIME_CONFIG_PATH.write_text(json.dumps(cfg, indent=2))


def write_config_py(cfg: dict) -> None:
    """Overwrite config.py with the values from runtime config."""
    selected  = cfg.get("regions", list(REGION_GROUPS["North India"].keys()))
    max_pages = cfg.get("max_pages") or "None"
    min_rev   = cfg.get("min_revenue_crores", 0)
    max_rev   = cfg.get("max_revenue_crores") or "None"

    # Build GeoURN list for selected regions.
    # When many regions are selected (broad India coverage) collapse to the single
    # country-level GeoURN so the LinkedIn URL stays short and the Sales Navigator
    # geography filter only needs one lookup ("India") instead of N individual states.
    geo_urn_map = {r: urn for grp in REGION_GROUPS.values() for r, urn in grp.items()}
    if len(selected) > INDIA_REGION_COLLAPSE_THRESHOLD:
        selected_urns = [INDIA_COUNTRY_URN]
        config_regions = ["India"]   # scraper will search for "India" in geo filter
    else:
        selected_urns = [geo_urn_map[r] for r in selected if r in geo_urn_map]
        config_regions = selected

    # Convert INR crores → Sales Navigator USD revenue band
    def crores_to_band(crores: int) -> int:
        usd_m = crores * 0.12
        if usd_m < 1:    return 1
        if usd_m < 10:   return 2
        if usd_m < 50:   return 3
        if usd_m < 200:  return 4
        if usd_m < 1000: return 5
        return 6

    min_band = crores_to_band(int(min_rev)) if min_rev else 1
    max_band = crores_to_band(int(max_rev)) if isinstance(max_rev, (int, float)) else 6
    revenue_bands = [str(b) for b in range(min_band, max_band + 1)]

    lines = [
        "# Auto-generated by app.py — edit via the dashboard UI\n",
        "\n",
        "CHROME_DEBUG_PORT = 9222\n",
        "\n",
        f"MIN_HEADCOUNT = {cfg.get('min_headcount', 500)}\n",
        f"MIN_REVENUE_CRORES = {min_rev}\n",
        f"MAX_REVENUE_CRORES = {max_rev}\n",
        f"REVENUE_BAND_IDS = {revenue_bands!r}\n",
        f"SELECTED_GEO_URNS = {selected_urns!r}\n",
        "\n",
        "NORTH_INDIA_REGIONS = [\n",
    ]
    for r in config_regions:
        lines.append(f'    "{r}",\n')
    lines += [
        "]\n",
        "\n",
        f'OUTPUT_FILE = "companies_india.xlsx"\n',
        "\n",
        f"MAX_PAGES = {max_pages}\n",
        "\n",
        f"PAGE_DELAY_SECONDS = {cfg.get('page_delay_seconds', 3)}\n",
        "\n",
        f"MAX_COMPANIES = {cfg.get('max_companies') or 'None'}\n",
        "\n",
        f"GOOGLE_API_KEY = {cfg.get('google_api_key', '')!r}\n",
        f"GOOGLE_CSE_ID  = {cfg.get('google_cse_id',  '')!r}\n",
        f"CUSTOM_SEARCH_URL = {(cfg.get('custom_search_url') or '')!r}\n",
    ]
    (DATA_DIR / "config.py").write_text("".join(lines))


# ── Data helpers ───────────────────────────────────────────────────────────────

def find_data_files() -> list[dict]:
    files = []
    for d in [DATA_DIR, UPLOAD_DIR]:
        for pattern in DATA_PATTERNS:
            for f in d.glob(pattern):
                name = f.name
                # Skip config/runtime files and old timestamped archives
                if (name.startswith("_") or name == "runtime_config.json"
                        or name == "run_output.log"
                        or (f.suffix in (".xlsx", ".csv") and "_2026" in name)):
                    continue
                files.append({
                    "name": name,
                    "path": str(f),
                    "modified": f.stat().st_mtime,
                    "size_kb": round(f.stat().st_size / 1024, 1),
                })
    # JSON first, then xlsx, then csv; newest first within each type
    type_order = {".json": 0, ".xlsx": 1, ".csv": 2}
    files.sort(key=lambda x: (type_order.get(Path(x["path"]).suffix, 9), -x["modified"]))
    return files


def load_dataframe(filepath: str) -> pd.DataFrame:
    p = Path(filepath)
    if p.suffix == ".json":
        import json as _json
        raw = _json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            df = pd.DataFrame(raw)
        else:
            df = pd.DataFrame(list(raw.values()))
    elif p.suffix == ".xlsx":
        df = pd.read_excel(p, index_col=0)
    else:
        df = pd.read_csv(p, index_col=0)
    df.columns = [c.strip() for c in df.columns]
    # Promote _updated_at as a visible "Fetched At" column, drop all other _ cols
    if "_updated_at" in df.columns:
        df["Fetched At"] = pd.to_datetime(df["_updated_at"], errors="coerce") \
                             .dt.strftime("%d %b %Y  %H:%M")
    elif "_scraped_at" in df.columns:
        df["Fetched At"] = pd.to_datetime(df["_scraped_at"], errors="coerce") \
                             .dt.strftime("%d %b %Y  %H:%M")
    df = df[[c for c in df.columns if not c.startswith("_")]]
    return df.fillna("")


def make_demo_dataframe() -> pd.DataFrame:
    companies = [
        ("Infosys BPM",            "IT Services",         "Gurugram, Haryana",       "5001-10000", "$200M-$1B"),
        ("HCL Technologies",        "IT Services",         "Noida, Uttar Pradesh",    "10001+",     "$1B+"),
        ("Tata Consultancy Services","IT Services",        "Delhi",                   "10001+",     "$1B+"),
        ("IFFCO",                   "Agriculture",         "New Delhi, Delhi",        "5001-10000", "$200M-$1B"),
        ("Punjab National Bank",    "Banking",             "New Delhi, Delhi",        "10001+",     "$1B+"),
        ("Bharat Electronics",      "Defense & Aerospace", "Ghaziabad, UP",           "5001-10000", "$200M-$1B"),
        ("Hero MotoCorp",           "Automotive",          "Gurugram, Haryana",       "5001-10000", "$1B+"),
        ("Maruti Suzuki",           "Automotive",          "Gurugram, Haryana",       "10001+",     "$1B+"),
        ("Dabur India",             "FMCG",                "Ghaziabad, UP",           "1001-5000",  "$200M-$1B"),
        ("Dr. Lal PathLabs",        "Healthcare",          "New Delhi, Delhi",        "1001-5000",  "$50M-$200M"),
        ("NIIT Technologies",       "IT Services",         "Gurugram, Haryana",       "1001-5000",  "$50M-$200M"),
        ("Havells India",           "Electrical Equipment","Noida, UP",               "1001-5000",  "$200M-$1B"),
        ("Max Healthcare",          "Healthcare",          "New Delhi, Delhi",        "5001-10000", "$200M-$1B"),
        ("Fortis Healthcare",       "Healthcare",          "Gurugram, Haryana",       "5001-10000", "$200M-$1B"),
        ("Delhivery",               "Logistics",           "Gurugram, Haryana",       "10001+",     "$200M-$1B"),
        ("Zomato",                  "Food Tech",           "Gurugram, Haryana",       "5001-10000", "$200M-$1B"),
        ("MakeMyTrip",              "Travel & Tourism",    "Gurugram, Haryana",       "1001-5000",  "$50M-$200M"),
        ("Paytm",                   "Fintech",             "Noida, UP",               "5001-10000", "$50M-$200M"),
        ("Amul (GCMMF)",            "Food & Dairy",        "Chandigarh",              "5001-10000", "$1B+"),
        ("Voltas Limited",          "HVAC & Cooling",      "New Delhi, Delhi",        "1001-5000",  "$200M-$1B"),
    ]
    rows = [{"Company Name": n, "Industry": i, "Location": l, "Headcount": h, "Revenue": r,
             "LinkedIn URL": f"https://www.linkedin.com/company/{n.lower().replace(' ','-')}"}
            for n, i, l, h, r in companies]
    return pd.DataFrame(rows)


# ── Routes ─────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html",
                           files=find_data_files(),
                           region_groups=REGION_GROUPS,
                           all_regions=ALL_REGIONS,
                           cfg=load_runtime_config())


@app.route("/api/config", methods=["GET"])
def api_get_config():
    return jsonify(load_runtime_config())


@app.route("/api/config", methods=["POST"])
def api_set_config():
    body = request.get_json(force=True)
    cfg = load_runtime_config()
    if "min_headcount"      in body: cfg["min_headcount"]      = int(body["min_headcount"])
    if "min_revenue_crores" in body: cfg["min_revenue_crores"] = int(body["min_revenue_crores"])
    if "max_revenue_crores" in body: cfg["max_revenue_crores"] = int(body["max_revenue_crores"]) if body["max_revenue_crores"] else None
    if "regions"            in body: cfg["regions"]            = list(body["regions"])
    if "max_pages"          in body: cfg["max_pages"]          = body["max_pages"] or None
    if "page_delay_seconds" in body: cfg["page_delay_seconds"] = float(body["page_delay_seconds"])
    if "custom_search_url"  in body: cfg["custom_search_url"]  = (body["custom_search_url"] or "").strip()
    save_runtime_config(cfg)
    write_config_py(cfg)
    return jsonify({"ok": True, "config": cfg})


@app.route("/api/scraper/run", methods=["POST"])
def api_run_scraper():
    global _scraper_proc
    with _scraper_lock:
        if _scraper_proc and _scraper_proc.poll() is None:
            return jsonify({"ok": False, "error": "Scraper is already running."}), 409

        # Apply any config changes first
        body = request.get_json(force=True, silent=True) or {}
        if body:
            cfg = load_runtime_config()
            for key in ("min_headcount", "min_revenue_crores", "max_revenue_crores", "regions", "max_pages", "page_delay_seconds", "max_companies", "google_api_key", "google_cse_id", "custom_search_url"):
                if key in body:
                    cfg[key] = body[key]
            save_runtime_config(cfg)
            write_config_py(cfg)

        # Clear previous log
        RUN_LOG_PATH.write_text("")

        log_file = open(str(RUN_LOG_PATH), "w", encoding="utf-8", buffering=1)
        _scraper_proc = subprocess.Popen(
            [sys.executable, str(DATA_DIR / "scraper.py")],
            stdout=log_file,
            stderr=subprocess.STDOUT,
            cwd=str(DATA_DIR),
            env={**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONUTF8": "1"},
        )
    return jsonify({"ok": True, "pid": _scraper_proc.pid})



# ── Chrome remote debugging helpers ───────────────────────────────────────────

_CHROME_PATHS = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Users\{user}\AppData\Local\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]

_chrome_proc: subprocess.Popen | None = None


def _find_chrome() -> str | None:
    import getpass
    for p in _CHROME_PATHS:
        resolved = p.replace("{user}", getpass.getuser())
        if Path(resolved).exists():
            return resolved
    # fallback: try where Chrome is on PATH
    try:
        result = subprocess.run(
            ["where", "chrome"], capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0:
            return result.stdout.strip().splitlines()[0]
    except Exception:
        pass
    return None


def _chrome_connected() -> bool:
    """Return True if Chrome is reachable on the debug port."""
    import urllib.request, urllib.error
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{9222}/json/version", timeout=2
        ) as r:
            return r.status == 200
    except Exception:
        return False


@app.route("/api/chrome/launch", methods=["POST"])
def api_chrome_launch():
    global _chrome_proc
    if _chrome_connected():
        return jsonify({"ok": True, "message": "Already connected."})

    chrome_path = _find_chrome()
    if not chrome_path:
        return jsonify({"ok": False, "error": "Chrome not found. Please install Google Chrome."}), 404

    import tempfile
    profile_dir = str(DATA_DIR / "chrome_debug_profile")
    try:
        _chrome_proc = subprocess.Popen([
            chrome_path,
            f"--remote-debugging-port=9222",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "https://www.linkedin.com/login",
        ])
        return jsonify({"ok": True, "message": "Chrome launched. Please log in to LinkedIn."})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/chrome/status")
def api_chrome_status():
    connected = _chrome_connected()
    # If connected, check if actually logged in to LinkedIn
    linkedin_ok = False
    if connected:
        import urllib.request
        try:
            with urllib.request.urlopen("http://127.0.0.1:9222/json", timeout=2) as r:
                tabs = json.loads(r.read().decode())
                linkedin_ok = any("linkedin.com" in (t.get("url", "")) for t in tabs)
        except Exception:
            pass
    return jsonify({
        "connected": connected,
        "linkedin": linkedin_ok,
    })


@app.route("/api/enrich", methods=["POST"])
def api_enrich():
    """Start single-company enrichment (headcount + revenue + HR)."""
    global _enrich_proc
    with _enrich_lock:
        if _scraper_proc and _scraper_proc.poll() is None:
            return jsonify({"ok": False, "error": "Scraper is running — stop it first."}), 409
        if _enrich_proc and _enrich_proc.poll() is None:
            return jsonify({"ok": False, "error": "Another enrichment is already running."}), 409

        body = request.get_json(force=True, silent=True) or {}
        linkedin_url = (body.get("linkedin_url") or "").strip()
        if not linkedin_url:
            return jsonify({"ok": False, "error": "No LinkedIn URL provided."}), 400

        ENRICH_LOG_PATH.write_text("")
        log_file = open(str(ENRICH_LOG_PATH), "w", encoding="utf-8", buffering=1)
        _enrich_proc = subprocess.Popen(
            [sys.executable, str(DATA_DIR / "scraper.py"),
             "--enrich-url", linkedin_url],
            stdout=log_file,
            stderr=subprocess.STDOUT,
            cwd=str(DATA_DIR),
            env={**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONUTF8": "1"},
        )
    return jsonify({"ok": True, "pid": _enrich_proc.pid})


@app.route("/api/enrich/status")
def api_enrich_status():
    global _enrich_proc
    if _enrich_proc is None:
        return jsonify({"status": "idle"})
    rc = _enrich_proc.poll()
    if rc is None:
        return jsonify({"status": "running", "pid": _enrich_proc.pid})
    return jsonify({"status": "done" if rc == 0 else "error", "returncode": rc})


@app.route("/api/enrich/log")
def api_enrich_log():
    offset = int(request.args.get("offset", 0))
    if not ENRICH_LOG_PATH.exists():
        return jsonify({"lines": [], "offset": 0})
    text  = ENRICH_LOG_PATH.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    return jsonify({"lines": lines[offset:], "offset": len(lines)})


@app.route("/api/scraper/stop", methods=["POST"])
def api_stop_scraper():
    global _scraper_proc
    with _scraper_lock:
        if _scraper_proc and _scraper_proc.poll() is None:
            pid = _scraper_proc.pid
            try:
                # On Windows, taskkill /F /T kills the process AND all its children
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    capture_output=True, timeout=5
                )
            except Exception:
                # Fallback
                try:
                    _scraper_proc.kill()
                except Exception:
                    pass
            _scraper_proc = None
            return jsonify({"ok": True, "message": "Scraper stopped."})
    return jsonify({"ok": False, "error": "No scraper is running."})


@app.route("/api/scraper/status")
def api_scraper_status():
    global _scraper_proc
    if _scraper_proc is None:
        return jsonify({"status": "idle", "pid": None, "returncode": None})
    rc = _scraper_proc.poll()
    if rc is None:
        status = "running"
    elif rc == 0:
        status = "done"
    else:
        status = "error"
    return jsonify({"status": status, "pid": _scraper_proc.pid, "returncode": rc})


@app.route("/api/scraper/log")
def api_scraper_log():
    """Return log lines from a given offset (for polling)."""
    offset = int(request.args.get("offset", 0))
    if not RUN_LOG_PATH.exists():
        return jsonify({"lines": [], "offset": 0})
    text = RUN_LOG_PATH.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    return jsonify({"lines": lines[offset:], "offset": len(lines)})


@app.route("/api/debug/screenshots")
def api_debug_screenshots():
    """List all debug screenshot files."""
    shots = sorted(DATA_DIR.glob("debug_*.png"), key=lambda f: f.stat().st_mtime, reverse=True)
    return jsonify([
        {"name": f.name, "url": f"/debug/{f.name}",
         "modified": f.stat().st_mtime,
         "size_kb": round(f.stat().st_size / 1024, 1)}
        for f in shots
    ])


@app.route("/debug/<filename>")
def serve_debug_file(filename):
    """Serve a debug screenshot."""
    path = DATA_DIR / filename
    if not path.exists() or not filename.startswith("debug_"):
        return "Not found", 404
    return send_file(str(path), mimetype="image/png")


@app.route("/api/logs/scraper")
def api_full_scraper_log():
    """Return the full contents of scraper.log."""
    log_path = DATA_DIR / "scraper.log"
    if not log_path.exists():
        return jsonify({"content": "", "lines": []})
    text = log_path.read_text(encoding="utf-8", errors="replace")
    return jsonify({"content": text, "lines": text.splitlines()})


@app.route("/api/upload", methods=["POST"])
def api_upload():
    if "file" not in request.files:
        return jsonify({"error": "No file part"}), 400
    f = request.files["file"]
    if not f.filename:
        return jsonify({"error": "No file selected"}), 400
    ext = Path(f.filename).suffix.lower()
    if ext not in (".xlsx", ".csv"):
        return jsonify({"error": "Only .xlsx and .csv files are supported"}), 400
    save_path = UPLOAD_DIR / f.filename
    f.save(str(save_path))
    return jsonify({"name": f.filename, "path": str(save_path),
                    "size_kb": round(save_path.stat().st_size / 1024, 1)})


@app.route("/api/data")
def api_data():
    filepath = request.args.get("file")
    demo     = request.args.get("demo") == "1"

    if demo:
        df = make_demo_dataframe()
    elif not filepath:
        files = find_data_files()
        if not files:
            df = make_demo_dataframe()
            demo = True
        else:
            filepath = files[0]["path"]
            try:
                df = load_dataframe(filepath)
            except Exception as exc:
                return jsonify({"error": str(exc), "rows": [], "stats": {}})
    else:
        try:
            df = load_dataframe(filepath)
        except Exception as exc:
            return jsonify({"error": str(exc), "rows": [], "stats": {}})

    rows    = df.to_dict(orient="records")
    columns = list(df.columns)
    stats   = {"total": len(df), "columns": columns}

    for col in ["Industry", "Industry / Type"]:
        if col in df.columns:
            counts = df[col].replace("", "Unknown").value_counts().head(10).to_dict()
            stats["industry_chart"] = {"labels": list(counts.keys()), "values": list(counts.values())}
            break

    if "Location" in df.columns:
        counts = (df["Location"].replace("", "Unknown")
                  .str.split(",").str[0].str.strip()
                  .value_counts().head(10).to_dict())
        stats["location_chart"] = {"labels": list(counts.keys()), "values": list(counts.values())}

    if "Headcount" in df.columns:
        counts = df["Headcount"].replace("", "Unknown").value_counts().to_dict()
        stats["headcount_chart"] = {"labels": list(counts.keys()), "values": list(counts.values())}

    return jsonify({"rows": rows, "stats": stats, "columns": columns,
                    "file": "Demo Data" if demo else Path(filepath).name,
                    "demo": demo})


if __name__ == "__main__":
    print("\n  LinkedIn Company Data Viewer")
    print("  Open http://localhost:5000 in your browser\n")
    app.run(debug=True, port=5000)
