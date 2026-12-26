#!/usr/bin/env python3
"""Onchain Edge Index — independent rebuild and daily updater.

Standard library only. Commands:
  update             fetch fresh daily data, append it, rebuild dashboard
  build              rebuild dashboard + latest.json from existing data
  status             show current reading and data freshness
  install-schedule   install a macOS LaunchAgent to run `update` daily
  uninstall-schedule remove the LaunchAgent

The index methodology was reverse-engineered from the public Onchain Edge sheet:
  Index = mean(Puell Risk Factor, NUPL Risk Factor, MVRV Risk Factor)
  DCA Factor = banded lookup on the rounded index
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import plistlib
import subprocess
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

APP_DIR = Path(__file__).resolve().parent
SEED_PATH = APP_DIR / "seed_history.csv"
DATA_PATH = APP_DIR / "data" / "onchain_edge_daily.csv"
LATEST_PATH = APP_DIR / "data" / "latest.json"
DASHBOARD_PATH = APP_DIR / "dashboard.html"
TEMPLATE_PATH = APP_DIR / "dashboard_template.html"
LOG_DIR = APP_DIR / "logs"

# Last date present in the reconstructed public sheet. We never overwrite seed history.
SEED_END = date(2026, 12, 4)

APP_NAME = "onchain-edge-index"
USER_AGENT = "onchain-edge-index/1.0 (personal research; local script)"
LABEL = "com.onchainedge.index"
LAUNCH_AGENT_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"

COLUMNS = [
    "Date",
    "Price",
    "Puell Multiple",
    "Nupl",
    "MVRV",
    "Puell Risk Factor",
    "NUPL Risk Factor",
    "MVRV Risk Factor",
    "New Onchain Edge Index",
    "DCA Factor",
    "Source",
]

BANDS = [
    {
        "lo": 0,
        "hi": 10,
        "label": "Extremely good time to buy",
        "risk": "Extremely low risk",
        "dca": 2.0,
        "color": "#16a34a",
        "range_label": "0-10",
    },
    {
        "lo": 10,
        "hi": 20,
        "label": "Very good time to buy",
        "risk": "Low risk",
        "dca": 1.5,
        "color": "#22c55e",
        "range_label": "11-20",
    },
    {
        "lo": 20,
        "hi": 30,
        "label": "Good time to buy",
        "risk": "Moderate-low risk",
        "dca": 0.5,
        "color": "#84cc16",
        "range_label": "21-30",
    },
    {
        "lo": 30,
        "hi": 60,
        "label": "Neutral",
        "risk": "Medium risk",
        "dca": 0.0,
        "color": "#64748b",
        "range_label": "31-60",
    },
    {
        "lo": 60,
        "hi": 70,
        "label": "Good time to sell",
        "risk": "Moderate-high risk",
        "dca": -0.5,
        "color": "#f59e0b",
        "range_label": "61-70",
    },
    {
        "lo": 70,
        "hi": 80,
        "label": "Very good time to sell",
        "risk": "High risk",
        "dca": -1.5,
        "color": "#f97316",
        "range_label": "71-80",
    },
    {
        "lo": 80,
        "hi": 100,
        "label": "Extremely good time to sell",
        "risk": "Extremely high risk",
        "dca": -2.0,
        "color": "#ef4444",
        "range_label": "81-100",
    },
]

ATTRIBUTION = {
    "sheet": "Historical rows through 2026-12-04 reconstructed from the public Onchain Edge sheet.",
    "bitview": "Bitview (https://bitview.space), data CC BY 4.0",
    "explore21": "Explore21 (https://charts.explore21.com), data CC BY 4.0",
}


# ---------------------------------------------------------------------------
# Core index formula (reverse-engineered)
# ---------------------------------------------------------------------------

def clamp(v: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, v))


def puell_risk_factor(puell: float) -> float:
    """Puell Multiple -> Puell Risk Factor (0-100)."""
    if puell <= 0.5:
        v = 20.0 * puell
    elif puell <= 0.8:
        v = (100.0 * puell - 20.0) / 3.0
    elif puell <= 1.0:
        v = 50.0 * puell - 20.0
    elif puell <= 1.3:
        v = (100.0 * puell - 10.0) / 3.0
    elif puell <= 2.0:
        v = (100.0 * puell + 150.0) / 7.0
    elif puell <= 2.5:
        v = 20.0 * puell + 10.0
    elif puell < 4.0:
        v = (40.0 * puell + 80.0) / 3.0
    else:
        v = 100.0
    return clamp(v)


def nupl_risk_factor(nupl: float) -> float:
    """NUPL -> NUPL Risk Factor (0-100)."""
    if nupl <= -0.4:
        v = 0.0
    elif nupl <= -0.18:
        v = (500.0 * nupl + 310.0) / 11.0
    elif nupl <= 0.0:
        v = (500.0 * nupl + 270.0) / 9.0
    elif nupl <= 0.5:
        v = 20.0 * nupl + 30.0
    elif nupl <= 0.7:
        v = 50.0 * nupl + 25.0
    elif nupl <= 0.8:
        v = 100.0 * nupl
    else:
        v = (25.0 * nupl + 250.0) / 3.0
    return clamp(v)


def mvrv_risk_factor(mvrv: float) -> float:
    """MVRV -> MVRV Risk Factor (0-100)."""
    if mvrv <= 0.0:
        v = 0.0
    elif mvrv <= 0.8:
        v = 12.5 * mvrv
    elif mvrv <= 1.3:
        v = 20.0 * mvrv - 6.0
    elif mvrv <= 1.5:
        v = 50.0 * mvrv - 45.0
    else:
        v = 20.0 * mvrv
    return clamp(v)


def dca_for(index_value: float) -> float:
    """DCA factor lookup. Uses the rounded score, like the source sheet."""
    score = round(index_value, 2)
    if score <= 10:
        return 2.0
    if score <= 20:
        return 1.5
    if score <= 30:
        return 0.5
    if score <= 60:
        return 0.0
    if score <= 70:
        return -0.5
    if score <= 80:
        return -1.5
    return -2.0


def band_for(index_value: float) -> dict:
    score = round(index_value, 2)
    for b in BANDS:
        if score <= b["hi"]:
            return b
    return BANDS[-1]


def compute_index(puell: float, nupl: float, mvrv: float) -> dict:
    pr = puell_risk_factor(puell)
    nr = nupl_risk_factor(nupl)
    mr = mvrv_risk_factor(mvrv)
    idx = round((pr + nr + mr) / 3.0, 2)
    return {
        "Puell Risk Factor": round(pr, 3),
        "NUPL Risk Factor": round(nr, 3),
        "MVRV Risk Factor": round(mr, 3),
        "New Onchain Edge Index": idx,
        "DCA Factor": dca_for(idx),
    }


# ---------------------------------------------------------------------------
# CSV helpers
# ---------------------------------------------------------------------------

def cleanup_number(value: float, decimals: int) -> str:
    s = f"{float(value):.{decimals}f}"
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    if s in ("-0", ""):
        s = "0"
    return s


def row_from_dict(raw: dict) -> dict:
    def num(key: str) -> float:
        return float(str(raw[key]).strip().replace("$", "").replace(",", ""))

    return {
        "Date": str(raw["Date"]).strip().split(" ")[0],
        "Price": num("Price"),
        "Puell Multiple": num("Puell Multiple"),
        "Nupl": num("Nupl"),
        "MVRV": num("MVRV"),
        "Puell Risk Factor": num("Puell Risk Factor"),
        "NUPL Risk Factor": num("NUPL Risk Factor"),
        "MVRV Risk Factor": num("MVRV Risk Factor"),
        "New Onchain Edge Index": num("New Onchain Edge Index"),
        "DCA Factor": num("DCA Factor"),
        "Source": (raw.get("Source") or "sheet").strip() or "sheet",
    }


def read_rows(path: Path) -> list[dict]:
    rows: list[dict] = []
    with path.open(newline="", encoding="utf-8-sig") as fh:
        for raw in csv.DictReader(fh):
            if not raw or not (raw.get("Date") or "").strip():
                continue
            try:
                rows.append(row_from_dict(raw))
            except (KeyError, TypeError, ValueError) as exc:
                print(f"warning: skipping malformed row in {path.name}: {exc}", file=sys.stderr)
    rows.sort(key=lambda r: r["Date"])
    # de-duplicate by date, last wins
    dedup: dict[str, dict] = {}
    for r in rows:
        dedup[r["Date"]] = r
    return [dedup[d] for d in sorted(dedup)]


def write_rows(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(COLUMNS)
            for r in sorted(rows, key=lambda x: x["Date"]):
                writer.writerow(
                    [
                        r["Date"],
                        cleanup_number(r["Price"], 2),
                        cleanup_number(r["Puell Multiple"], 6),
                        cleanup_number(r["Nupl"], 6),
                        cleanup_number(r["MVRV"], 6),
                        cleanup_number(r["Puell Risk Factor"], 3),
                        cleanup_number(r["NUPL Risk Factor"], 3),
                        cleanup_number(r["MVRV Risk Factor"], 3),
                        cleanup_number(r["New Onchain Edge Index"], 2),
                        cleanup_number(r["DCA Factor"], 2),
                        r.get("Source", "sheet"),
                    ]
                )
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_or_init_data() -> list[dict]:
    if DATA_PATH.exists():
        rows = read_rows(DATA_PATH)
        if rows:
            return rows
    seed = read_rows(SEED_PATH)
    write_rows(DATA_PATH, seed)
    return seed


# ---------------------------------------------------------------------------
# HTTP / data sources
# ---------------------------------------------------------------------------

def http_get(url: str, timeout: int = 35) -> bytes:
    req = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    with urlopen(req, timeout=timeout) as resp:
        return resp.read()


def fetch_bitview(start: date, end: date) -> list[dict]:
    """Free, no-key, full-history daily data from Bitview's full node."""
    query = urlencode({"start": start.isoformat(), "end": end.isoformat(), "format": "csv"})
    url = (
        "https://bitview.space/api/series/price,mvrv,puell_multiple,nupl/day1/table?"
        + query
    )
    text = http_get(url).decode("utf-8-sig")
    out: list[dict] = []
    for raw in csv.DictReader(io.StringIO(text)):
        d = (raw.get("date") or "").strip()
        if not d or d < start.isoformat() or d >= end.isoformat():
            continue
        try:
            price = float(raw["price"])
            mvrv = float(raw["mvrv"])
            puell = float(raw["puell_multiple"])
            nupl_raw = raw.get("nupl")
            nupl = float(nupl_raw) if nupl_raw not in (None, "", "null") else 1.0 - 1.0 / mvrv
        except (KeyError, TypeError, ValueError):
            continue
        if not (price > 0 and mvrv > 0 and puell > 0):
            continue
        # NUPL is mathematically 1 - 1/MVRV; derive it for internal consistency.
        nupl = 1.0 - 1.0 / mvrv
        out.append({"date": d, "price": price, "puell": puell, "nupl": nupl, "mvrv": mvrv})
    out.sort(key=lambda r: r["date"])
    return out


