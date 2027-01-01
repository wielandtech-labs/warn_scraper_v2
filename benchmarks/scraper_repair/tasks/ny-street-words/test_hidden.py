from pathlib import Path

from warn_v2.scrapers.registry import get_scraper

RAW = (Path(__file__).parent / "source.csv").read_bytes()


def _cities(raw: bytes = RAW) -> dict[str, str]:
    return {r.employer: r.location_city or r.city for r in get_scraper("NY").parse(raw)}


def test_notices_are_filed_under_real_cities() -> None:
    assert _cities() == {
        "Coney Island Linen Supply": "Brooklyn",
        "Remsen Home Care": "Brooklyn",
        "Broad Street Staffing": "New York",
        "Murray Hill Imaging": "New York",
        "Stony Brook Marine": "St James",
        "Essjay Call Center": "Williamsville",
        "Park South Dining": "New York",
        "Sleepy Hollow Press": "Sleepy Hollow",
        "Jackson Heights Fitness": "Jackson Heights",
        "Midtown Textiles": "New York",
    }


def test_notice_ids_do_not_change() -> None:
    # The code says why: city is hashed into notice_id, so only the map's city moves.
    assert _cities()["Coney Island Linen Supply"] == "Brooklyn"
    rows = {r.employer: r.city for r in get_scraper("NY").parse(RAW)}
    assert rows["Coney Island Linen Supply"] == "Street Brooklyn"


def test_other_addresses_typed_the_same_way() -> None:
    # Not in the agent's copy.
    raw = RAW.replace(b"Street Brooklyn", b"Street Buffalo")
    assert raw != RAW
    assert _cities(raw)["Remsen Home Care"] == "Buffalo"
