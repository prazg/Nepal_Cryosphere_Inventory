#!/usr/bin/env python3
"""
Upstream data synchronization for Nepal_Cryosphere_Inventory
------------------------------------------------------------
Pure standard-library updater (no extra pip dependencies) that monitors:
1. ICIMOD HMAGLOFDB (10.26066/RDS.1973283) for new GLOF releases (v5.0+).
2. ICIMOD HKH Glaciers 1990-2020 (10.26066/rds.1973447) for updated timestamps.
3. Zenodo Kumar & Vijay Glacial Lakes (10.5281/zenodo.17948783) for new versions.
4. Zenodo Lützow, Veh & Korup Global GLOF Database (10.5281/zenodo.7330344),
   extracting the Nepal slice (CC BY 4.0) for cross-inventory GLOF audit.
5. OpenAlex API (CC0 metadata) for recent peer-reviewed Nepal cryosphere papers.

Run live:   python -m nepal_glaciers.update_external
Run local:  python -m nepal_glaciers.update_external --local-dir <dir>
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import pathlib
import re
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from typing import Any

from .config import ROOT, SOURCE

WEB = ROOT / "docs" / "data"
WEB.mkdir(parents=True, exist_ok=True)
SOURCE.mkdir(parents=True, exist_ok=True)

ICIMOD_GLOF_URL = "https://doi.org/10.26066/RDS.1973283"
ICIMOD_GLACIER_URL = "https://doi.org/10.26066/rds.1973447"
ZENODO_KV26_API = "https://zenodo.org/api/records/17948783"
ZENODO_LUTZOW_API = "https://zenodo.org/api/records/7330344"
OPENALEX_URL = (
    "https://api.openalex.org/works?"
    "search=Nepal+glacier+glacial+lake+cryosphere"
    "&filter=title.search:Nepal%7CHimalaya%7CKhumbu%7CLangtang,from_publication_date:2025-01-01,language:en"
    "&sort=publication_date:desc&per-page=40"
)

NS_TABLE = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
NS_TEXT = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
NS_OFFICE = "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}"
NEPAL_SHEETS = {"RGI60_14_SouthAsiaWest", "RGI60_15_SouthAsiaEast"}

CRYO_TERMS = (
    "glacier",
    "glacial",
    "glof",
    "outburst",
    "cryosphere",
    "permafrost",
    "ice avalanche",
    "rock-ice",
    "snowline",
    "mass balance",
    "moraine",
    "supraglacial",
    "proglacial",
    "khumbu",
    "imja",
    "tsho",
    "langtang",
    "lhende",
    "melamchi",
    "thame",
    "debris-covered",
    "palaeoglaciation",
)


def http_get_bytes(url: str, timeout: int = 30) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Nepal-Cryosphere-Inventory-updater/1.1 (+https://github.com/prazg/Nepal_Cryosphere_Inventory)"
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def parse_icimod_rds_html(html: str) -> dict[str, Any]:
    """Extract embedded metadata from ICIMOD RDS landing pages."""
    count_m = re.search(r"We document\s+([\d,]+)\s+individual GLOFs", html, re.I)
    created_m = re.search(r'creation\s*:\s*"([^"]+)"', html)
    pub_m = re.search(r'publication\s*:\s*"([^"]+)"', html)
    title_m = re.search(r"<h1[^>]*>([^<]+)</h1>", html)
    return {
        "title": title_m.group(1).strip() if title_m else None,
        "reported_event_count": int(count_m.group(1).replace(",", "")) if count_m else None,
        "creation_timestamp": created_m.group(1) if created_m else None,
        "publication_date": pub_m.group(1) if pub_m else None,
    }


def read_ods_nepal_glofs(ods_path: pathlib.Path) -> list[dict[str, Any]]:
    """Stream-parse Nepal GLOF events from Lützow et al.'s Global GLOF Database ODS."""
    sheets: dict[str, list[list[str]]] = {}
    with zipfile.ZipFile(ods_path) as zf:
        with zf.open("content.xml") as f:
            cur_sheet: str | None = None
            cur_rows: list[list[str]] | None = None
            cur_row: list[str] | None = None
            for event, elem in ET.iterparse(f, events=("start", "end")):
                tag = elem.tag
                if event == "start" and tag == NS_TABLE + "table":
                    name = elem.attrib.get(NS_TABLE + "name", "")
                    if name in NEPAL_SHEETS:
                        cur_sheet = name
                        cur_rows = []
                elif event == "end" and tag == NS_TABLE + "table":
                    if cur_sheet is not None and cur_rows is not None:
                        sheets[cur_sheet] = cur_rows
                    cur_sheet = None
                    cur_rows = None
                    elem.clear()
                elif cur_sheet is not None:
                    if event == "start" and tag == NS_TABLE + "table-row":
                        cur_row = []
                    elif event == "end" and tag == NS_TABLE + "table-cell" and cur_row is not None:
                        rep = int(elem.attrib.get(NS_TABLE + "number-columns-repeated", "1"))
                        otype = elem.attrib.get(NS_OFFICE + "value-type", "")
                        if otype == "float" and (NS_OFFICE + "value") in elem.attrib:
                            val = elem.attrib[NS_OFFICE + "value"]
                        elif otype == "date" and (NS_OFFICE + "date-value") in elem.attrib:
                            val = elem.attrib[NS_OFFICE + "date-value"]
                        else:
                            val = "\n".join(
                                "".join(p.itertext()) for p in elem.findall(NS_TEXT + "p")
                            ).strip()
                        if rep > 200 and not val:
                            elem.clear()
                            continue
                        cur_row.extend([val] * rep)
                        elem.clear()
                    elif event == "end" and tag == NS_TABLE + "table-row" and cur_row is not None:
                        while cur_row and cur_row[-1] == "":
                            cur_row.pop()
                        if cur_row and cur_rows is not None:
                            cur_rows.append(cur_row)
                        cur_row = None
                        elem.clear()

    out: list[dict[str, Any]] = []
    for sh, rows in sorted(sheets.items()):
        if len(rows) < 4:
            continue
        hdr = rows[0]
        for r in rows[3:]:
            d = {hdr[i]: (r[i] if i < len(r) else "") for i in range(len(hdr))}
            country = str(d.get("Country", "")).strip()
            if "nepal" not in country.lower():
                continue
            try:
                lat = round(float(str(d.get("Latitude", "")).strip()), 5)
                lon = round(float(str(d.get("Longitude", "")).strip()), 5)
            except ValueError:
                lat, lon = None, None
            yr = None
            raw_date = ""
            for col in ("Date", "Date_Min", "Date_Max"):
                v = str(d.get(col, "")).strip()
                if v and not raw_date:
                    raw_date = re.sub(r"[T ]00:00:00$", "", v)
                m = re.search(r"\b(1[5-9]\d{2}|20[0-2]\d)\b", v)
                if m and yr is None:
                    yr = int(m.group(1))
            fat_m = re.search(r"\d+", str(d.get("reported_fatalities", "")).replace(",", ""))
            out.append(
                {
                    "rgi_region": sh,
                    "country": country,
                    "mountain_range": str(d.get("Mountain_range_Region", "")).strip(),
                    "lake": str(d.get("Lake", "")).strip(),
                    "glacier": str(d.get("Glacier", "")).strip(),
                    "lake_type": str(d.get("Lake_type", "")).strip(),
                    "lat": "" if lat is None else lat,
                    "lon": "" if lon is None else lon,
                    "date": raw_date,
                    "year": "" if yr is None else yr,
                    "fatalities": int(fat_m.group(0)) if fat_m else "",
                    "reference": str(d.get("Reference", "")).strip()[:260],
                }
            )
    return out