def fetch_explore21(start: date, end: date) -> list[dict]:
    """Fallback: CC BY 4.0 CSV downloads from Explore21."""
    mvrv_text = http_get("https://charts.explore21.com/data/bitcoin-mvrv-ratio.csv", timeout=60).decode(
        "utf-8-sig"
    )
    puell_text = http_get("https://charts.explore21.com/data/bitcoin-puell-multiple.csv", timeout=60).decode(
        "utf-8-sig"
    )
    puell_by_date: dict[str, float] = {}
    for raw in csv.DictReader(io.StringIO(puell_text)):
        d = (raw.get("date") or "").strip()
        if not d:
            continue
        try:
            puell_by_date[d] = float(raw["puell_multiple"])
        except (KeyError, TypeError, ValueError):
            continue
    out: list[dict] = []
    for raw in csv.DictReader(io.StringIO(mvrv_text)):
        d = (raw.get("date") or "").strip()
        if not d or d < start.isoformat() or d >= end.isoformat():
            continue
        if d not in puell_by_date:
            continue
        try:
            mvrv = float(raw["mvrv_ratio"])
            price = float(raw["btc_close_usd"])
            puell = float(puell_by_date[d])
        except (KeyError, TypeError, ValueError):
            continue
        if not (mvrv > 0 and price > 0 and puell > 0):
            continue
        out.append(
            {
                "date": d,
                "price": price,
                "puell": puell,
                "nupl": 1.0 - 1.0 / mvrv,
                "mvrv": mvrv,
            }
        )
    out.sort(key=lambda r: r["date"])
    return out


