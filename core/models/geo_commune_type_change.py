from django.db import models

from common.models.timestamped import TimestampedModelMixin
from core.models.geo_commune import GeoCommune


# Written by compute_detection_type_overlaps for every commune of the zone it runs on: the
# « fausses superpositions » of the EPCI and department lists add them up, a commune list
# computes its own on request. A re-run replaces it, hence no soft delete; `updated_at`
# dates the computation.
class GeoCommuneTypeChange(TimestampedModelMixin):
    commune = models.OneToOneField(
        GeoCommune, related_name="type_change", on_delete=models.CASCADE
    )
    # latest year the detection ran on over the commune, None without any
    year = models.IntegerField(null=True)
    # detections of that year in a zone à enjeux
    detections_count = models.IntegerField(default=0)
    # of which overlapping a detection of another object type of that year, one of the two
    # being prescribable (the « En zone à enjeux » column of the overlap report)
    type_changing_count = models.IntegerField(default=0)