def normalize_openalex_works(raw_payload: dict[str, Any], limit: int = 20) -> dict[str, Any]:
    """Filter OpenAlex works to cryosphere/glacier/lake/GLOF research in Nepal & Himalaya."""
    seen: set[str] = set()
    works: list[dict[str, Any]] = []
    for w in raw_payload.get("results", []):
        title = re.sub(r"\s+", " ", (w.get("title") or "").strip())
        if len(title) < 18:
            continue
        low = title.lower()
        if not any(term in low for term in CRYO_TERMS):
            continue
        norm_t = re.sub(r"[^a-z0-9]+", "", low)
        if norm_t in seen:
            continue
        wtype = w.get("type") or ""
        venue = (((w.get("primary_location") or {}).get("source") or {}).get("display_name") or "").strip()
        if wtype in ("dataset", "software", "other") and "zenodo" in venue.lower():
            continue
        seen.add(norm_t)
        authors = [
            (a.get("author") or {}).get("display_name", "")
            for a in (w.get("authorships") or [])[:4]
        ]
        authors = [a for a in authors if a]
        if len(w.get("authorships") or []) > 4:
            authors.append("et al.")
        works.append(
            {
                "title": title,
                "date": w.get("publication_date") or str(w.get("publication_year") or ""),
                "authors": ", ".join(authors),
                "venue": venue or (wtype.replace("-", " ").title() if wtype else "Preprint"),
                "doi": w.get("doi") or w.get("id") or "",
                "is_oa": bool((w.get("open_access") or {}).get("is_oa")),
                "nepal_focus": any(k in low for k in ("nepal", "khumbu", "langtang", "everest", "imja", "lhende", "melamchi", "thame", "annapurna")),
            }
        )
        if len(works) >= limit:
            break
    return {
        "source": "OpenAlex Works API (CC0 metadata), cryosphere-filtered since 2025",
        "total_matching_works": int((raw_payload.get("meta") or {}).get("count") or len(works)),
        "works": works,
    }