def fetch_new_days(start: date, end: date, source: str = "auto") -> tuple[list[dict], str]:
    if source in ("auto", "bitview"):
        try:
            rows = fetch_bitview(start, end)
            return rows, "bitview"
        except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
            if source == "bitview":
                raise RuntimeError(f"Bitview fetch failed: {exc}") from exc
            print(f"warning: Bitview fetch failed ({exc}); trying Explore21 fallback", file=sys.stderr)
    try:
        rows = fetch_explore21(start, end)
        return rows, "explore21"
    except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
        raise RuntimeError(f"All data sources failed. Explore21: {exc}") from exc


def fetch_live_price() -> dict | None:
    """Best-effort live spot price for display only. Never used in the index."""
    try:
        raw = http_get("https://api.coinbase.com/v2/prices/BTC-USD/spot", timeout=10)
        data = json.loads(raw)
        price = float(data["data"]["amount"])
        if price > 0:
            return {"price": round(price, 2), "source": "Coinbase", "fetched_at": now_iso()}
    except Exception:
        pass
    try:
        raw = http_get("https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd", timeout=10)
        data = json.loads(raw)
        price = float(data["bitcoin"]["usd"])
        if price > 0:
            return {"price": round(price, 2), "source": "CoinGecko", "fetched_at": now_iso()}
    except Exception:
        pass
    return None


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# Outputs
# ---------------------------------------------------------------------------

