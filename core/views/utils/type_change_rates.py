from rest_framework.response import Response

from core.services.detection_type_overlap import DetectionTypeOverlapService


def stored_type_change_rates(queryset, commune_lookup: str) -> Response:
    """The « fausses superpositions » of the listed EPCIs or departments: the counts
    compute_detection_type_overlaps stored for their communes, added up. Only the
    prescribable detections in a zone à enjeux count."""
    collectivities = list(queryset.order_by().values_list("id", "uuid"))
    totals = DetectionTypeOverlapService.aggregate_type_changes(
        commune_lookup, [collectivity_id for collectivity_id, _ in collectivities]
    )
    return Response(
        {
            "collectivities": [
                {
                    "uuid": collectivity_uuid,
                    **totals.get(
                        collectivity_id,
                        {
                            "communes_count": 0,
                            "computed_communes_count": 0,
                            "first_year": None,
                            "last_year": None,
                            "detections_count": 0,
                            "type_changing_count": 0,
                            "computed_at": None,
                        },
                    ),
                }
                for collectivity_id, collectivity_uuid in collectivities
            ]
        }
    )
