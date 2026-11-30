"""PC-only: build data_static/us_exchanges.csv from KIS public master files.

Usage: python scripts/build_us_exchanges.py
Not imported by the app. Covers only tickers in sp500.csv and etfs.csv.
Output columns: ticker,exchange[,kis_symbol]; kis_symbol is filled only where KIS
spells a share-class ticker differently (e.g. BRK-B -> BRK/B).
"""
from __future__ import annotations

import csv
import io
import sys
import zipfile
from pathlib import Path

import httpx

BASE = "https://new.real.download.dws.co.kr/common/master/{}mst.cod.zip"
MASTERS = {"nas": "NASD", "nys": "NYSE", "ams": "AMEX"}
STATIC = Path(__file__).resolve().parents[1] / "data_static"
SYMBOL_COL = 4


def fetch_symbols(code: str) -> set[str]:
    r = httpx.get(BASE.format(code), timeout=60, headers={"User-Agent": "dragonmoney-research-bot"})
    r.raise_for_status()
    z = zipfile.ZipFile(io.BytesIO(r.content))
    text = z.read(z.namelist()[0]).decode("cp949", "replace")
    out = set()
    for line in text.splitlines():
        cols = line.split("\t")
        if len(cols) > SYMBOL_COL and cols[SYMBOL_COL].strip():
            out.add(cols[SYMBOL_COL].strip())
    return out


def universe() -> list[str]:
    tickers: list[str] = []
    for name in ("sp500.csv", "etfs.csv"):
        with open(STATIC / name, encoding="utf-8", newline="") as f:
            tickers += [r["ticker"] for r in csv.DictReader(f)]
    return list(dict.fromkeys(tickers))


def main() -> int:
    try:
        masters = {ex: fetch_symbols(code) for code, ex in MASTERS.items()}
    except Exception as e:  # noqa: BLE001
        print(f"Could not download KIS master files: {e}", file=sys.stderr)
        print("Download nasmst/nysmst/amsmst.cod.zip manually and retry from a networked PC.", file=sys.stderr)
        return 1
    rows, missing = [], []
    for t in universe():
        found = None
        for ex in ("NASD", "NYSE", "AMEX"):  # priority order if listed in several masters
            if t in masters[ex]:
                found = (ex, "")
                break
            alt = t.replace("-", "/").replace(".", "/")
            if alt != t and alt in masters[ex]:
                found = (ex, alt)
                break
        if found:
            rows.append((t, *found))
        else:
            missing.append(t)
    with open(STATIC / "us_exchanges.csv", "w", encoding="utf-8", newline="\n") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["ticker", "exchange", "kis_symbol"])
        w.writerows(rows)
    print(f"wrote {len(rows)} rows; not found ({len(missing)}): {' '.join(missing)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