def make_row(d: str, price: float, puell: float, nupl: float, mvrv: float, source: str) -> dict:
    idx = compute_index(puell, nupl, mvrv)
    return {
        "Date": d,
        "Price": round(float(price), 2),
        "Puell Multiple": round(float(puell), 6),
        "Nupl": round(float(nupl), 6),
        "MVRV": round(float(mvrv), 6),
        "Puell Risk Factor": idx["Puell Risk Factor"],
        "NUPL Risk Factor": idx["NUPL Risk Factor"],
        "MVRV Risk Factor": idx["MVRV Risk Factor"],
        "New Onchain Edge Index": idx["New Onchain Edge Index"],
        "DCA Factor": idx["DCA Factor"],
        "Source": source,
    }


def build_meta(rows: list[dict], live: dict | None, update_info: dict | None = None) -> dict:
    latest = rows[-1]
    band = band_for(latest["New Onchain Edge Index"])
    sources = sorted({r.get("Source", "sheet") for r in rows})
    return {
        "date": latest["Date"],
        "index": latest["New Onchain Edge Index"],
        "dca_factor": latest["DCA Factor"],
        "band": band,
        "btc_price": latest["Price"],
        "metrics": {
            "puell_multiple": latest["Puell Multiple"],
            "nupl": latest["Nupl"],
            "mvrv": latest["MVRV"],
        },
        "risk_factors": {
            "puell": latest["Puell Risk Factor"],
            "nupl": latest["NUPL Risk Factor"],
            "mvrv": latest["MVRV Risk Factor"],
        },
        "source": latest.get("Source", "sheet"),
        "sources": sources,
        "generated_at": now_iso(),
        "data_start": rows[0]["Date"],
        "data_end": latest["Date"],
        "row_count": len(rows),
        "bands": BANDS,
        "attribution": ATTRIBUTION,
        "live_price": live,
        "update": update_info or {},
    }


def compact_rows(rows: list[dict]) -> list[dict]:
    out = []
    for r in rows:
        out.append(
            {
                "d": r["Date"],
                "p": r["Price"],
                "pu": r["Puell Multiple"],
                "nu": r["Nupl"],
                "mv": r["MVRV"],
                "pr": r["Puell Risk Factor"],
                "nr": r["NUPL Risk Factor"],
                "mr": r["MVRV Risk Factor"],
                "i": r["New Onchain Edge Index"],
                "f": r["DCA Factor"],
            }
        )
    return out


