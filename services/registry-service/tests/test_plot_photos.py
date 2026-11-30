"""Plot photos against moto's fake S3: no AWS account, no network.

conftest's _no_real_aws strips every AWS credential and config file first, so a test that
slips outside moto fails with NoCredentialsError instead of reaching a real bucket.
"""

from pathlib import Path

import boto3
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, NoCredentialsError
from fastapi.testclient import TestClient
from moto import mock_aws
from support import FARM_DEMO, FARM_EAST, PLOT_EAST, PLOT_NORTH, UNKNOWN_ID, database_from, database_from_url
from test_errors import assert_problem

import config
import repository
from db import connect_url, get_db
from main import app

BUCKET = "test-bucket"
REGION = "eu-north-1"
NORTH_KEY = f"{FARM_DEMO}/{PLOT_NORTH}/photo"
JPEG = b"\xff\xd8\xff\xe0 fake jpeg bytes"
PNG = b"\x89PNG\r\n\x1a\n fake png bytes"
MAX_BYTES = 5 * 1024 * 1024
DEAD = "http://127.0.0.1:9"  # nothing listens here: connection refused, locally


class ClientSpy:
    """Wraps the real boto3.client: records the arguments of every client the app creates."""

    def __init__(self, real) -> None:
        self._real = real
        self.kwargs: list[dict] = []
        self.before_put = None

    def __call__(self, service: str, **kwargs):
        assert service == "s3"
        self.kwargs.append(kwargs)
        client = self._real(service, **kwargs)
        if self.before_put:
            client.meta.events.register("before-call.s3.PutObject", lambda **_: self.before_put())
        return client


class FakeBucket:
    def __init__(self, client, spy: ClientSpy) -> None:
        self.client = client  # our own client, not seen by the spy
        self.spy = spy

    def objects(self) -> dict[str, tuple[bytes, str]]:
        """Every object in the fake bucket: key -> (bytes, content type)."""
        found = {}
        for item in self.client.list_objects_v2(Bucket=BUCKET).get("Contents", []):
            got = self.client.get_object(Bucket=BUCKET, Key=item["Key"])
            found[item["Key"]] = (got["Body"].read(), got["ContentType"])
        return found

    def delete(self) -> None:
        for key in self.objects():
            self.client.delete_object(Bucket=BUCKET, Key=key)
        self.client.delete_bucket(Bucket=BUCKET)


def create_bucket(name: str):
    client = boto3.client("s3", region_name=REGION)
    client.create_bucket(Bucket=name, CreateBucketConfiguration={"LocationConstraint": REGION})
    return client


def use_bucket(monkeypatch: pytest.MonkeyPatch) -> None:
    # TestClient is not entered as a context manager, so lifespan never sets these.
    monkeypatch.setattr(app.state, "s3_bucket", BUCKET, raising=False)
    monkeypatch.setattr(app.state, "aws_region", REGION, raising=False)


@pytest.fixture
def s3(monkeypatch: pytest.MonkeyPatch):
    # Active for the whole test: the app creates its client per request, inside the mock.
    with mock_aws():
        bucket = FakeBucket(create_bucket(BUCKET), ClientSpy(boto3.client))
        monkeypatch.setattr(boto3, "client", bucket.spy)
        use_bucket(monkeypatch)
        yield bucket


