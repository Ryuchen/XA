"""Platform control-plane APIs for independent H5 customization projects."""

from rest_framework.parsers import JSONParser
from rest_framework.response import Response

from . import h5_customization
from .platform_h5_contracts import PlatformH5ContractBase


class PlatformH5CustomizationQuoteView(PlatformH5ContractBase):
    parser_classes = [JSONParser]

    def post(self, request, store_slug):
        result, created = h5_customization.record_quote(request.auth, store_slug, request.data)
        return Response({'code': 0, 'data': result}, status=201 if created else 200)


class PlatformH5CustomizationProjectView(PlatformH5ContractBase):
    def get(self, request, store_slug, project_id):
        return Response({'code': 0, 'data': h5_customization.read_project(store_slug, project_id)})


class PlatformH5CustomizationActionView(PlatformH5ContractBase):
    parser_classes = [JSONParser]

    def post(self, request, store_slug, project_id, action):
        result, created = h5_customization.record_action(request.auth, store_slug, project_id, action, request.data)
        return Response({'code': 0, 'data': result}, status=201 if created else 200)
