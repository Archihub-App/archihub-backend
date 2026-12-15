"""What a provider's failure says, and that it survives being stored by Celery."""

from __future__ import annotations

import pickle

from archihub.api.aiservices import errors


def test_a_gateway_error_names_the_upstream_and_its_cause():
    error = errors.from_response(502, {"error": {
        "message": "Provider returned error",
        "code": 502,
        "metadata": {"provider_name": "Google", "raw": "model\n overloaded"},
    }})

    assert str(error) == "Provider returned error (Google: model overloaded)"
    assert error.reason is errors.Reason.UNAVAILABLE


def test_the_upstream_text_is_bounded():
    error = errors.from_response(502, {"error": {"message": "x", "metadata": {"raw": "a" * 5000}}})

    assert len(str(error)) < errors.UPSTREAM_DETAIL_LENGTH + 10


def test_an_error_without_usable_metadata_keeps_its_message():
    for metadata in (None, "text", {}, {"raw": None}):
        error = errors.from_response(502, {"error": {"message": "down", "metadata": metadata}})
        assert str(error) == "down"


def test_the_error_survives_pickling():
    error = errors.ProviderError(
        errors.Reason.UNAVAILABLE, "down", status_code=502, provider_code="502", retry_after=3.0
    )

    copy = pickle.loads(pickle.dumps(error))

    assert str(copy) == "down"
    assert copy.__dict__ == error.__dict__
