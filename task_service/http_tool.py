"""Tool boundary: clients supply a relative resource, never a provider URL."""
import re
from typing import Any, Mapping

from .errors import InvalidParams
from .http_adapter import HTTPAdapter
from .tools import ToolResult


class HTTPTool:
    def __init__(self, adapter: HTTPAdapter):
        self.adapter = adapter

    def validate(self, params: Mapping[str, Any]) -> None:
        resource = params.get('resource')
        if (not isinstance(resource, str) or not 1 <= len(resource) <= 255
                or not re.fullmatch(r'[A-Za-z0-9_/-]+', resource)
                or resource.startswith('/') or '//' in resource):
            raise InvalidParams('Expected relative resource of 1–255 characters', 'params.resource')
        extra = set(params) - {'resource'}
        if extra:
            raise InvalidParams('Unexpected parameter', 'params.' + sorted(extra)[0])

    def execute(self, params: Mapping[str, Any]) -> ToolResult:
        self.validate(params)
        return self.adapter.get(params['resource'])
