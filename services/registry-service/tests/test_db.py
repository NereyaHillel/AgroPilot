"""Tests for repository.py that call it directly, without HTTP."""

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from support import UNKNOWN_ID, plot_payload

import repository
from errors import ConflictProblem, ValidationProblem

PLOT_FIELDS = sorted(plot_payload())


@pytest.fixture
def catalogues(session):
    """The crops, soils and emitters that plots refer to; repository.py cannot create them."""
    for statement in (
        "INSERT INTO crops (id, name) VALUES ('tomato', 'Tomato'), ('basil', 'basil'), ('corn', 'Corn')",
        "INSERT INTO soils (id, name, available_water_mm_per_m) VALUES "
        "('loam', 'Loam', 175), ('clay', 'clay', 200), ('sand', 'Sand', 83)",
        "INSERT INTO emitters (id, name, flow_lph) VALUES "
        "('dripnet-pc-1.0', 'DripNet PC', 1.0), ('a', 'aqua', 1.6), ('z', 'Zed', 2.0)",
    ):
        session.execute(text(statement))


def add_farm(session, farm_id="farm-1", name="North"):
    farm = {"id": farm_id, "name": name}
    repository.insert_farm(session, farm)
    return farm


def add_plot(session, plot_id="plot-1", farm_id="farm-1", **overrides):
    plot = {"id": plot_id, **plot_payload(farm_id=farm_id, **overrides)}
    repository.insert_plot(session, plot)
    return plot


def names(rows):
    return [row["name"] for row in rows]


# Farms


def test_empty_database_has_no_rows(session):
    assert repository.list_farms(session) == []
    assert repository.list_plots(session, None) == []
    assert repository.list_crops(session) == []
    assert repository.list_soils(session) == []
    assert repository.list_emitters(session) == []


def test_farm_round_trip(session):
    farm = add_farm(session)

    assert repository.get_farm(session, "farm-1") == farm
    assert repository.get_farm(session, UNKNOWN_ID) is None


def test_update_farm_changes_only_that_farm(session):
    add_farm(session)
    other = add_farm(session, "farm-2", "South")

    repository.update_farm(session, "farm-1", {"name": "Renamed"})

    assert repository.get_farm(session, "farm-1") == {"id": "farm-1", "name": "Renamed"}
    assert repository.get_farm(session, "farm-2") == other


def test_update_farm_without_changes_keeps_the_row(session):
    farm = add_farm(session)

    repository.update_farm(session, "farm-1", {})

    assert repository.get_farm(session, "farm-1") == farm


def test_update_farm_rejects_unknown_columns(session):
    farm = add_farm(session)

    with pytest.raises(ValueError, match="unexpected columns for farms"):
        repository.update_farm(session, "farm-1", {"name": "New", "id": "farm-9"})

    assert repository.get_farm(session, "farm-1") == farm


def test_delete_farm_removes_only_that_farm(session):
    add_farm(session)
    other = add_farm(session, "farm-2", "South")

    repository.delete_farm(session, "farm-1")

    assert repository.list_farms(session) == [other]


def test_farms_are_listed_uppercase_first_then_by_id(session):
    for farm_id, name in [("4", "banana"), ("3", "apple"), ("2", "Zebra"), ("1", "Apple"), ("0", "apple")]:
        add_farm(session, farm_id, name)

    listed = [(farm["name"], farm["id"]) for farm in repository.list_farms(session)]

    assert listed == [("Apple", "1"), ("Zebra", "2"), ("apple", "0"), ("apple", "3"), ("banana", "4")]


def test_duplicate_farm_id_raises_integrity_error(session):
    farm = add_farm(session)

    with pytest.raises(IntegrityError):
        add_farm(session, name="Other")

    assert repository.list_farms(session) == [farm]


@pytest.mark.parametrize(
    "write",
    [
        lambda session: add_farm(session, "farm-2", None),
        lambda session: repository.update_farm(session, "farm-1", {"name": None}),
    ],
    ids=["insert", "update"],
)
def test_farm_without_a_name_raises_integrity_error(session, write):
    farm = add_farm(session)

    with pytest.raises(IntegrityError):
        write(session)

    assert repository.list_farms(session) == [farm]


# Plots


def test_plot_round_trip(session, catalogues):
    add_farm(session)
    plot = add_plot(session, area_m2=1234.5678901234567)

    assert repository.get_plot(session, "plot-1") == plot
    assert repository.get_plot(session, UNKNOWN_ID) is None