@pytest.fixture(params=["unreachable", "no-credentials"])
def broken_s3(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    """No moto: real boto3 against S3 that is down, or with no credentials at all."""
    if request.param == "unreachable":
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
        monkeypatch.setenv("AWS_ENDPOINT_URL_S3", DEAD)
        monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")
    use_bucket(monkeypatch)
    return {"unreachable": EndpointConnectionError, "no-credentials": NoCredentialsError}[request.param]


def upload(client: TestClient, data: bytes, content_type: str, plot_id: str = PLOT_NORTH):
    return client.post(f"/v1/plots/{plot_id}/photo", files={"file": ("photo", data, content_type)})


def stored_row(db_url: str, plot_id: str = PLOT_NORTH):
    with connect_url(db_url) as conn:
        return repository.get_plot_photo(conn, plot_id)


def store_row(db_url: str) -> None:
    with connect_url(db_url) as conn:
        repository.upsert_plot_photo(conn, PLOT_NORTH, NORTH_KEY, "image/jpeg")


def logged_error(caplog: pytest.LogCaptureFixture, message: str) -> type[BaseException]:
    record = next(r for r in caplog.records if message in r.getMessage())
    return record.exc_info[0]


# --- isolation -----------------------------------------------------------------------------


def test_tests_cannot_reach_real_aws():
    # .env may name the real bucket; the environment set by conftest wins over it.
    assert config.s3_settings() == ("", None)
    with pytest.raises(NoCredentialsError):
        boto3.client("s3", region_name=REGION).list_buckets()


def test_each_test_starts_without_a_cached_boto3_session():
    # The cached session would carry an earlier test's credentials into this one (see conftest).
    assert boto3.DEFAULT_SESSION is None


def test_bucket_and_region_are_read_from_the_environment_at_startup(db_url, monkeypatch):
    monkeypatch.setenv("AWS_S3_BUCKET", "startup-bucket")
    monkeypatch.setenv("AWS_REGION", REGION)
    monkeypatch.setattr(app.state, "s3_bucket", "", raising=False)  # undone after the test
    monkeypatch.setattr(app.state, "aws_region", None, raising=False)
    app.dependency_overrides[get_db] = database_from_url(db_url)

    with mock_aws():
        bucket = create_bucket("startup-bucket")
        with TestClient(app) as client:  # runs lifespan, which reads the settings
            response = upload(client, JPEG, "image/jpeg")
        stored = bucket.get_object(Bucket="startup-bucket", Key=NORTH_KEY)["Body"].read()

    assert response.status_code == 201
    assert stored == JPEG


# --- success -----------------------------------------------------------------------------


@pytest.mark.parametrize("content_type", ["image/jpeg", "image/png", "image/webp"])
def test_upload_returns_201_with_only_spec_fields(client, s3, content_type):
    response = upload(client, JPEG, content_type)

    assert response.status_code == 201
    assert response.json() == {"plot_id": PLOT_NORTH, "key": NORTH_KEY, "content_type": content_type}


def test_upload_stores_object_under_farm_and_plot_key(client, s3, db_url):
    upload(client, JPEG, "image/jpeg")

    assert s3.objects() == {NORTH_KEY: (JPEG, "image/jpeg")}
    assert stored_row(db_url) == {"key": NORTH_KEY, "content_type": "image/jpeg"}


def test_s3_client_uses_configured_region_and_no_credentials(client, s3):
    upload(client, JPEG, "image/jpeg")
    client.get(f"/v1/plots/{PLOT_NORTH}/photo")

    assert s3.spy.kwargs == [{"region_name": REGION}, {"region_name": REGION}]


def test_get_returns_uploaded_bytes_with_content_type(client, s3):
    upload(client, PNG, "image/png")

    response = client.get(f"/v1/plots/{PLOT_NORTH}/photo")

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.content == PNG


def test_second_upload_overwrites_object_and_row(client, s3, db_url):
    upload(client, JPEG, "image/jpeg")
    response = upload(client, PNG, "image/png")

    assert response.status_code == 201
    assert s3.objects() == {NORTH_KEY: (PNG, "image/png")}
    assert stored_row(db_url) == {"key": NORTH_KEY, "content_type": "image/png"}
    assert client.get(f"/v1/plots/{PLOT_NORTH}/photo").content == PNG


def test_file_of_exactly_5_mb_is_accepted(client, s3):
    assert upload(client, b"x" * MAX_BYTES, "image/jpeg").status_code == 201
    assert s3.objects()[NORTH_KEY][0] == b"x" * MAX_BYTES


def test_key_uses_plot_current_farm(client, s3):
    client.patch(f"/v1/plots/{PLOT_NORTH}", json={"farm_id": FARM_EAST})

    response = upload(client, JPEG, "image/jpeg")

    key = f"{FARM_EAST}/{PLOT_NORTH}/photo"
    assert response.json()["key"] == key
    assert s3.objects() == {key: (JPEG, "image/jpeg")}


def test_get_uses_stored_key_after_plot_moves_farm(client, s3):
    upload(client, JPEG, "image/jpeg")
    client.patch(f"/v1/plots/{PLOT_NORTH}", json={"farm_id": FARM_EAST})

    response = client.get(f"/v1/plots/{PLOT_NORTH}/photo")

    assert response.status_code == 200
    assert response.content == JPEG


def test_plot_json_has_no_photo_fields(client, s3):
    before = client.get(f"/v1/plots/{PLOT_NORTH}").json()
    upload(client, JPEG, "image/jpeg")

    assert client.get(f"/v1/plots/{PLOT_NORTH}").json() == before


def test_deleting_plot_removes_its_photo_row(client, s3, db_url):
    upload(client, JPEG, "image/jpeg")

    assert client.delete(f"/v1/plots/{PLOT_NORTH}").status_code == 204
    assert stored_row(db_url) is None


# --- 404 -----------------------------------------------------------------------------------


def test_upload_to_unknown_plot_returns_404_without_s3(client, s3):
    assert_problem(upload(client, JPEG, "image/jpeg", plot_id=UNKNOWN_ID), 404, "NOT_FOUND")
    assert s3.spy.kwargs == []
    assert s3.objects() == {}


def test_get_photo_of_unknown_plot_returns_404(client, s3):
    assert_problem(client.get(f"/v1/plots/{UNKNOWN_ID}/photo"), 404, "NOT_FOUND")
    assert s3.spy.kwargs == []


def test_get_photo_before_upload_returns_404(client, s3):
    assert_problem(client.get(f"/v1/plots/{PLOT_EAST}/photo"), 404, "NOT_FOUND")
    assert s3.spy.kwargs == []


def test_plot_deleted_during_upload_returns_404(client, s3, db_url):
    def delete_plot() -> None:
        with connect_url(db_url) as conn:
            repository.delete_plot(conn, PLOT_NORTH)

    s3.spy.before_put = delete_plot

    assert_problem(upload(client, JPEG, "image/jpeg"), 404, "NOT_FOUND")
    assert stored_row(db_url) is None


# --- 422 -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "content_type"),
    [
        (b"", "image/jpeg"),
        (JPEG, "image/gif"),
        (JPEG, "text/plain"),
        (JPEG, "application/octet-stream"),
        (b"x" * (MAX_BYTES + 1), "image/jpeg"),
    ],
    ids=["empty", "gif", "text", "octet-stream", "over-5-mb"],
)
def test_invalid_file_returns_422_without_s3(client, s3, db_url, data, content_type):
    assert_problem(upload(client, data, content_type), 422, "VALIDATION")
    assert s3.spy.kwargs == []
    assert s3.objects() == {}
    assert stored_row(db_url) is None