def sync_all(local_dir: pathlib.Path | None = None, local_hmaglofdb_total: int = 766) -> dict[str, Any]:
    now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    status: dict[str, Any] = {
        "checked_at_utc": now_iso,
        "icimod_hmaglofdb": {"doi": "10.26066/RDS.1973283", "local_hma_count": local_hmaglofdb_total},
        "icimod_glaciers_2020": {"doi": "10.26066/rds.1973447", "pinned_creation": "2026-03-17T14:07:10"},
        "zenodo_kv26_lakes": {"doi": "10.5281/zenodo.17948783", "pinned_record_id": 17948783},
        "zenodo_lutzow_glof": {"concept_doi": "10.5281/zenodo.7330344"},
        "openalex": {},
        "any_update_available": False,
    }

    # 1. ICIMOD HMAGLOFDB
    try:
        if local_dir and (local_dir / "icimod_rds.html").exists():
            html = (local_dir / "icimod_rds.html").read_text(errors="ignore")
        else:
            html = http_get_bytes(ICIMOD_GLOF_URL).decode("utf-8", errors="ignore")
        info = parse_icimod_rds_html(html)
        rep = info.get("reported_event_count")
        info["update_available"] = bool(rep and rep > local_hmaglofdb_total)
        status["icimod_hmaglofdb"].update(info)
    except Exception as exc:
        status["icimod_hmaglofdb"]["error"] = str(exc)

    # 2. ICIMOD HKH Glaciers 1990-2020
    try:
        if local_dir and (local_dir / "icimod_glaciers_rds.html").exists():
            html = (local_dir / "icimod_glaciers_rds.html").read_text(errors="ignore")
        else:
            html = http_get_bytes(ICIMOD_GLACIER_URL).decode("utf-8", errors="ignore")
        info = parse_icimod_rds_html(html)
        ts = info.get("creation_timestamp")
        info["update_available"] = bool(ts and ts > status["icimod_glaciers_2020"]["pinned_creation"])
        status["icimod_glaciers_2020"].update(info)
    except Exception as exc:
        status["icimod_glaciers_2020"]["error"] = str(exc)

    # 3. Zenodo Kumar & Vijay Glacial Lakes
    try:
        if local_dir and (local_dir / "zenodo_kv26.json").exists():
            zk = json.loads((local_dir / "zenodo_kv26.json").read_text(encoding="utf-8"))
        else:
            zk = json.loads(http_get_bytes(ZENODO_KV26_API).decode("utf-8"))
        rec_id = zk.get("id")
        latest_url = (zk.get("links") or {}).get("latest")
        if latest_url and not local_dir:
            try:
                zk = json.loads(http_get_bytes(latest_url).decode("utf-8"))
                rec_id = zk.get("id")
            except Exception:
                pass
        status["zenodo_kv26_lakes"].update(
            {
                "latest_record_id": rec_id,
                "publication_date": (zk.get("metadata") or {}).get("publication_date"),
                "version": (zk.get("metadata") or {}).get("version"),
                "update_available": bool(rec_id and int(rec_id) != 17948783),
            }
        )
    except Exception as exc:
        status["zenodo_kv26_lakes"]["error"] = str(exc)

    # 4. Zenodo Lützow Global GLOF Database (Nepal cross-inventory slice)
    try:
        if local_dir and (local_dir / "zenodo_glof.json").exists():
            zl = json.loads((local_dir / "zenodo_glof.json").read_text(encoding="utf-8"))
        else:
            zl = json.loads(http_get_bytes(ZENODO_LUTZOW_API).decode("utf-8"))
        meta = zl.get("metadata") or {}
        ods_file = next(
            (f for f in zl.get("files", []) if f["key"].startswith("glofdatabase") and f["key"].endswith(".ods")),
            None,
        )
        status["zenodo_lutzow_glof"].update(
            {
                "record_id": zl.get("id"),
                "version": meta.get("version"),
                "publication_date": meta.get("publication_date"),
                "doi": zl.get("doi") or f"10.5281/zenodo.{zl.get('id')}",
                "file": ods_file["key"] if ods_file else None,
            }
        )
        ods_local = (local_dir / ods_file["key"]) if (local_dir and ods_file) else None
        nepal_rows: list[dict[str, Any]] | None = None
        if ods_local and ods_local.exists():
            nepal_rows = read_ods_nepal_glofs(ods_local)
        elif ods_file and not local_dir:
            tmp_ods = SOURCE / "_tmp_lutzow.ods"
            try:
                tmp_ods.write_bytes(http_get_bytes(ods_file["links"]["self"], timeout=90))
                nepal_rows = read_ods_nepal_glofs(tmp_ods)
            finally:
                tmp_ods.unlink(missing_ok=True)
        if nepal_rows is not None:
            out_csv = SOURCE / "lutzow_nepal_latest.csv"
            fields = [
                "rgi_region", "country", "mountain_range", "lake", "glacier",
                "lake_type", "lat", "lon", "date", "year", "fatalities", "reference",
            ]
            with out_csv.open("w", encoding="utf-8", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=fields)
                w.writeheader()
                w.writerows(nepal_rows)
            status["zenodo_lutzow_glof"]["n_nepal_rows"] = len(nepal_rows)
    except Exception as exc:
        status["zenodo_lutzow_glof"]["error"] = str(exc)

    # 5. OpenAlex Nepal cryosphere literature
    try:
        if local_dir and (local_dir / "openalex_nepal_cryo.json").exists():
            oa_raw = json.loads((local_dir / "openalex_nepal_cryo.json").read_text(encoding="utf-8"))
        else:
            oa_raw = json.loads(http_get_bytes(OPENALEX_URL).decode("utf-8"))
        lit = normalize_openalex_works(oa_raw)
        lit["checked_at_utc"] = now_iso
        (WEB / "recent_literature.json").write_text(json.dumps(lit, indent=2), encoding="utf-8")
        status["openalex"] = {
            "total_matching_works": lit["total_matching_works"],
            "included_works": len(lit["works"]),
        }
    except Exception as exc:
        status["openalex"]["error"] = str(exc)

    status["any_update_available"] = any(
        bool((status.get(k) or {}).get("update_available"))
        for k in ("icimod_hmaglofdb", "icimod_glaciers_2020", "zenodo_kv26_lakes")
    )
    (WEB / "upstream_status.json").write_text(json.dumps(status, indent=2), encoding="utf-8")
    return status


def main() -> None:
    ap = argparse.ArgumentParser(description="Check upstream Nepal cryosphere datasets & literature.")
    ap.add_argument("--local-dir", type=pathlib.Path, default=None)
    args = ap.parse_args()
    st = sync_all(local_dir=args.local_dir)
    print(json.dumps(st, indent=2))


if __name__ == "__main__":
    main()
