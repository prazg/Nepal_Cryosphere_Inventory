"""Regression and data-consistency tests for Nepal_Cryosphere_Inventory."""
from __future__ import annotations

import json
import pathlib
import xml.etree.ElementTree as ET

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
WEB = DOCS / "data"


def test_clean_district_name_strips_osm_suffixes():
    from nepal_glaciers import step5_web

    assert step5_web.clean_district_name("Darchula District (Nepal)") == "Darchula"
    assert step5_web.clean_district_name("Western Rukum District") == "Western Rukum"
    assert step5_web.clean_district_name("Solukhumbu") == "Solukhumbu"
    assert step5_web.clean_district_name(None) == ""


def test_glof_runout_physics_and_clean_strings():
    from nepal_glaciers import step5_web

    pts, runouts, records = step5_web.build_glof_layers()
    assert pts["type"] == "FeatureCollection"
    assert len(pts["features"]) == 58
    # Trailing whitespace from raw CSV ("Nare ", "Langmale ", "Mugu ", "Barun ") must be stripped
    for f in pts["features"]:
        p = f["properties"]
        assert p["nm"] == p["nm"].strip()
        assert p["basin"] == p["basin"].strip()
    assert runouts["type"] == "FeatureCollection"
    assert len(runouts["features"]) >= 50
    sample_r = runouts["features"][0]
    assert sample_r["geometry"]["type"] == "LineString"
    assert sample_r["properties"]["rkm"] >= 0
    assert len(records) == 58


def test_upstream_parsers_detect_icimod_and_zenodo_metadata():
    from nepal_glaciers import update_external

    html = (
        'dates:{creation:"2026-12-15T00:00:00",publication:"2022-10-19"},'
        "<p>We document 810 individual GLOFs across HMA.</p>"
    )
    rds = update_external.parse_icimod_rds_html(html)
    assert rds["reported_event_count"] == 810
    assert rds["creation_timestamp"] == "2026-12-15T00:00:00"

    oa_sample = {
        "meta": {"count": 2},
        "results": [
            {
                "title": "Rapid dynamics of the 2026 Lhende rock-ice avalanche flood, Langtang, Nepal",
                "publication_date": "2026-12-18",
                "type": "preprint",
                "doi": "https://doi.org/10.31223/x5example",
                "primary_location": {"source": {"display_name": "EarthArXiv"}},
                "authorships": [{"author": {"display_name": "A. Researcher"}}],
                "open_access": {"is_oa": True},
                "cited_by_count": 0,
            },
            {
                "title": "Spatiotemporal geomorphological dynamics of Nepalese river mining",
                "publication_date": "2026-12-22",
                "type": "article",
                "doi": "https://doi.org/10.1080/example",
                "primary_location": {"source": {"display_name": "GIScience"}},
                "authorships": [],
                "open_access": {"is_oa": False},
                "cited_by_count": 0,
            },
        ],
    }
    lit = update_external.normalize_openalex_works(oa_sample)
    # River mining paper is non-cryosphere and must be filtered out
    assert len(lit["works"]) == 1
    assert "Langtang" in lit["works"][0]["title"]


def test_step5_web_rebuilds_from_committed_data_without_build_dir():
    """step5_web.build() must work directly from data/ and preserve all Step 6 ICIMOD 2020 fields."""
    from nepal_glaciers import step5_web

    payload = step5_web.build()
    s = payload["summary"]

    # Headline scientific invariants
    assert s["glaciers"] == 4480
    assert s["glaciers_all"] == 4679
    assert s["off_border_glaciers"] == 199
    assert s["lakes"] == 1429
    assert s["contact_1999"] == 260
    assert s["contact_2020"] == 130
    assert s["lost_contact"] == 143
    assert s["glaciers_lake_contact_2020"] == 100
    assert s["icimod_glaciers"] == 3973
    assert s["icimod_volume_km3"] == pytest.approx(280.3, abs=0.2)
    assert s["glof_events"] == 58

    # Clean district names (no "District (Nepal)" suffix)
    dist_names = [d["d"] for d in payload["dist"]]
    assert "Darchula" in dist_names
    assert all("District" not in d for d in dist_names)

    # ICIMOD 2020 river basin reserves present
    basin_map = {b["b"]: b for b in payload["basins"]}
    assert basin_map["Gandaki"]["vol"] > 100
    assert basin_map["Koshi"]["vol"] > 90
    assert basin_map["Karnali"]["vol"] > 50

    # 2020 ice-contact expansion gradient is monotonic (46.4% -> 4.0%)
    assert payload["contact"][0]["l"] == "touching 2020 ice"
    assert payload["contact"][0]["e"] > 40.0
    assert payload["contact"][-1]["e"] < 10.0

    # All required web GeoJSON, sparkline series, and Atom feed exist and are valid
    lakes_gj = json.loads((WEB / "lakes.geojson").read_text(encoding="utf-8"))
    assert len(lakes_gj["features"]) == 1429
    assert "d20" in lakes_gj["features"][0]["properties"]
    assert "lost" in lakes_gj["features"][0]["properties"]

    ic_gj = json.loads((WEB / "icimod2020.geojson").read_text(encoding="utf-8"))
    assert len(ic_gj["features"]) == 4232
    assert "thk" in ic_gj["features"][0]["properties"]
    assert "vol" in ic_gj["features"][0]["properties"]

    prov_gj = json.loads((WEB / "provinces.geojson").read_text(encoding="utf-8"))
    assert len(prov_gj["features"]) == 7

    run_gj = json.loads((WEB / "glof_runouts.geojson").read_text(encoding="utf-8"))
    assert len(run_gj["features"]) >= 50

    vel_ts = json.loads((WEB / "vel_series.json").read_text(encoding="utf-8"))
    assert len(vel_ts["series"]) > 2000

    lake_ts = json.loads((WEB / "lake_series.json").read_text(encoding="utf-8"))
    assert len(lake_ts["series"]) > 900

    feed_root = ET.fromstring((WEB / "feed.xml").read_text(encoding="utf-8"))
    assert feed_root.tag.endswith("feed")


def test_html_pages_have_navigation_and_no_stale_1999_contact_drift():
    """All three pages link to each other and lakes.html reflects 2020 ice contact, not stale 1999."""
    idx = (DOCS / "index.html").read_text(encoding="utf-8")
    gl = (DOCS / "glaciers.html").read_text(encoding="utf-8")
    lk = (DOCS / "lakes.html").read_text(encoding="utf-8")

    assert "glaciers.html" in idx and "lakes.html" in idx
    assert "index.html" in gl and "lakes.html" in gl
    assert "index.html" in lk and "glaciers.html" in lk
    assert "the 190 whose centre falls outside" not in idx
    assert "touching 1999 ice" not in lk
    # Guard against HTML <b> inside SVG <text> (causes HTML5 foreign-content breakout)
    for page in (idx, gl, lk):
        assert '<text ' not in page or '><b>' not in page.split('<script>')[-1] or '<text' not in [
            line for line in page.splitlines() if '><b>' in line and '<text' in line
        ]
        assert not any('<text' in line and '<b>' in line for line in page.splitlines())
