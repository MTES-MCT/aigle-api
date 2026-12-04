from django.test import SimpleTestCase

from core.models.detection import Detection, DetectionSource
from core.services.detection_process import (
    VALUE_PRIORITY_MAP,
    extract_higest_priority_value,
)


class MergedDetectionSourceTests(SimpleTestCase):
    """merge_double_detections keeps the highest-priority source of the merged ones."""

    def _merged_source(self, *sources):
        return extract_higest_priority_value(
            [Detection(detection_source=source) for source in sources],
            "detection_source",
        )

    def test_every_source_has_a_priority(self):
        self.assertEqual(
            set(VALUE_PRIORITY_MAP["detection_source"]), set(DetectionSource)
        )

    def test_agent_sources_win_over_the_reference_data(self):
        self.assertEqual(
            self._merged_source(
                DetectionSource.BDTOPO, DetectionSource.INTERFACE_DRAWN
            ),
            DetectionSource.INTERFACE_DRAWN,
        )

    def test_reference_data_wins_over_the_analysis(self):
        for source in [DetectionSource.BDTOPO, DetectionSource.OPEN_STREET_MAP]:
            with self.subTest(source=source):
                self.assertEqual(
                    self._merged_source(DetectionSource.ANALYSIS, source), source
                )

    def test_bdtopo_wins_over_open_street_map(self):
        self.assertEqual(
            self._merged_source(
                DetectionSource.OPEN_STREET_MAP, DetectionSource.BDTOPO
            ),
            DetectionSource.BDTOPO,
        )
