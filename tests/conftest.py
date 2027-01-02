"""Imports the client before any test module, so it is bound to the real
aiohttp rather than a stand-in one of them puts in sys.modules."""

import hyxi_cloud_api.api  # noqa: F401  # pylint: disable=unused-import
