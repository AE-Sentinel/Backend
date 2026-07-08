"""Serves Swagger UI and the OpenAPI spec from the API Gateway domain.

- ``swagger_html()`` returns a self-contained Swagger UI page (CDN assets) that
  loads the spec from the sibling ``/openapi.yaml`` route (same origin).
- ``openapi_yaml()`` returns the bundled OpenAPI YAML text.

The YAML at ``apidocs/openapi.yaml`` is a synced copy of the canonical contract
``docs/packages/contracts/openapi/ae-sentinel-rest.v1.yaml``.
"""
from __future__ import annotations

import os

_SPEC_PATH = os.path.join(os.path.dirname(__file__), "openapi.yaml")
_spec_cache: str | None = None

_SWAGGER_HTML = """<!doctype html>
<html lang="ko">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>AE-Sentinel REST API</title>
  <link rel="stylesheet" href="https://unpkg.com/swagger-ui-dist@5/swagger-ui.css" />
  <style>body{margin:0}</style>
</head>
<body>
  <div id="swagger"></div>
  <script src="https://unpkg.com/swagger-ui-dist@5/swagger-ui-bundle.js"></script>
  <script>
    window.ui = SwaggerUIBundle({
      url: "openapi.yaml",
      dom_id: "#swagger",
      deepLinking: true,
      presets: [SwaggerUIBundle.presets.apis],
      layout: "BaseLayout"
    });
  </script>
</body>
</html>"""


def swagger_html() -> str:
    return _SWAGGER_HTML


def openapi_yaml() -> str:
    global _spec_cache
    if _spec_cache is None:
        try:
            with open(_SPEC_PATH, "r", encoding="utf-8") as fh:
                _spec_cache = fh.read()
        except OSError:
            _spec_cache = "openapi: 3.0.3\ninfo:\n  title: spec unavailable\n  version: '0'\npaths: {}\n"
    return _spec_cache
