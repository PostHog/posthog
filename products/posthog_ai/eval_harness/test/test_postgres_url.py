from urllib.parse import unquote, urlsplit

from parameterized import parameterized

from posthog.test.postgres_url import postgres_url


@parameterized.expand(
    [
        ("p@ss word",),
        ("a+b",),
        ("x/y:z?#%",),
    ]
)
def test_postgres_url_round_trips_the_password(password: str) -> None:
    url = urlsplit(postgres_url({"USER": "post hog", "PASSWORD": password, "HOST": "db", "PORT": "5433"}, "test_x"))

    assert unquote(url.password or "") == password
    assert unquote(url.username or "") == "post hog"
    assert (url.hostname, url.port, url.path) == ("db", 5433, "/test_x")


def test_postgres_url_defaults_an_empty_host_and_port() -> None:
    assert postgres_url({"USER": "posthog", "PASSWORD": "", "HOST": "", "PORT": ""}, "test_x") == (
        "postgres://posthog@localhost:5432/test_x"
    )
