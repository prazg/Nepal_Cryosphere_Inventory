"""Stage the original ICIMOD 2015 transboundary lake polygons alongside the inventory."""

import argparse
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import geopandas as gpd
import pandas as pd
import pyogrio


LAYER = "icimod_lakes_2015"
DOI = "https://doi.org/10.26066/RDS.1971946"
CATALOG = "https://rds.icimod.org/metadata/777e6cb6-c2db-47ab-852c-48bd0f24a158"
CITATION = (
    "ICIMOD (2020). Glacial lakes in the Koshi, Gandaki, and Karnali river "
    "basins of Nepal, the Tibet Autonomous Region of China, and India."
)
DEFAULT_SOURCE_COUNT = 3624


def source_hashes(path):
    """Pin the shapefile geometry, attribute and projection files separately."""
    if path.suffix.lower() == ".shp":
        siblings = {
            p.suffix.lower(): p for p in path.parent.iterdir()
            if p.stem == path.stem and p.is_file()
        }
        needed = {".shp", ".shx", ".dbf", ".prj"}
        if not needed <= siblings.keys():
            missing = ", ".join(sorted(needed - siblings.keys()))
            raise ValueError(f"Shapefile is missing required sidecar(s): {missing}")
        files = [siblings[ext] for ext in sorted(needed | ({".cpg"} & siblings.keys()))]
    elif path.suffix.lower() == ".gpkg":
        files = [path]
    else:
        raise ValueError("Provide an extracted .shp or local .gpkg polygon layer")
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files}


def stage(source, output, *, id_field, layer=None, expected_count=DEFAULT_SOURCE_COUNT):
    """Copy one full polygon layer, validating exact row/ID coverage and shape."""
    source, output = Path(source), Path(output)
    if expected_count <= 0:
        raise ValueError("expected_count must be positive")
    if output.suffix.lower() != ".gpkg":
        raise ValueError("Output must end in .gpkg")
    if output.exists():
        raise FileExistsError(f"Refusing to overwrite {output}")
    hashes = source_hashes(source)
    if layer is None and len(pyogrio.list_layers(source)) != 1:
        raise ValueError("More than one source layer. Choose the inventory with --layer.")
    lakes = gpd.read_file(source, layer=layer, engine="pyogrio")
    if len(lakes) != expected_count:
        raise ValueError(f"Expected {expected_count} source features, got {len(lakes)}")
    if lakes.crs is None:
        raise ValueError("Source CRS is missing; it cannot be inferred safely.")
    if id_field not in lakes or id_field == lakes.geometry.name:
        raise ValueError(f"Missing source lake ID field {id_field!r}")
    ids = lakes[id_field].astype("string").str.strip()
    if ids.isna().any() or ids.eq("").any() or ids.duplicated().any():
        raise ValueError("Lake IDs must be nonblank and unique.")
    if (
        not lakes.geom_type.isin(["Polygon", "MultiPolygon"]).all()
        or lakes.is_empty.any()
        or not lakes.is_valid.all()
    ):
        raise ValueError("Source contains empty, invalid or nonpolygon geometries; no repair applied.")
    if source_hashes(source) != hashes:
        raise ValueError("Source files changed while reading.")
    if "fid" in {c.casefold() for c in lakes.columns}:
        fid = "gpkg_row_id"
        while fid.casefold() in {c.casefold() for c in lakes.columns}:
            fid += "_"
    else:
        fid = "fid"
    metadata = {
        "source_doi": DOI,
        "source_catalog": CATALOG,
        "source_license": "CC BY 4.0",
        "source_citation": CITATION,
        "source_sha256": json.dumps(hashes, sort_keys=True),
        "source_copy_scope": "native CRS and full input coverage; no clip, join, or hazard score",
        "source_id_field": id_field,
        "source_feature_count": str(len(lakes)),
    }

    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".icimod-lakes-", dir=output.parent) as folder:
        temp = Path(folder) / output.name
        lakes.to_file(
            temp, layer=LAYER, engine="pyogrio", driver="GPKG",
            layer_options={"FID": fid}, dataset_metadata=metadata,
            promote_to_multi=False,
            geometry_type="Unknown" if lakes.geom_type.nunique() > 1 else None,
        )
        reopened = gpd.read_file(temp, layer=LAYER, engine="pyogrio")
        if reopened.crs != lakes.crs or len(reopened) != len(lakes):
            raise ValueError("GeoPackage round-trip changed source CRS or row count.")
        pd.testing.assert_frame_equal(
            pd.DataFrame(reopened.drop(columns=reopened.geometry.name)),
            pd.DataFrame(lakes.drop(columns=lakes.geometry.name)),
            check_dtype=False,
        )
        if not reopened.geometry.to_wkb(byte_order=1).equals(lakes.geometry.to_wkb(byte_order=1)):
            raise ValueError("GeoPackage round-trip changed source geometry.")
        # Atomic publication on the same filesystem, refusing to overwrite a race.
        output.hardlink_to(temp)
    return metadata


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--id-field", required=True, help="exact lake ID field in the publisher's layer")
    parser.add_argument("--layer", help="name of the source layer, required if the input has several")
    parser.add_argument("--expected-count", type=int, default=DEFAULT_SOURCE_COUNT)
    args = parser.parse_args()
    try:
        receipt = stage(args.source, args.output, id_field=args.id_field, layer=args.layer,
                        expected_count=args.expected_count)
    except (ValueError, OSError, AssertionError) as exc:
        parser.exit(2, f"ICIMOD lake import stopped: {exc}\n")
    print(json.dumps(receipt, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
