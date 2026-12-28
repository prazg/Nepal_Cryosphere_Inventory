"""
Step 5 - regenerate all web layers, sparkline series, Atom feed, and summary
payloads under docs/data/ for GitHub Pages.

Reads directly from canonical outputs in data/ (falling back to build/ only if
explicitly missing from data/), so `make web` and CI checks run cleanly on a
fresh clone without needing 1.6 GB of raw ITS_LIVE tiles.

Simplification tolerances: 60 m for RGI & ICIMOD glaciers, 15 m for lakes,
250 m for province outlines. Full-resolution GeoPackages stay in data/.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import re
import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import geopandas as gpd
import numpy as np
import pandas as pd

from .config import AEA_NEPAL, BUILD, GLOF_CSV, GLOF_ENCODING, OUT, RAW, ROOT, SOURCE

WEB = ROOT / "docs" / "data"
GLACIER_TOL_M = 60
LAKE_TOL_M = 15
PROV_TOL_M = 250


def clean_district_name(val: Any) -> str:
    """Normalise OSM district names (strip ' District (Nepal)' / ' District' suffixes)."""
    if val is None or (isinstance(val, float) and math.isnan(val)):
        return ""
    s = str(val).strip()
    if not s or s.lower() == "none":
        return ""
    s = re.sub(r"\s+District\s*\(Nepal\)\s*$", "", s, flags=re.I)
    s = re.sub(r"\s+District\s*$", "", s, flags=re.I)
    return s.strip()


def _clean_text(v: Any) -> str:
    if v is None or (isinstance(v, float) and math.isnan(v)) or pd.isna(v):
        return ""
    s = str(v).replace("\u00a0", " ").replace("\u200b", "")
    s = unicodedata.normalize("NFKC", s)
    s = re.sub(r"\s+", " ", s).strip()
    return "" if s in ("", "-", "NA", "N/A", "na", "nan", "None") else s


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def _round_coords(gj: dict[str, Any], nd: int) -> dict[str, Any]:
    def r(c):
        if isinstance(c[0], (list, tuple)):
            return [r(x) for x in c]
        return [round(c[0], nd), round(c[1], nd)]

    for f in gj["features"]:
        f["geometry"]["coordinates"] = r(f["geometry"]["coordinates"])
        f.pop("id", None)
    return gj


def _write_geojson(gdf: gpd.GeoDataFrame, cols: list[str], tol: float, path: Path, nd: int) -> int:
    geom = gdf.to_crs(AEA_NEPAL).geometry.simplify(tol, preserve_topology=True).to_crs(4326)
    out = gpd.GeoDataFrame(gdf[cols].copy(), geometry=geom.values, crs=4326)
    gj = _round_coords(json.loads(out.to_json()), nd)
    # Strip NaN -> null cleanly
    path.write_text(json.dumps(gj, separators=(",", ":")), encoding="utf-8")
    return path.stat().st_size


def _parse_num_marker(v: Any) -> tuple[float | None, bool]:
    s = _clean_text(v)
    if not s:
        return None, False
    is_min = "+" in s
    c = s.replace(",", "").replace("+", "").replace("~", "").replace("°", "").strip()
    try:
        return float(c), is_min
    except ValueError:
        return None, is_min


def build_glof_layers(csv_path: Path | None = None) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """Build cleaned Nepal GLOF points GeoJSON, runout LineStrings GeoJSON, and summary records."""
    path = csv_path or Path(str(GLOF_CSV))
    gf = pd.read_csv(path, encoding=GLOF_ENCODING, low_memory=False, dtype=str)
    gf = gf[gf.Country.astype(str).str.contains("Nepal", case=False, na=False)].copy()

    pt_feats: list[dict[str, Any]] = []
    run_feats: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []

    for _, row in gf.iterrows():
        la, _ = _parse_num_marker(row.get("Lat_lake"))
        lo, _ = _parse_num_marker(row.get("Lon_lake"))
        if la is None or lo is None:
            continue
        ila, _ = _parse_num_marker(row.get("Lat_impact"))
        ilo, _ = _parse_num_marker(row.get("Lon_impact"))
        el_l, _ = _parse_num_marker(row.get("Elev_lake"))
        el_i, _ = _parse_num_marker(row.get("Elev_impact"))

        ye_s = _clean_text(row.get("Year_exact"))
        ya_s = _clean_text(row.get("Year_approx"))
        yr: int | None = None
        prec = "unknown"
        if re.fullmatch(r"\d{4}", ye_s):
            yr, prec = int(ye_s), "exact"
        elif re.fullmatch(r"\d{4}", ya_s):
            yr, prec = int(ya_s), "year"
        elif ya_s:
            m = re.search(r"(\d{4})", ya_s)
            if m:
                yr, prec = int(m.group(1)), "approx"

        deaths, dmin = _parse_num_marker(row.get("Lives_total"))
        econ, _ = _parse_num_marker(row.get("Econ_damage"))
        vol, _ = _parse_num_marker(row.get("Volume"))

        rkm = round(_haversine_km(la, lo, ila, ilo), 2) if (ila is not None and ilo is not None) else None
        drop = round(el_l - el_i, 1) if (el_l is not None and el_i is not None) else None
        ang = (
            round(math.degrees(math.atan((drop / 1000.0) / rkm)), 2)
            if (rkm is not None and rkm > 0.01 and drop is not None and drop > 0)
            else None
        )

        props = {
            "nm": _clean_text(row.get("Lake_name")) or "Unnamed",
            "gl": _clean_text(row.get("Glacier_name")),
            "yr": yr,
            "prec": prec,
            "typ": _clean_text(row.get("Lake_type")) or "Unknown",
            "basin": _clean_text(row.get("River_Basin")),
            "elev": int(round(el_l)) if el_l is not None else None,
            "deaths": int(round(deaths)) if (deaths is not None and deaths > 0) else None,
            "dmin": True if dmin else None,
            "econ": econ if (econ is not None and econ > 0) else None,
            "vol": vol if (vol is not None and vol > 0) else None,
            "drv": _clean_text(row.get("Driver_GLOF")),
            "mech": _clean_text(row.get("Mechanism")),
            "infra": _clean_text(row.get("Infra")),
            "itype": _clean_text(row.get("Impact_type")),
            "rkm": rkm,
            "drop": drop,
            "ang": ang,
            "ref": _clean_text(row.get("Ref_scientific")),
            "rfull": _clean_text(row.get("Ref_scientific_full")),
            "rem": _clean_text(row.get("Remarks")),
        }
        clean_props = {k: v for k, v in props.items() if v not in (None, "")}
        pt_feats.append(
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [round(lo, 5), round(la, 5)]},
                "properties": clean_props,
            }
        )
        records.append({**clean_props, "lat": round(la, 5), "lon": round(lo, 5)})

        if ila is not None and ilo is not None:
            rprops = {
                "nm": props["nm"],
                "yr": yr,
                "basin": props["basin"],
                "itype": props["itype"] or "Impact",
                "rkm": rkm,
                "drop": drop,
                "ang": ang,
            }
            run_feats.append(
                {
                    "type": "Feature",
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [[round(lo, 5), round(la, 5)], [round(ilo, 5), round(ila, 5)]],
                    },
                    "properties": {k: v for k, v in rprops.items() if v not in (None, "")},
                }
            )

    records.sort(key=lambda r: (-(r.get("yr") or 0), -(r.get("deaths") or 0), r.get("nm", "")))
    return (
        {"type": "FeatureCollection", "features": pt_feats},
        {"type": "FeatureCollection", "features": run_feats},
        records,
    )


def reconcile_nepal_glofs(ic_records: list[dict[str, Any]], lutz_csv: Path) -> dict[str, Any] | None:
    """Compare Nepal HMAGLOFDB events against Lützow et al. Nepal slice (5 km, +-1 yr)."""
    if not lutz_csv.exists():
        return None
    df = pd.read_csv(lutz_csv, low_memory=False)
    df["_la"] = pd.to_numeric(df["lat"], errors="coerce")
    df["_lo"] = pd.to_numeric(df["lon"], errors="coerce")
    df["_yr"] = pd.to_numeric(df["year"], errors="coerce")
    valid = df.dropna(subset=["_la", "_lo"]).reset_index(drop=True)

    matched = 0
    unmatched_ext: list[dict[str, Any]] = []
    for _, r in valid.iterrows():
        la, lo, yr = float(r["_la"]), float(r["_lo"]), r["_yr"]
        hit = False
        for ic in ic_records:
            km = _haversine_km(la, lo, ic["lat"], ic["lon"])
            if km <= 5.0:
                iyr = ic.get("yr")
                if pd.isna(yr) or (iyr is not None and abs(iyr - yr) <= 1):
                    hit = True
                    break
        if hit:
            matched += 1
        else:
            unmatched_ext.append(
                {
                    "date": _clean_text(r.get("date")) or ("" if pd.isna(yr) else str(int(yr))),
                    "year": None if pd.isna(yr) else int(yr),
                    "lake": _clean_text(r.get("lake")) or _clean_text(r.get("glacier")) or "Unnamed",
                    "type": _clean_text(r.get("lake_type")).capitalize() or "Unknown",
                    "lat": round(la, 4),
                    "lon": round(lo, 4),
                    "deaths": None if pd.isna(pd.to_numeric(r.get("fatalities"), errors="coerce")) else int(float(r["fatalities"])),
                }
            )
    unmatched_ext.sort(key=lambda x: (-(x["year"] or 0), x["lake"]))
    return {
        "icimod_nepal": len(ic_records),
        "lutzow_nepal": int(len(df)),
        "lutzow_with_coords": int(len(valid)),
        "matched": matched,
        "lutzow_only": int(len(valid) - matched),
        "unmatched_list": unmatched_ext[:25],
    }


def _load_canonical() -> tuple[gpd.GeoDataFrame, gpd.GeoDataFrame, gpd.GeoDataFrame, gpd.GeoDataFrame, pd.DataFrame, pd.DataFrame]:
    gl_path = OUT / "nepal_glacier_inventory.gpkg"
    lk_path = OUT / "nepal_glacial_lake_inventory.gpkg"
    ic_path = OUT / "icimod_hkh_glaciers_2020_nepal.gpkg"
    vts_path = OUT / "nepal_glacier_velocity_annual.parquet"
    lts_path = OUT / "nepal_lake_area_annual_himag.parquet"

    if not gl_path.exists():
        gl_path = BUILD / "step6_glaciers.gpkg"
    if not lk_path.exists():
        lk_path = BUILD / "step6_lakes.gpkg"
    if not ic_path.exists():
        ic_path = BUILD / "step6_icimod2020.gpkg"
    if not vts_path.exists():
        vts_path = BUILD / "step2_velocity_annual.parquet"
    if not lts_path.exists():
        lts_path = BUILD / "step4_lake_area_annual.parquet"

    gl = gpd.read_file(gl_path, layer="glaciers")
    provs = gpd.read_file(gl_path, layer="provinces")
    lk = gpd.read_file(lk_path, layer="lakes")
    ic = gpd.read_file(ic_path, layer="glaciers_2020")
    vts = pd.read_parquet(vts_path)
    lts = pd.read_parquet(lts_path)
    return gl, provs, lk, ic, vts, lts


def _compute_ghyp(gl_in_nepal: gpd.GeoDataFrame) -> list[dict[str, Any]]:
    r14 = RAW / "rgi14" / "RGI2000-v7.0-G-14_south_asia_west-hypsometry.csv"
    r15 = RAW / "rgi15" / "RGI2000-v7.0-G-15_south_asia_east-hypsometry.csv"
    if r14.exists() and r15.exists():
        hyps = [pd.read_csv(r14, low_memory=False), pd.read_csv(r15, low_memory=False)]
        h = pd.concat(hyps, ignore_index=True).set_index("rgi_id")
        bands = [c for c in h.columns if c != "area_km2"]
        H = h.reindex(gl_in_nepal.rgi_id)[bands].to_numpy(float) / 1000.0
        ba = np.nansum(H * gl_in_nepal.area_km2_glacier_total.to_numpy()[:, None], axis=0)
        bn = np.array([float(b) for b in bands])
        m = ba > 0.05
        return [{"z": int(z), "a": round(float(a), 2)} for z, a in zip(bn[m], ba[m])]
    # Preserve existing high-resolution RGI hypsometry when raw/ is absent
    existing = WEB / "summary.json"
    if existing.exists():
        old = json.loads(existing.read_text(encoding="utf-8"))
        if old.get("ghyp"):
            return old["ghyp"]
    # Fallback approximation from zmed_m
    b = np.arange(2450, 8550, 100)
    vals, _ = np.histogram(gl_in_nepal.zmed_m.dropna(), bins=b, weights=gl_in_nepal.loc[gl_in_nepal.zmed_m.notna(), "area_km2_within_nepal"])
    return [{"z": int(z), "a": round(float(a), 2)} for z, a in zip(b[:-1], vals) if a > 0.05]


def _build_atom_feed(payload: dict[str, Any]) -> str:
    ET.register_namespace("", "http://www.w3.org/2005/Atom")
    ns = "{http://www.w3.org/2005/Atom}"
    feed = ET.Element(f"{ns}feed")
    ET.SubElement(feed, f"{ns}id").text = "https://prazg.github.io/Nepal_Cryosphere_Inventory/data/feed.xml"
    ET.SubElement(feed, f"{ns}title").text = "Nepal Cryosphere Inventory — Updates & Releases"
    ET.SubElement(feed, f"{ns}subtitle").text = (
        "Glaciers, glacial lakes, annual ITS_LIVE velocities, ICIMOD 2020 ice reserves, and Nepal GLOF updates."
    )
    lself = ET.SubElement(feed, f"{ns}link")
    lself.set("href", "https://prazg.github.io/Nepal_Cryosphere_Inventory/data/feed.xml")
    lself.set("rel", "self")
    lalt = ET.SubElement(feed, f"{ns}link")
    lalt.set("href", "https://prazg.github.io/Nepal_Cryosphere_Inventory/")
    lalt.set("rel", "alternate")

    s = payload["summary"]
    up = payload.get("upstream") or {}
    updated_ts = up.get("checked_at_utc") or s["built_at_utc"]
    ET.SubElement(feed, f"{ns}updated").text = updated_ts
    author = ET.SubElement(feed, f"{ns}author")
    ET.SubElement(author, f"{ns}name").text = "Prajwal Ghimire"

    e1 = ET.SubElement(feed, f"{ns}entry")
    ET.SubElement(e1, f"{ns}id").text = f"tag:prazg.github.io,2026:nepal-cryosphere:build:{updated_ts[:10]}"
    ET.SubElement(e1, f"{ns}title").text = (
        f"Nepal Cryosphere Inventory ({s['glaciers']:,} glaciers · {s['lakes']:,} lakes · {s['icimod_volume_km3']} km³ ice)"
    )
    lnk = ET.SubElement(e1, f"{ns}link")
    lnk.set("href", "https://prazg.github.io/Nepal_Cryosphere_Inventory/")
    ET.SubElement(e1, f"{ns}updated").text = updated_ts
    ET.SubElement(e1, f"{ns}summary").text = (
        f"Latest build verified {updated_ts[:10]}: {s['glaciers']:,} glaciers ({s['glacier_km2']} km²), "
        f"{s['lakes']:,} glacial lakes ({s['lake_km2']} km²), {s['icimod_glaciers']:,} ICIMOD 2020 outlines "
        f"({s['icimod_volume_km3']} km³ modelled ice), and {s['glof_events']} georeferenced Nepal GLOFs."
    )

    zl = up.get("zenodo_lutzow_glof") or {}
    if zl.get("version"):
        e2 = ET.SubElement(feed, f"{ns}entry")
        ET.SubElement(e2, f"{ns}id").text = f"tag:prazg.github.io,2026:nepal-cryosphere:lutzow:v{zl['version']}"
        ET.SubElement(e2, f"{ns}title").text = (
            f"Nepal GLOF cross-inventory check against Global GLOF DB v{zl['version']}"
        )
        lnk2 = ET.SubElement(e2, f"{ns}link")
        lnk2.set("href", "https://prazg.github.io/Nepal_Cryosphere_Inventory/#updates")
        ET.SubElement(e2, f"{ns}updated").text = f"{zl.get('publication_date', updated_ts[:10])}T00:00:00Z"
        ET.SubElement(e2, f"{ns}summary").text = (
            f"Reconciled 58 Nepal HMAGLOFDB v4 events against Lützow et al. v{zl['version']} "
            f"({zl.get('n_nepal_rows', 0)} Nepal records)."
        )

    ET.indent(feed, space="  ")
    return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(feed, encoding="unicode") + "\n"


def build() -> dict[str, Any]:
    WEB.mkdir(parents=True, exist_ok=True)
    gl, provs, lk, ic, vts, lts = _load_canonical()

    # Normalise district names cleanly (fixes "Darchula District (Nepal)", "Western Rukum District")
    gl["district_clean"] = gl["district"].map(clean_district_name)
    lk["district_clean"] = lk["district"].map(clean_district_name)

    # Boolean normalisations (GeoPackage stores booleans as 0/1 ints)
    rep_in = gl["rep_point_in_nepal"].astype(bool)
    vok_b = gl["velocity_current_usable"].astype(bool)
    has_c20 = gl["has_contact_lake_2020"].astype(bool) if "has_contact_lake_2020" in gl.columns else gl["has_contact_lake_1999_geom"].astype(bool)
    has_c99 = gl["has_contact_lake_1999_geom"].astype(bool)
    nlk20 = gl["n_contact_lakes_2020"].fillna(0).astype(int) if "n_contact_lakes_2020" in gl.columns else gl["n_contact_lakes"].fillna(0).astype(int)
    nlk99 = gl["n_contact_lakes"].fillna(0).astype(int)

    lk_c20 = lk["ice_contact_2020"].astype(bool)
    lk_c99 = lk["ice_contact_1999"].astype(bool)
    lk_lost = lk["lost_ice_contact_since_1999"].astype(bool)
    lk_chg_ok = lk["change_usable"].astype(bool)

    # 1. Glaciers GeoJSON (4,679 features)
    g = gl.assign(
        g_km2=gl.area_km2_glacier_total.round(3),
        g_np=gl.area_km2_within_nepal.round(3),
        v=gl.v_mean_2016_2024.round(2),
        verr=gl.v_mean_2016_2024_err.round(2),
        snr=gl.snr_late.round(1),
        vok=vok_b.astype(int),
        lake=has_c20.astype(int),
        lake99=has_c99.astype(int),
        nlk=nlk20,
        nlk99=nlk99,
        glof=gl.glof_events_recorded.fillna(0).astype(int),
        zmin=gl.zmin_m.round(0),
        zmax=gl.zmax_m.round(0),
        slp=gl.slope_deg.round(1),
        lmax=gl.lmax_m.round(0),
        npl=rep_in.astype(int),
        nm=gl.glac_name.fillna(""),
        prov=gl.province.fillna(""),
        dist=gl.district_clean,
        yr=gl.src_year.fillna(0).astype(int),
    )
    s1 = _write_geojson(
        g,
        [
            "rgi_id", "nm", "g_km2", "g_np", "v", "verr", "snr", "vok",
            "lake", "lake99", "nlk", "nlk99", "glof", "zmin", "zmax", "slp",
            "lmax", "npl", "prov", "dist", "yr",
        ],
        GLACIER_TOL_M,
        WEB / "glaciers.geojson",
        4,
    )

    # 2. Lakes GeoJSON (1,429 features, full Step 6 2020 contact fields!)
    l = lk.assign(
        l_km2=lk.area_km2.round(4),
        z=lk.elev_m.round(0).astype(int),
        typ=lk.lake_type_himag2017.fillna("unmatched"),
        d=lk.dist_to_rgi1999_m.round(0),
        d20=lk.dist_to_ice2020_m.round(0),
        c20=lk_c20.astype(int),
        lost=lk_lost.astype(int),
        a16=lk.area_km2_2016_2017.round(4),
        a22=lk.area_km2_2022_2024.round(4),
        chg=lk.area_change_pct.round(1),
        cls=lk.change_class.fillna("not assessed"),
        glof=lk.glof_events_recorded.fillna(0).astype(int),
        prov=lk.province.fillna(""),
        dist_name=lk.district_clean,
        gnm=lk.nearest_glacier_name.fillna(""),
        rgi=lk.nearest_rgi_id.fillna(""),
        g20=lk.nearest_glims_2020.fillna(""),
    )
    s2 = _write_geojson(
        l,
        [
            "lake_id", "l_km2", "z", "typ", "d", "d20", "c20", "lost",
            "a16", "a22", "chg", "cls", "glof", "prov", "dist_name", "gnm", "rgi", "g20",
        ],
        LAKE_TOL_M,
        WEB / "lakes.geojson",
        5,
    )

    # 3. ICIMOD 2020 Glaciers GeoJSON (4,232 features — now rich & clickable!)
    ic_w = ic.assign(
        id=ic.GLIMS_ID.fillna(""),
        a=ic.Area_SqKm.round(3),
        thk=ic.Thickness.round(1),
        vol=ic.Reserve.round(4),
        bsn=ic.Basin.fillna(""),
        sbsn=ic.Sub_Basin.fillna(""),
        zmin=ic.Elv_min.round(0),
        zmax=ic.Elv_max.round(0),
        npl=ic.rep_point_in_nepal.astype(int),
    )
    s3 = _write_geojson(
        ic_w,
        ["id", "a", "thk", "vol", "bsn", "sbsn", "zmin", "zmax", "npl"],
        GLACIER_TOL_M,
        WEB / "icimod2020.geojson",
        4,
    )

    # 4. Nepal OSM Provinces GeoJSON (7 polygons — toggleable context overlay)
    p_w = provs.assign(name=provs["name"].fillna(""), name_ne=provs["name_ne"].fillna(""))
    s4 = _write_geojson(p_w, ["name", "name_ne"], PROV_TOL_M, WEB / "provinces.geojson", 4)

    # 5. Nepal GLOFs (points + 53 runout paths)
    glof_pts, glof_runouts, glof_records = build_glof_layers()
    (WEB / "glof.geojson").write_text(json.dumps(glof_pts, separators=(",", ":")), encoding="utf-8")
    (WEB / "glof_runouts.geojson").write_text(json.dumps(glof_runouts, separators=(",", ":")), encoding="utf-8")

    # 6. Per-glacier annual velocity sparklines (2013-2025 for usable glaciers)
    usable_ids = set(gl.loc[vok_b, "rgi_id"].astype(str))
    v_sub = vts[(vts["year"] >= 2013) & (vts["rgi_id"].astype(str).isin(usable_ids))].copy()
    v_sub["rgi_id"] = v_sub["rgi_id"].astype(str)
    vel_series: dict[str, list[list[Any]]] = {}
    for rid, grp in v_sub.sort_values("year").groupby("rgi_id", sort=False):
        vel_series[rid] = [
            [
                int(r.year),
                round(float(r.v_mean_m_yr), 2) if pd.notna(r.v_mean_m_yr) else None,
                round(float(r.v_error_m_yr), 2) if pd.notna(r.v_error_m_yr) else None,
                int(round(float(r.img_pairs))) if pd.notna(r.img_pairs) else 0,
            ]
            for r in grp.itertuples()
        ]
    (WEB / "vel_series.json").write_text(
        json.dumps({"years": [2013, int(vts.year.max())], "cols": ["y", "v", "e", "p"], "series": vel_series}, separators=(",", ":")),
        encoding="utf-8",
    )

    # 7. Per-lake Hi-MAG annual area sparklines (2008-2017, 983 lakes)
    lake_series: dict[str, list[list[Any]]] = {}
    for lid, grp in lts.sort_values("year").groupby("lake_id", sort=False):
        lake_series[str(lid)] = [
            [int(r.year), round(float(r.area_m2) / 1e6, 4)] for r in grp.itertuples()
        ]
    (WEB / "lake_series.json").write_text(
        json.dumps({"years": [int(lts.year.min()), int(lts.year.max())], "cols": ["y", "km2"], "series": lake_series}, separators=(",", ":")),
        encoding="utf-8",
    )

    # 8. Aggregations & charts
    s_gl = gl[rep_in]
    uu = gl[vok_b & rep_in]
    ic_in = ic[ic["rep_point_in_nepal"].astype(bool)]

    ghyp = _compute_ghyp(s_gl)
    bins_l = np.arange(2400, 6000, 100)
    lhyp = [
        {"z": int(z), "n": int(n_), "a": round(float(a_), 2)}
        for z, n_, a_ in zip(
            bins_l[:-1],
            np.histogram(lk.elev_m, bins=bins_l)[0],
            np.histogram(lk.elev_m, bins=bins_l, weights=lk.area_km2)[0],
        )
        if n_ > 0
    ]

    yr_df = (
        vts.groupby("year")
        .agg(pairs=("img_pairs", "median"), err=("v_error_m_yr", "median"), v=("v_mean_m_yr", "median"))
        .reset_index()
    )
    diag = [
        {"y": int(r.year), "p": round(float(r.pairs), 1), "e": round(float(r.err), 2), "v": round(float(r.v), 2)}
        for r in yr_df.itertuples()
    ]

    full_l = lts.groupby("lake_id").year.nunique()
    full_ids = set(full_l[full_l == full_l.max()].index)
    tt = lts[lts.lake_id.isin(full_ids)].groupby("year").area_m2.sum() / 1e6
    lann = [{"y": int(y), "a": round(float(a), 2)} for y, a in tt.items()]

    # 2020 ice-contact expansion gradient (canonical Step 6 finding: 46.4% -> 4.0%)
    u_lk = lk[lk_chg_ok]
    contact_2020 = []
    for lab, mm in [
        ("touching 2020 ice", u_lk.dist_to_ice2020_m <= 60),
        ("within 1 km", (u_lk.dist_to_ice2020_m > 60) & (u_lk.dist_to_ice2020_m <= 1000)),
        ("1\u20135 km", (u_lk.dist_to_ice2020_m > 1000) & (u_lk.dist_to_ice2020_m <= 5000)),
        ("beyond 5 km", u_lk.dist_to_ice2020_m > 5000),
    ]:
        d_sub = u_lk[mm]
        contact_2020.append(
            {"l": lab, "n": int(len(d_sub)), "e": round(100 * float((d_sub.change_class == "expanding").mean()), 1)}
        )

    contact_1999 = []
    for lab, mm in [
        ("touching 1999 ice", u_lk.dist_to_rgi1999_m <= 60),
        ("within 1 km", (u_lk.dist_to_rgi1999_m > 60) & (u_lk.dist_to_rgi1999_m <= 1000)),
        ("1\u20135 km", (u_lk.dist_to_rgi1999_m > 1000) & (u_lk.dist_to_rgi1999_m <= 5000)),
        ("beyond 5 km", u_lk.dist_to_rgi1999_m > 5000),
    ]:
        d_sub = u_lk[mm]
        contact_1999.append(
            {"l": lab, "n": int(len(d_sub)), "e": round(100 * float((d_sub.change_class == "expanding").mean()), 1)}
        )

    # Province & district breakdowns (using cleaned district names)
    pg = s_gl.groupby("province").agg(gn=("rgi_id", "size"), ga=("area_km2_within_nepal", "sum")).reset_index()
    pl = lk.groupby("province").agg(ln=("lake_id", "size"), la=("area_km2", "sum"), gf_=("glof_events_recorded", "sum")).reset_index()
    pv = pg.merge(pl, on="province", how="outer").fillna(0).sort_values("ga", ascending=False)
    prov = [
        {"p": r.province, "gn": int(r.gn), "ga": round(float(r.ga), 1), "ln": int(r.ln), "la": round(float(r.la), 2), "gf": int(r.gf_)}
        for r in pv.itertuples()
        if str(r.province).strip()
    ]

    dg = s_gl[s_gl.district_clean != ""].groupby("district_clean").agg(gn=("rgi_id", "size"), ga=("area_km2_within_nepal", "sum")).reset_index()
    dl = lk[lk.district_clean != ""].groupby("district_clean").agg(ln=("lake_id", "size"), la=("area_km2", "sum")).reset_index()
    dv = dg.merge(dl, on="district_clean", how="outer").fillna(0).sort_values("ga", ascending=False)
    dist = [
        {"d": r.district_clean, "gn": int(r.gn), "ga": round(float(r.ga), 1), "ln": int(r.ln), "la": round(float(r.la), 2)}
        for r in dv.head(24).itertuples()
    ]

    # ICIMOD 2020 river basin ice reserves (NEW!)
    bsn_df = (
        ic_in.groupby("Basin")
        .agg(n=("GLIMS_ID", "size"), area=("area_km2_within_nepal", "sum"), vol=("Reserve", "sum"), thk=("Thickness", "median"))
        .sort_values("vol", ascending=False)
        .reset_index()
    )
    basins = [
        {"b": str(r.Basin), "n": int(r.n), "a": round(float(r.area), 1), "vol": round(float(r.vol), 2), "thk": round(float(r.thk), 1)}
        for r in bsn_df.itertuples()
        if r.vol >= 0.01
    ]

    # Size-matched speed comparison (contact vs land-terminating)
    c_sp = gl[has_c99 & vok_b]
    n_sp = gl[(~has_c99) & vok_b]
    spd = []
    for lo, hi, lab in [(0.5, 1, "0.5\u20131"), (1, 5, "1\u20135"), (5, 50, "5\u201350")]:
        a_s = c_sp[(c_sp.area_km2_glacier_total >= lo) & (c_sp.area_km2_glacier_total < hi)]
        b_s = n_sp[(n_sp.area_km2_glacier_total >= lo) & (n_sp.area_km2_glacier_total < hi)]
        if len(a_s) >= 5:
            spd.append(
                {
                    "l": lab,
                    "ca": round(float(a_s.v_mean_2016_2024.median()), 2),
                    "cn": int(len(a_s)),
                    "na": round(float(b_s.v_mean_2016_2024.median()), 2),
                    "nn": int(len(b_s)),
                }
            )

    # Hi-MAG lake types breakdown
    lt_df = (
        lk.assign(t=lk.lake_type_himag2017.fillna("unmatched"))
        .groupby("t")
        .agg(n=("lake_id", "size"), a=("area_km2", "sum"), exp=("change_class", lambda x: int((x == "expanding").sum())))
        .sort_values("a", ascending=False)
        .reset_index()
    )
    l_types = [{"t": str(r.t), "n": int(r.n), "a": round(float(r.a), 2), "exp": int(r.exp)} for r in lt_df.itertuples()]

    # Compact scatters & top tables for glaciers.html, lakes.html, and index.html explorer
    g_scatter = [
        [
            round(float(r.area_km2_glacier_total), 3),
            round(float(r.v_mean_2016_2024), 2),
            1 if bool(r.glof_events_recorded > 0) else (2 if bool(r.has_contact_lake_2020) else 0),
            str(r.rgi_id),
            _clean_text(r.glac_name),
        ]
        for r in uu.itertuples()
        if pd.notna(r.v_mean_2016_2024) and r.v_mean_2016_2024 > 0
    ]

    l_scatter = [
        [
            round(float(r.area_km2_2016_2017), 4),
            round(float(r.area_change_pct), 1),
            1 if bool(r.ice_contact_2020) else 0,
            str(r.lake_id),
            _clean_text(r.nearest_glacier_name),
        ]
        for r in u_lk.itertuples()
        if pd.notna(r.area_km2_2016_2017) and pd.notna(r.area_change_pct) and r.area_km2_2016_2017 > 0
    ]

    top_glaciers = [
        {
            "id": str(r.rgi_id),
            "nm": _clean_text(r.glac_name) or "Unnamed",
            "a": round(float(r.area_km2_glacier_total), 2),
            "anp": round(float(r.area_km2_within_nepal), 2),
            "v": round(float(r.v_mean_2016_2024), 2) if pd.notna(r.v_mean_2016_2024) else None,
            "vok": bool(r.velocity_current_usable),
            "zmin": int(round(float(r.zmin_m))),
            "zmax": int(round(float(r.zmax_m))),
            "dist": r.district_clean,
            "prov": _clean_text(r.province),
            "c20": bool(r.has_contact_lake_2020),
            "glof": int(r.glof_events_recorded),
            "lat": round(float(r.cenlat), 4),
            "lon": round(float(r.cenlon), 4),
        }
        for r in s_gl.sort_values("area_km2_glacier_total", ascending=False).head(50).itertuples()
    ]

    top_lakes = [
        {
            "id": str(r.lake_id),
            "a": round(float(r.area_km2), 3),
            "z": int(round(float(r.elev_m))),
            "typ": _clean_text(r.lake_type_himag2017) or "unmatched",
            "chg": round(float(r.area_change_pct), 1) if pd.notna(r.area_change_pct) else None,
            "dkm2": round(float(r.area_change_km2), 4) if pd.notna(r.area_change_km2) else None,
            "cls": _clean_text(r.change_class) or "not assessed",
            "c20": bool(r.ice_contact_2020),
            "lost": bool(r.lost_ice_contact_since_1999),
            "dist": r.district_clean,
            "prov": _clean_text(r.province),
            "gnm": _clean_text(r.nearest_glacier_name),
            "glof": int(r.glof_events_recorded),
            "lat": round(float(r.Latitude), 4),
            "lon": round(float(r.Longitude), 4),
        }
        for r in lk.sort_values("area_km2", ascending=False).head(50).itertuples()
    ]

    expanding_lakes = [
        {
            "id": str(r.lake_id),
            "a": round(float(r.area_km2), 3),
            "z": int(round(float(r.elev_m))),
            "typ": _clean_text(r.lake_type_himag2017) or "unmatched",
            "chg": round(float(r.area_change_pct), 1),
            "dkm2": round(float(r.area_change_km2), 4),
            "c20": bool(r.ice_contact_2020),
            "dist": r.district_clean,
            "gnm": _clean_text(r.nearest_glacier_name),
            "lat": round(float(r.Latitude), 4),
            "lon": round(float(r.Longitude), 4),
        }
        for r in lk[lk.change_class == "expanding"].sort_values("area_change_km2", ascending=False).head(30).itertuples()
    ]

    # Headline summary metrics (strictly recomputed from canonical data!)
    inside99 = lk.dist_to_rgi1999_m == 0
    inside99_now_out = int((inside99 & (lk.dist_to_ice2020_m > 0)).sum())
    net_pct = round(100 * float(u_lk.area_change_km2.sum() / u_lk.area_km2_2016_2017.sum()), 1)

    upstream = json.loads((WEB / "upstream_status.json").read_text(encoding="utf-8")) if (WEB / "upstream_status.json").exists() else None
    literature = json.loads((WEB / "recent_literature.json").read_text(encoding="utf-8")) if (WEB / "recent_literature.json").exists() else None
    cross_glof = reconcile_nepal_glofs(glof_records, SOURCE / "lutzow_nepal_latest.csv")

    summary = dict(
        built_at_utc=dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        glaciers=int(len(s_gl)),
        glacier_km2=round(float(s_gl.area_km2_within_nepal.sum()), 1),
        glaciers_all=int(len(gl)),
        off_border_glaciers=int(len(gl) - len(s_gl)),
        glacier_km2_all=round(float(gl.area_km2_within_nepal.sum()), 1),
        transboundary=int(gl.is_transboundary.astype(bool).sum()),
        v_median=round(float(uu.v_mean_2016_2024.median()), 2),
        v_p90=round(float(uu.v_mean_2016_2024.quantile(0.9)), 2),
        v_max=round(float(uu.v_mean_2016_2024.max()), 1),
        v_usable=int(len(uu)),
        v_usable_km2=round(float(uu.area_km2_within_nepal.sum()), 0),
        zmin_median=int(round(float(s_gl.zmin_m.median()))),
        snr_early=round(float(gl.snr_early.median()), 2),
        snr_late=round(float(gl.snr_late.median()), 2),
        rgi_year_median=int(round(float(gl.src_year.median()))),
        velocity_last=int(vts.year.max()),
        lakes=int(len(lk)),
        lake_km2=round(float(lk.area_km2.sum()), 2),
        lake_z=int(round(float(lk.elev_m.median()))),
        lake_z_min=int(round(float(lk.elev_m.min()))),
        lake_z_max=int(round(float(lk.elev_m.max()))),
        lakes_inside_ice=int(inside99.sum()),
        lakes_inside_km2=round(float(lk.loc[inside99, "area_km2"].sum()), 2),
        lake_net_pct=net_pct,
        lakes_assessed=int(len(u_lk)),
        lakes_expanding=int((lk.change_class == "expanding").sum()),
        lakes_shrinking=int((lk.change_class == "shrinking").sum()),
        lakes_with_glof=int((lk.glof_events_recorded > 0).sum()),
        glaciers_lake_contact=int(has_c99.sum()),
        lake_ice_km2=round(float(gl.loc[has_c99, "area_km2_glacier_total"].sum()), 1),
        glaciers_lake_contact_2020=int(has_c20.sum()),
        lake_ice_2020_km2=round(float(gl.loc[has_c20, "area_km2_glacier_total"].sum()), 1),
        glof_events=int(len(glof_records)),
        glof_runouts=int(len(glof_runouts["features"])),
        glof_deaths=int(sum(r.get("deaths") or 0 for r in glof_records)),
        glacier_years=int(len(vts)),
        lake_years=int(len(lts)),
        lakes_typed=int(lk.lake_type_himag2017.notna().sum()),
        contact_1999=int(lk_c99.sum()),
        contact_2020=int(lk_c20.sum()),
        lost_contact=int(lk_lost.sum()),
        icimod_glaciers=int(len(ic_in)),
        icimod_glaciers_all=int(len(ic)),
        icimod_km2=round(float(ic_in.area_km2_within_nepal.sum()), 1),
        icimod_volume_km3=round(float(ic_in.Reserve.sum()), 1),
        inside99_now_outside=inside99_now_out,
    )

    payload = dict(
        summary=summary,
        ghyp=ghyp,
        lhyp=lhyp,
        diag=diag,
        lann=lann,
        contact=contact_2020,
        contact1999=contact_1999,
        prov=prov,
        dist=dist,
        basins=basins,
        spd=spd,
        l_types=l_types,
        top_glaciers=top_glaciers,
        top_lakes=top_lakes,
        expanding_lakes=expanding_lakes,
        glof_list=glof_records,
        g_scatter=g_scatter,
        l_scatter=l_scatter,
        cross_glof=cross_glof,
        upstream=upstream,
        literature=literature,
    )

    (WEB / "summary.json").write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    (WEB / "summary.js").write_text(
        "window.SUMMARY=" + json.dumps(payload, separators=(",", ":")) + ";\n", encoding="utf-8"
    )
    (WEB / "feed.xml").write_text(_build_atom_feed(payload), encoding="utf-8")

    print(
        f"  glaciers.geojson {s1/1e6:.2f} MB | lakes.geojson {s2/1e6:.2f} MB | "
        f"icimod2020.geojson {s3/1e6:.2f} MB | provinces.geojson {s4/1e3:.0f} KB | "
        f"glof.geojson {(WEB/'glof.geojson').stat().st_size/1e3:.0f} KB | "
        f"glof_runouts.geojson {(WEB/'glof_runouts.geojson').stat().st_size/1e3:.0f} KB | "
        f"vel_series.json {(WEB/'vel_series.json').stat().st_size/1e3:.0f} KB | "
        f"lake_series.json {(WEB/'lake_series.json').stat().st_size/1e3:.0f} KB | "
        f"summary.js {(WEB/'summary.js').stat().st_size/1e3:.0f} KB"
    )
    return payload


if __name__ == "__main__":
    build()
