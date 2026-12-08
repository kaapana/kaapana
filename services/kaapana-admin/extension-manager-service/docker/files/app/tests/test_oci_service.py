import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from v1.services.oci.exceptions import InvalidManifestException
from v1.services.oci.service import ociService

MOCK_MANIFEST = json.loads(
    (Path(__file__).resolve().parents[1] / "v1" / "mock_data" / "extension-v1" / "extension_manifest.json").read_text()
)
INVALID_MANIFEST = {**MOCK_MANIFEST, "contents": [{**MOCK_MANIFEST["contents"][0], "name": ".."}]}


@pytest.fixture(name="oci")
def oci_fixture() -> ociService:
    manifests = {"valid": MOCK_MANIFEST, "invalid": INVALID_MANIFEST}
    oci = object.__new__(ociService)
    oci.repository_url = "https://registry.test/extensions"
    oci.extension_lib = AsyncMock()
    oci.extension_lib.list_tags.return_value = list(manifests)
    oci.extension_lib.get_extension.side_effect = lambda tag: manifests[tag]
    return oci


async def test_the_listing_leaves_out_an_extension_with_an_invalid_manifest(oci: ociService):
    assert list(await oci.get_extension_manifests()) == ["valid"]


async def test_an_invalid_manifest_raises_invalid_manifest_exception(oci: ociService):
    with pytest.raises(InvalidManifestException, match="contents.0.name"):
        await oci.get_extension_manifest("invalid")
