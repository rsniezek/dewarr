"""Lubimy Czytać provider payloads: real shapes observed on the snowlab instance."""

import httpx
import pytest

from app.adapters.contracts import AdapterError, FailureKind
from app.adapters.lubimyczytac import (
    LubimyCzytacClient,
    editions_from_payload,
    language_code,
)

# Trimmed from a live `GET /search?query=Wojna Lotosowa&author=Jay Kristoff`.
PROVIDER_PAYLOAD = {
    "matches": [
        {
            "title": "Bratobójca",
            "author": "Jay Kristoff",
            "publisher": "Uroboros",
            "publishedYear": "2016",
            "description": "Polski opis drugiego tomu.",
            "isbn": "9788383185392",
            "series": [{"series": "Wojna Lotosowa", "sequence": "2"}],
            "language": "pol",
            "type": "book",
            "similarity": 0.4571428571428572,
        },
        {
            "title": "Głosząca kres",
            "author": "Jay Kristoff",
            "isbn": "0",
            "series": [{"series": "Wojna Lotosowa", "sequence": "3"}],
            "language": "pol",
            "type": "audiobook",
            "similarity": 0.51,
        },
        {"author": "No title"},
    ]
}


def test_editions_parse_series_isbn_and_medium() -> None:
    editions = editions_from_payload(PROVIDER_PAYLOAD)

    assert [edition.title for edition in editions] == ["Bratobójca", "Głosząca kres"]
    first = editions[0]
    assert first.authors == ["Jay Kristoff"]
    assert (first.series, first.series_index) == ("Wojna Lotosowa", "2")
    assert first.isbn == "9788383185392"
    assert first.description == "Polski opis drugiego tomu."
    assert first.language_code == "pl"
    assert first.medium == "ebook"
    # The provider's "0" ISBN sentinel is not an identifier.
    assert editions[1].isbn is None
    assert editions[1].medium == "audio"
    assert first.similarity == pytest.approx(0.4571428571428572)


def test_medium_filter_keeps_only_the_requested_format() -> None:
    assert [item.title for item in editions_from_payload(PROVIDER_PAYLOAD, medium="audio")] == [
        "Głosząca kres"
    ]
    assert [item.title for item in editions_from_payload(PROVIDER_PAYLOAD, medium="ebook")] == [
        "Bratobójca"
    ]


def test_the_all_sentinel_never_filters_editions_out() -> None:
    # The source search passes medium="all"; treating it as a medium name made
    # every parsed edition disappear.
    assert [item.title for item in editions_from_payload(PROVIDER_PAYLOAD, medium="all")] == [
        "Bratobójca",
        "Głosząca kres",
    ]


def test_original_title_is_read_when_the_provider_exposes_it() -> None:
    payload = {
        "matches": [
            {
                "title": "Bratobójca",
                "author": "Jay Kristoff",
                "originalTitle": " Kinslayer ",
                "type": "book",
            }
        ]
    }
    edition = editions_from_payload(payload)[0]
    assert edition.original_title == "Kinslayer"


@pytest.mark.parametrize(
    ("value", "expected"),
    [("pol", "pl"), ("Polish", "pl"), ("polski", "pl"), ("eng", "en"), ("", None)],
)
def test_language_codes(value, expected) -> None:
    assert language_code(value) == expected


def test_an_error_payload_is_not_treated_as_no_results() -> None:
    with pytest.raises(AdapterError) as error:
        editions_from_payload({"error": "Internal server error"})
    assert error.value.kind == FailureKind.PARSER


async def test_client_queries_the_provider_search_endpoint() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.url.path == "/search"
        assert request.url.params["query"] == "Kinslayer"
        assert request.url.params["author"] == "Jay Kristoff"
        # The provider only checks that the header is present.
        assert request.headers["authorization"]
        return httpx.Response(200, json=PROVIDER_PAYLOAD)

    client = LubimyCzytacClient(
        "http://127.0.0.1:3011", "token", transport=httpx.MockTransport(handler)
    )
    async with client:
        editions = await client.search(title="Kinslayer", author="Jay Kristoff")

    assert len(seen) == 1
    assert [edition.title for edition in editions] == ["Bratobójca", "Głosząca kres"]
