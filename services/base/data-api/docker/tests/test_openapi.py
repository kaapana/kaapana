"""The published OpenAPI document stays valid for client generators."""

import re
from collections import defaultdict

from app.main import app


def test_no_two_path_templates_differ_only_in_parameter_names() -> None:
    # OpenAPI 3 treats such templates as the same path, which makes the document invalid.
    shapes = defaultdict(list)
    for path in app.openapi()["paths"]:
        shapes[re.sub(r"\{[^}]*\}", "{}", path)].append(path)
    assert [paths for paths in shapes.values() if len(paths) > 1] == []


def test_link_listing_documents_its_400() -> None:
    assert "400" in app.openapi()["paths"]["/v1/entities/{entity_id}/links"]["get"]["responses"]
