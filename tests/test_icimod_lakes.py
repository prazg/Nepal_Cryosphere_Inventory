import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import geopandas as gpd
import pyogrio
from shapely.geometry import MultiPolygon, Point, Polygon, box

from nepal_glaciers.icimod_lakes import DOI, LAYER, stage


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.source = self.root / "input.gpkg"
        self.output = self.root / "output.gpkg"
        self.lakes = gpd.GeoDataFrame(
            {"Lake_ID": ["GL084000E28000N", "GL084001E28001N"], "Basin": ["Gandaki", "Gandaki"],
             "Height": [4431, 4531]},
            geometry=[box(400000, 3100000, 400100, 3100100),
                      box(400120, 3100000, 400160, 3100100)], crs=32645,
        )

    def write(self, layer="polygons"):
        self.lakes.to_file(self.source, layer=layer, engine="pyogrio")

    def stage(self, **kwargs):
        return stage(self.source, self.output, **({"id_field": "Lake_ID", "expected_count": 2} | kwargs))

    def test_exact_gpkg_round_trip_and_metadata(self):
        self.write()
        receipt = self.stage()
        result = gpd.read_file(self.output, layer=LAYER)
        self.assertEqual(result.crs, self.lakes.crs)
        self.assertEqual(result.Lake_ID.tolist(), self.lakes.Lake_ID.tolist())
        self.assertTrue(result.geometry.geom_equals_exact(self.lakes.geometry, 0).all())
        self.assertEqual(receipt["source_doi"], DOI)
        self.assertEqual(pyogrio.read_info(self.output)["dataset_metadata"]["source_license"], "CC BY 4.0")

    def test_shapefile_sidecars_are_hashed_and_required(self):
        self.source = self.source.with_suffix(".shp")
        self.lakes.to_file(self.source, engine="pyogrio")
        rec = self.stage()
        hashes = json.loads(rec["source_sha256"])
        self.assertTrue({"input.shp", "input.shx", "input.dbf", "input.prj"} <= set(hashes))
        self.output.unlink()
        self.source.with_suffix(".prj").unlink()
        with self.assertRaisesRegex(ValueError, "sidecar"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_duplicate_ids_rejected_without_output(self):
        self.lakes["Lake_ID"] = ["duplicate", " duplicate "]
        self.write()
        with self.assertRaisesRegex(ValueError, "unique"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_bad_counts_and_absent_id_rejected(self):
        self.write()
        with self.assertRaisesRegex(ValueError, "Expected 3"):
            self.stage(expected_count=3)
        with self.assertRaisesRegex(ValueError, "Missing source lake ID"):
            self.stage(id_field="nonexistent")
        self.assertFalse(self.output.exists())

    def test_point_layer_rejected(self):
        self.lakes.geometry = [Point(0, 0), Point(1, 1)]
        self.write()
        with self.assertRaisesRegex(ValueError, "nonpolygon"):
            self.stage()

    def test_invalid_polygon_rejected(self):
        self.lakes.loc[0, "geometry"] = Polygon([(0, 0), (1, 1), (0, 1), (1, 0), (0, 0)])
        self.write()
        with self.assertRaisesRegex(ValueError, "invalid"):
            self.stage()

    def test_multilayer_needs_explicit_name(self):
        self.write()
        self.write("second")
        with self.assertRaisesRegex(ValueError, "More than one"):
            self.stage()
        self.assertEqual(self.stage(layer="polygons")["source_feature_count"], "2")

    def test_mixed_geometry_types_and_fid_are_preserved(self):
        self.lakes.loc[1, "geometry"] = MultiPolygon([self.lakes.geometry.iloc[1]])
        self.lakes["fid"] = [10, 20]
        self.lakes.to_file(self.source, engine="pyogrio", geometry_type="Unknown",
                           promote_to_multi=False, layer_options={"FID": "input_row_id"})
        self.stage()
        result = gpd.read_file(self.output, layer=LAYER)
        self.assertEqual(result.geom_type.tolist(), ["Polygon", "MultiPolygon"])
        self.assertEqual(result.fid.tolist(), [10, 20])

    def test_does_not_clobber_existing_output(self):
        self.write()
        self.output.write_bytes(b"keep")
        with self.assertRaises(FileExistsError):
            self.stage()
        self.assertEqual(self.output.read_bytes(), b"keep")


if __name__ == "__main__":
    unittest.main()
