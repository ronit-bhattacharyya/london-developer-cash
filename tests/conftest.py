import pytest


@pytest.fixture(autouse=True)
def _allow_unverified_test_dbs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LCC_ALLOW_UNVERIFIED_DB", "1")
