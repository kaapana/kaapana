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


def test_entities_carry_no_links() -> None:
    # Links are paged through /entities/{id}/links; embedded, every read cost all of an entity's links.
    schemas = app.openapi()["components"]["schemas"]
    entity_schemas = [schema for name, schema in schemas.items() if name.split("-")[0] == "DataEntity"]
    assert entity_schemas
    for schema in entity_schemas:
        assert not {"outgoing_links", "incoming_links"} & schema["properties"].keys()