def build_dashboard(rows: list[dict], meta: dict) -> None:
    if not TEMPLATE_PATH.exists():
        raise FileNotFoundError(f"dashboard template missing: {TEMPLATE_PATH}")
    template = TEMPLATE_PATH.read_text(encoding="utf-8")
    data_json = json.dumps(compact_rows(rows), separators=(",", ":"), ensure_ascii=True)
    meta_json = json.dumps(meta, separators=(",", ":"), ensure_ascii=True)
    html = template.replace("__DATA_JSON__", data_json).replace("__META_JSON__", meta_json)
    fd, tmp_name = tempfile.mkstemp(prefix="dashboard.", suffix=".tmp", dir=str(APP_DIR))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(html)
        os.replace(tmp_name, DASHBOARD_PATH)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def write_latest(meta: dict) -> None:
    LATEST_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="latest.", suffix=".tmp", dir=str(LATEST_PATH.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(meta, fh, indent=2)
            fh.write("\n")
        os.replace(tmp_name, LATEST_PATH)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def publish(rows: list[dict], live: dict | None, update_info: dict | None = None) -> dict:
    rows = sorted(rows, key=lambda r: r["Date"])
    write_rows(DATA_PATH, rows)
    meta = build_meta(rows, live, update_info)
    write_latest(meta)
    build_dashboard(rows, meta)
    return meta


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_update(args: argparse.Namespace) -> int:
    rows = load_or_init_data()
    by_date = {r["Date"]: r for r in rows}
    seed_end_str = SEED_END.isoformat()
    today = datetime.now(timezone.utc).date()

    stored_after_seed = [d for d in by_date if d > seed_end_str]
    first_allowed = SEED_END + timedelta(days=1)
    if stored_after_seed:
        latest_stored = date.fromisoformat(max(stored_after_seed))
        # Refresh the last 3 source-managed days to pick up revisions.
        start = max(first_allowed, latest_stored - timedelta(days=2))
    else:
        start = first_allowed
    end = today + timedelta(days=1)  # API end is exclusive

    added = 0
    updated = 0
    used_source = None
    fetch_note = ""
    if start < end:
        try:
            fetched, used_source = fetch_new_days(start, end, args.source)
        except RuntimeError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        for item in fetched:
            d = item["date"]
            if d <= seed_end_str:
                continue
            new_row = make_row(d, item["price"], item["puell"], item["nupl"], item["mvrv"], used_source)
            old = by_date.get(d)
            if old is None:
                added += 1
            elif (
                abs(old["New Onchain Edge Index"] - new_row["New Onchain Edge Index"]) > 0.004
                or abs(old["Price"] - new_row["Price"]) > 0.01
                or old.get("Source") != new_row["Source"]
            ):
                updated += 1
            by_date[d] = new_row
        fetch_note = f"{used_source} {start.isoformat()}..{(end - timedelta(days=1)).isoformat()}"
    else:
        fetch_note = "no new dates to fetch"

    rows = [by_date[d] for d in sorted(by_date)]
    live = None if args.no_live_price else fetch_live_price()
    info = {"fetched": fetch_note, "added": added, "updated": updated, "source": used_source}
    meta = publish(rows, live, info)

    print(
        f"{meta['date']}  index={meta['index']:.2f}  DCA={meta['dca_factor']:g}  "
        f"band={meta['band']['label']}  price=${meta['btc_price']:,.2f}  "
        f"rows={meta['row_count']}  (+{added} new, {updated} updated via {used_source or 'none'})"
    )
    return 0


def cmd_build(args: argparse.Namespace) -> int:
    rows = load_or_init_data()
    meta = publish(rows, None, {"fetched": "build only"})
    print(f"Rebuilt {DASHBOARD_PATH} and {LATEST_PATH} from {len(rows)} rows through {meta['date']} (index {meta['index']:.2f}).")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    rows = load_or_init_data()
    meta = build_meta(rows, None)
    latest_date = date.fromisoformat(meta["date"])
    age = (datetime.now(timezone.utc).date() - latest_date).days
    print(f"Data:       {meta['data_start']} -> {meta['data_end']}  ({meta['row_count']} rows, source of latest: {meta['source']})")
    print(f"Latest:     {meta['date']}  index={meta['index']:.2f}  DCA={meta['dca_factor']:g}  {meta['band']['label']} ({meta['band']['risk']})")
    print(f"Price:      ${meta['btc_price']:,.2f}")
    print(f"Metrics:    Puell={meta['metrics']['puell_multiple']:.4g}  NUPL={meta['metrics']['nupl']:.4g}  MVRV={meta['metrics']['mvrv']:.4g}")
    print(f"Risk fctrs: Puell={meta['risk_factors']['puell']:.3f}  NUPL={meta['risk_factors']['nupl']:.3f}  MVRV={meta['risk_factors']['mvrv']:.3f}")
    print(f"Freshness:  {age} day(s) behind UTC today")
    print(f"Dashboard:  {DASHBOARD_PATH}")
    return 0


def cmd_install_schedule(args: argparse.Namespace) -> int:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    LAUNCH_AGENT_PATH.parent.mkdir(parents=True, exist_ok=True)
    plist = {
        "Label": LABEL,
        "ProgramArguments": [sys.executable, str(APP_DIR / "onchain_edge.py"), "update"],
        "WorkingDirectory": str(APP_DIR),
        "StartCalendarInterval": {"Hour": args.hour, "Minute": args.minute},
        "StandardOutPath": str(LOG_DIR / "update.log"),
        "StandardErrorPath": str(LOG_DIR / "update.err.log"),
        "EnvironmentVariables": {
            "PYTHONUNBUFFERED": "1",
            "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
        },
        "RunAtLoad": False,
    }
    with LAUNCH_AGENT_PATH.open("wb") as fh:
        plistlib.dump(plist, fh)
    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(LAUNCH_AGENT_PATH)], capture_output=True)
    res = subprocess.run(
        ["launchctl", "bootstrap", f"gui/{uid}", str(LAUNCH_AGENT_PATH)],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        print(f"Wrote {LAUNCH_AGENT_PATH} but launchctl bootstrap failed: {res.stderr.strip()}", file=sys.stderr)
        print("You can load it manually with: launchctl bootstrap gui/$(id -u) " + str(LAUNCH_AGENT_PATH), file=sys.stderr)
        return 1
    print(
        f"Installed daily job {LABEL}: runs `update` at {args.hour:02d}:{args.minute:02d} local time.\n"
        f"Plist: {LAUNCH_AGENT_PATH}\nLogs:  {LOG_DIR / 'update.log'} and {LOG_DIR / 'update.err.log'}"
    )
    return 0


def cmd_uninstall_schedule(args: argparse.Namespace) -> int:
    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(LAUNCH_AGENT_PATH)], capture_output=True)
    if LAUNCH_AGENT_PATH.exists():
        LAUNCH_AGENT_PATH.unlink()
        print(f"Removed {LAUNCH_AGENT_PATH}")
    else:
        print("No schedule was installed.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Onchain Edge Index — independent rebuild")
    sub = p.add_subparsers(dest="command", required=True)

    u = sub.add_parser("update", help="fetch new daily data and rebuild outputs")
    u.add_argument("--source", choices=["auto", "bitview", "explore21"], default="auto")
    u.add_argument("--no-live-price", action="store_true", help="skip best-effort spot price fetch")
    u.set_defaults(func=cmd_update)

    b = sub.add_parser("build", help="rebuild dashboard and latest.json from stored data")
    b.set_defaults(func=cmd_build)

    s = sub.add_parser("status", help="print latest reading and data freshness")
    s.set_defaults(func=cmd_status)

    i = sub.add_parser("install-schedule", help="install daily macOS LaunchAgent")
    i.add_argument("--hour", type=int, default=7, help="local hour (0-23), default 7")
    i.add_argument("--minute", type=int, default=15, help="local minute (0-59), default 15")
    i.set_defaults(func=cmd_install_schedule)

    x = sub.add_parser("uninstall-schedule", help="remove daily macOS LaunchAgent")
    x.set_defaults(func=cmd_uninstall_schedule)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
