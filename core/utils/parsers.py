from djangorestframework_camel_case.settings import api_settings
from djangorestframework_camel_case.util import underscoreize
from rest_framework.parsers import (
    DataAndFiles,
    FormParser,
    JSONParser,
    MultiPartParser,
)

# djangorestframework_camel_case's JSON and multipart parsers re-implement DRF's
# parse() and so skip its security checks (e.g. the charset allow-list of DRF 3.18.2,
# CVE-2026-114136). These only snake_case what DRF itself parsed.


def _underscoreize(data):
    return underscoreize(data, **api_settings.JSON_UNDERSCOREIZE)


class CamelCaseJSONParser(JSONParser):
    def parse(self, stream, media_type=None, parser_context=None):
        return _underscoreize(super().parse(stream, media_type, parser_context))


class CamelCaseFormParser(FormParser):
    def parse(self, stream, media_type=None, parser_context=None):
        return _underscoreize(super().parse(stream, media_type, parser_context))


class CamelCaseMultiPartParser(MultiPartParser):
    def parse(self, stream, media_type=None, parser_context=None):
        parsed = super().parse(stream, media_type, parser_context)
        return DataAndFiles(_underscoreize(parsed.data), _underscoreize(parsed.files))