def test_missing_file_field_returns_422(client, s3):
    response = client.post(
        f"/v1/plots/{PLOT_NORTH}/photo", files={"other": ("photo", JPEG, "image/jpeg")}
    )

    assert_problem(response, 422, "VALIDATION")
    assert s3.spy.kwargs == []


@pytest.mark.parametrize("method", ["get", "post"])
def test_malformed_plot_id_returns_422(client, s3, method):
    kwargs = {"files": {"file": ("photo", JPEG, "image/jpeg")}} if method == "post" else {}

    response = getattr(client, method)("/v1/plots/not-a-uuid/photo", **kwargs)

    assert_problem(response, 422, "VALIDATION")
    assert s3.spy.kwargs == []


# --- 503 -----------------------------------------------------------------------------------


def test_missing_bucket_on_upload_returns_503_and_keeps_stored_key(client, s3, db_url, caplog):
    upload(client, JPEG, "image/jpeg")
    s3.delete()

    response = upload(client, PNG, "image/png")

    assert_problem(response, 503, "UNAVAILABLE")
    assert response.headers["retry-after"] == "5"
    assert stored_row(db_url) == {"key": NORTH_KEY, "content_type": "image/jpeg"}
    assert issubclass(logged_error(caplog, "S3 upload failed"), ClientError)  # NoSuchBucket


def test_missing_object_on_download_returns_503(client, s3, caplog):
    upload(client, JPEG, "image/jpeg")
    s3.client.delete_object(Bucket=BUCKET, Key=NORTH_KEY)

    response = client.get(f"/v1/plots/{PLOT_NORTH}/photo")

    assert_problem(response, 503, "UNAVAILABLE")
    assert response.headers["retry-after"] == "5"
    assert issubclass(logged_error(caplog, "S3 download failed"), ClientError)  # NoSuchKey


def test_s3_down_on_first_upload_returns_503_and_stores_nothing(client, broken_s3, db_url, caplog):
    response = upload(client, JPEG, "image/jpeg")

    assert_problem(response, 503, "UNAVAILABLE")
    assert response.headers["retry-after"] == "5"
    assert stored_row(db_url) is None
    assert logged_error(caplog, "S3 upload failed") is broken_s3


def test_s3_down_on_download_returns_503(client, broken_s3, db_url, caplog):
    store_row(db_url)

    response = client.get(f"/v1/plots/{PLOT_NORTH}/photo")

    assert_problem(response, 503, "UNAVAILABLE")
    assert response.headers["retry-after"] == "5"
    assert logged_error(caplog, "S3 download failed") is broken_s3


def test_s3_client_creation_error_returns_503(client, s3, monkeypatch):
    def broken_client(service: str, **kwargs):
        raise NoCredentialsError()

    monkeypatch.setattr(boto3, "client", broken_client)

    assert_problem(upload(client, JPEG, "image/jpeg"), 503, "UNAVAILABLE")


@pytest.mark.parametrize("method", ["get", "post"])
def test_unset_bucket_returns_503_without_s3(client, s3, db_url, method, caplog):
    store_row(db_url)
    app.state.s3_bucket = ""  # the s3 fixture removes it again after the test
    kwargs = {"files": {"file": ("photo", PNG, "image/png")}} if method == "post" else {}

    response = getattr(client, method)(f"/v1/plots/{PLOT_NORTH}/photo", **kwargs)

    assert_problem(response, 503, "UNAVAILABLE")
    assert response.headers["retry-after"] == "5"
    assert s3.spy.kwargs == []
    assert s3.objects() == {}
    assert stored_row(db_url) == {"key": NORTH_KEY, "content_type": "image/jpeg"}
    assert "AWS_S3_BUCKET is not set" in caplog.text


@pytest.mark.parametrize("method", ["get", "post"])
def test_missing_database_returns_503(tmp_path: Path, s3, method):
    app.dependency_overrides[get_db] = database_from(tmp_path / "missing.db")
    kwargs = {"files": {"file": ("photo", JPEG, "image/jpeg")}} if method == "post" else {}

    response = getattr(TestClient(app), method)(f"/v1/plots/{PLOT_NORTH}/photo", **kwargs)

    assert_problem(response, 503, "UNAVAILABLE")
    assert s3.spy.kwargs == []
