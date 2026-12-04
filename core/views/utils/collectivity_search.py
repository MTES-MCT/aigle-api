from django.db.models import Case, IntegerField, Q, Value, When
from django.db.models.functions import Length

from core.utils.string import normalize


def search_collectivities(queryset, value: str, code_field: str):
    """The `q` search of the geo list endpoints, on the name or the code. Comma-separated
    terms (a pasted list of INSEE codes) return the collectivities matching any of them,
    sorted by code."""
    # split first: normalize turns commas into spaces
    terms = [normalize(term) for term in value.split(",")]
    terms = [term for term in terms if term]
    if len(terms) > 1:
        q = Q()
        for term in terms:
            q |= Q(name_normalized__icontains=term) | Q(
                **{f"{code_field}__icontains": term}
            )
        return queryset.filter(q).order_by(code_field, "id").distinct()

    value_normalized = normalize(value)
    queryset = queryset.annotate(
        match_score=Case(
            When(name_normalized__iexact=value_normalized, then=Value(5)),
            When(**{f"{code_field}__iexact": value_normalized}, then=Value(4)),
            When(name_normalized__istartswith=value_normalized, then=Value(3)),
            When(name_normalized__icontains=value_normalized, then=Value(2)),
            When(**{f"{code_field}__icontains": value_normalized}, then=Value(1)),
            default=Value(0),
            output_field=IntegerField(),
        )
    )

    return (
        queryset.filter(
            Q(name_normalized__icontains=value_normalized)
            | Q(**{f"{code_field}__icontains": value_normalized})
        )
        .order_by("-match_score", Length("name"), "name", "id")
        .distinct()
    )