def test_update_plot_changes_only_the_given_fields_of_that_plot(session, catalogues):
    add_farm(session)
    plot = add_plot(session)
    other = add_plot(session, "plot-2", name="Other")

    repository.update_plot(session, "plot-1", {"name": "Renamed", "crop_id": "corn"})

    assert repository.get_plot(session, "plot-1") == {**plot, "name": "Renamed", "crop_id": "corn"}
    assert repository.get_plot(session, "plot-2") == other


def test_every_plot_field_can_be_updated(session, catalogues):
    add_farm(session)
    add_farm(session, "farm-2", "South")
    add_plot(session)
    changes = {
        "farm_id": "farm-2",
        "name": "New",
        "area_m2": 1.5,
        "crop_id": "basil",
        "planting_date": "2027-01-02",
        "soil_id": "sand",
        "row_spacing_m": 2.5,
        "emitter_spacing_m": 0.7,
        "emitter_id": "z",
        "lat": -10.5,
        "lon": -20.5,
    }
    assert sorted(changes) == PLOT_FIELDS

    repository.update_plot(session, "plot-1", changes)

    assert repository.get_plot(session, "plot-1") == {"id": "plot-1", **changes}


def test_delete_plot_removes_only_that_plot_and_its_photo(session, catalogues):
    add_farm(session)
    add_plot(session)
    other = add_plot(session, "plot-2", name="Other")
    for plot_id in ("plot-1", "plot-2"):
        repository.upsert_plot_photo(session, plot_id, f"{plot_id}/photo", "image/png")

    repository.delete_plot(session, "plot-1")

    assert repository.list_plots(session, None) == [other]
    assert repository.get_plot_photo(session, "plot-1") is None
    assert repository.get_plot_photo(session, "plot-2") is not None


def test_plots_are_filtered_by_farm_and_listed_uppercase_first(session, catalogues):
    add_farm(session)
    add_farm(session, "farm-2", "South")
    for plot_id, farm_id, name in [
        ("1", "farm-1", "block b"),
        ("2", "farm-1", "Block C"),
        ("3", "farm-1", "Block A"),
        ("4", "farm-2", "block a"),
        ("5", "farm-2", "Annex"),
    ]:
        add_plot(session, plot_id, farm_id, name=name)

    assert names(repository.list_plots(session, "farm-1")) == ["Block A", "Block C", "block b"]
    assert names(repository.list_plots(session, "farm-2")) == ["Annex", "block a"]
    assert repository.list_plots(session, UNKNOWN_ID) == []
    assert names(repository.list_plots(session, None)) == [
        "Annex", "Block A", "Block C", "block a", "block b"
    ]


def test_plot_count_and_total_area_cover_only_that_farm(session, catalogues):
    add_farm(session)
    add_farm(session, "farm-2", "South")
    add_farm(session, "farm-3", "Empty")
    add_plot(session, "1", area_m2=100.5, name="A")
    add_plot(session, "2", area_m2=200, name="B")
    add_plot(session, "3", "farm-2", area_m2=7)

    assert repository.count_plots(session, "farm-1") == 2
    assert repository.total_plot_area(session, "farm-1") == 300.5
    assert repository.count_plots(session, "farm-3") == 0
    assert repository.total_plot_area(session, "farm-3") == 0


def test_plot_name_taken_is_case_sensitive_and_scoped_to_the_farm(session, catalogues):
    add_farm(session)
    add_farm(session, "farm-2", "South")
    add_plot(session, name="Block A")

    assert repository.plot_name_taken(session, "farm-1", "Block A", None) is True
    assert repository.plot_name_taken(session, "farm-1", "block a", None) is False
    assert repository.plot_name_taken(session, "farm-2", "Block A", None) is False
    # A plot does not conflict with its own name.
    assert repository.plot_name_taken(session, "farm-1", "Block A", "plot-1") is False
    assert repository.plot_name_taken(session, "farm-1", "Block A", "plot-2") is True


# Constraints. The repository turns the IntegrityError of a duplicate name or an unknown
# reference into the API's own exception, and lets any other IntegrityError through.


def test_duplicate_plot_name_on_a_farm_is_a_conflict(session, catalogues):
    add_farm(session)
    plot = add_plot(session, name="Block A")

    with pytest.raises(ConflictProblem) as raised:
        add_plot(session, "plot-2", name="Block A")

    assert isinstance(raised.value.__cause__, IntegrityError)
    assert repository.list_plots(session, None) == [plot]


def test_renaming_a_plot_to_a_taken_name_is_a_conflict(session, catalogues):
    add_farm(session)
    add_plot(session, name="Block A")
    plot = add_plot(session, "plot-2", name="Block B")

    with pytest.raises(ConflictProblem) as raised:
        repository.update_plot(session, "plot-2", {"name": "Block A"})

    assert isinstance(raised.value.__cause__, IntegrityError)
    assert repository.get_plot(session, "plot-2") == plot


