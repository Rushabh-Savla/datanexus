"""Previously inferred labels must survive the collection-to-pool handoff."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.handoff.auto_annotate import _build_taxonomy_entries, _extract_source_annotations
from app.handoff.progress import get_preparation_progress, publish_preparation_progress


class CachedAnnotationTests(unittest.TestCase):
    def extract(self, source="kaggle", *, shapes=None, width=64, task="OBJECT_DETECTION", flags=None):
        payload = {
            "imageWidth": width, "imageHeight": 64, "flags": flags or {},
            "shapes": shapes if shapes is not None else [{
                "label": "Dog", "shape_type": "rectangle", "points": [[4, 8], [28, 42]], "flags": {},
            }],
        }
        with tempfile.TemporaryDirectory() as directory:
            label = Path(directory) / "image.json"
            label.write_text(json.dumps(payload))
            return _extract_source_annotations(
                SimpleNamespace(source_type=source, annotation_format="coco_json"),
                label, 64, 64, task,
                ("SEGMENTATION", "INSTANCE_SEGMENTATION", "SEMANTIC_SEGMENTATION"),
                _build_taxonomy_entries(None, ["Dog"]),
            )

    def test_reuses_single_pass_sidecars_for_collected_sources(self):
        for source in ("kaggle", "roboflow", "youtube", "nas_share"):
            with self.subTest(source=source):
                _, shapes, _, used_source = self.extract(source)
                self.assertTrue(used_source)
                self.assertEqual(shapes[0]["label"], "Dog")
                self.assertEqual(shapes[0]["points"], [[4, 8], [28, 42]])

    def test_invalid_sidecars_are_not_reused(self):
        cases = [
            {"width": 128},
            {"shapes": [{"label": "Cat", "shape_type": "rectangle", "points": [[4, 8], [28, 42]]}]},
            {"shapes": [{"label": "Dog", "shape_type": "rectangle", "points": [[4, 8], [128, 42]]}]},
            {"shapes": [{"label": "Dog", "shape_type": "polygon", "points": [[4, 8], [28, 42], [40, 12]]}]},
        ]
        for case in cases:
            with self.subTest(case=case):
                self.assertFalse(self.extract(**case)[-1])

    def test_empty_collected_sidecar_still_requires_inference(self):
        self.assertFalse(self.extract(shapes=[])[-1])
        self.assertTrue(self.extract("nas_share", shapes=[])[-1])

    def test_classification_and_segmentation_sidecars_are_reused(self):
        self.assertTrue(self.extract(shapes=[], task="CLASSIFICATION", flags={"Dog": True})[-1])
        shape = {"label": "Dog", "shape_type": "polygon", "points": [[4, 8], [28, 42], [40, 12]]}
        self.assertTrue(self.extract(shapes=[shape], task="INSTANCE_SEGMENTATION")[-1])


class PreparationProgressTests(unittest.TestCase):
    @patch("app.handoff.progress.get_redis")
    def test_preparation_progress_is_separate_and_expires(self, get_redis):
        publish_preparation_progress(12, "run-id", 10, 4000, "PREPARING")
        args, kwargs = get_redis.return_value.set.call_args
        self.assertEqual(args[0], "dataset:12:preparation")
        snapshot = json.loads(args[1])
        self.assertEqual(snapshot["processed"], 10)
        self.assertEqual(snapshot["total"], 4000)
        self.assertEqual(snapshot["status"], "PREPARING")
        self.assertGreater(kwargs["ex"], 0)
        get_redis.return_value.get.return_value = args[1]
        self.assertEqual(get_preparation_progress(12), snapshot)

    @patch("app.handoff.progress.get_redis", side_effect=ConnectionError("offline"))
    def test_progress_outage_does_not_block_preparation(self, get_redis):
        publish_preparation_progress(12, "run-id", 10, 4000, "PREPARING")
        self.assertIsNone(get_preparation_progress(12))


if __name__ == "__main__":
    unittest.main()
