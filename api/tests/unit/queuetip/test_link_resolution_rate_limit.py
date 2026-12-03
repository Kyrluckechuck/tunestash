"""A Deezer rate limit while resolving a pasted link is a retryable error.

Synthetic only: no live Deezer calls.
"""

from unittest.mock import patch

import pytest

from src.providers.deezer_pacer import DeezerQuotaExceeded
from src.queuetip.resolution.errors import ProviderUnavailableError, ResolutionError
from src.queuetip.resolution.links import resolve_link

QUOTA = {"error": {"type": "Exception", "message": "Quota limit exceeded", "code": 4}}


def test_rate_limited_deezer_link_reports_temporary_unavailability():
    with patch("src.queuetip.resolution.links.DeezerMetadataProvider") as provider_cls:
        provider_cls.return_value.get_track.side_effect = DeezerQuotaExceeded(QUOTA)
        with pytest.raises(ProviderUnavailableError) as error:
            resolve_link("https://www.deezer.com/track/12345")

    assert "temporarily unavailable" in str(error.value)
    assert "try again" in str(error.value)
    assert isinstance(error.value, ResolutionError)