def test_same_plot_name_is_allowed_in_another_case_or_on_another_farm(session, catalogues):
    add_farm(session)
    add_farm(session, "farm-2", "South")

    add_plot(session, "1", name="Block A")
    add_plot(session, "2", name="block a")
    add_plot(session, "3", "farm-2", name="Block A")

    assert len(repository.list_plots(session, None)) == 3


@pytest.mark.parametrize("field", ["farm_id", "crop_id", "soil_id", "emitter_id"])
def test_unknown_reference_is_a_validation_problem(session, catalogues, field):
    add_farm(session)
    plot = add_plot(session)

    with pytest.raises(ValidationProblem) as on_insert:
        repository.insert_plot(session, {**plot, "id": "plot-2", "name": "New", field: UNKNOWN_ID})
    with pytest.raises(ValidationProblem) as on_update:
        repository.update_plot(session, "plot-1", {field: UNKNOWN_ID})

    assert isinstance(on_insert.value.__cause__, IntegrityError)
    assert isinstance(on_update.value.__cause__, IntegrityError)
    assert repository.list_plots(session, None) == [plot]


@pytest.mark.parametrize("field", PLOT_FIELDS)
def test_missing_plot_field_raises_integrity_error(session, catalogues, field):
    add_farm(session)
    plot = add_plot(session)

    with pytest.raises(IntegrityError):
        repository.insert_plot(session, {**plot, "id": "plot-2", "name": "New", field: None})
    with pytest.raises(IntegrityError):
        repository.update_plot(session, "plot-1", {field: None})

    assert repository.list_plots(session, None) == [plot]


def test_deleting_a_farm_with_plots_is_a_conflict(session, catalogues):
    farm = add_farm(session)
    add_plot(session)

    with pytest.raises(ConflictProblem) as raised:
        repository.delete_farm(session, "farm-1")

    assert isinstance(raised.value.__cause__, IntegrityError)
    assert repository.get_farm(session, "farm-1") == farm


def test_other_integrity_errors_on_farm_delete_are_reraised(session, catalogues, monkeypatch):
    # The schema has no other constraint a farm delete can break, so misclassify the real error.
    monkeypatch.setattr(repository, "is_foreign_key_violation", lambda exc: False)
    add_farm(session)
    add_plot(session)

    with pytest.raises(IntegrityError):
        repository.delete_farm(session, "farm-1")


# Plot photos


def test_plot_photo_round_trip_and_replacement(session, catalogues):
    add_farm(session)
    add_plot(session)
    assert repository.get_plot_photo(session, "plot-1") is None

    repository.upsert_plot_photo(session, "plot-1", "old", "image/png")
    assert repository.get_plot_photo(session, "plot-1") == {"key": "old", "content_type": "image/png"}

    repository.upsert_plot_photo(session, "plot-1", "new", "image/jpeg")
    assert repository.get_plot_photo(session, "plot-1") == {"key": "new", "content_type": "image/jpeg"}


@pytest.mark.parametrize(
    "photo",
    [(UNKNOWN_ID, "key", "image/png"), ("plot-1", None, "image/png"), ("plot-1", "key", None)],
    ids=["unknown plot", "no key", "no content type"],
)
def test_invalid_plot_photo_raises_integrity_error(session, catalogues, photo):
    add_farm(session)
    add_plot(session)

    with pytest.raises(IntegrityError):
        repository.upsert_plot_photo(session, *photo)

    assert repository.get_plot_photo(session, "plot-1") is None


# Catalogues


def test_catalogues_are_listed_uppercase_first(session, catalogues):
    assert names(repository.list_crops(session)) == ["Corn", "Tomato", "basil"]
    assert names(repository.list_soils(session)) == ["Loam", "Sand", "clay"]
    assert names(repository.list_emitters(session)) == ["DripNet PC", "Zed", "aqua"]


@pytest.mark.parametrize(
    ("get", "expected"),
    [
        (repository.get_crop, {"id": "tomato", "name": "Tomato"}),
        (repository.get_soil, {"id": "loam", "name": "Loam", "available_water_mm_per_m": 175}),
        (repository.get_emitter, {"id": "dripnet-pc-1.0", "name": "DripNet PC", "flow_lph": 1.0}),
    ],
    ids=["crop", "soil", "emitter"],
)
def test_catalogue_entry_lookup(session, catalogues, get, expected):
    assert get(session, expected["id"]) == expected
    assert get(session, "unknown") is None
    # Postgres rejects NUL in a parameter; the repository must answer without asking it.
    assert get(session, f"{expected['id']}\x00") is None
