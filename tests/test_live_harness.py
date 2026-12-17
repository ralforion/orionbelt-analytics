# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""The live tests' own cleanup: it removes what a run made, and only that.

No database here: each backend's statements are recorded, and failures are
injected where a real server could fail.
"""

from typing import Any

import pytest

from tests.live import conftest as live


class Recorder:
    """Stands in for a backend's run(): records, and fails on request."""

    def __init__(self, fail_on: str = "") -> None:
        self.ran: list[str] = []
        self.fail_on = fail_on

    def __call__(self, statements: list[str]) -> None:
        for statement in statements:
            self.ran.append(statement)
            if self.fail_on and statement.startswith(self.fail_on):
                raise RuntimeError(f"refused: {statement}")


def _backend(cls: type[live.Backend], recorder: Recorder) -> Any:
    backend = cls()
    backend.run = recorder  # type: ignore[method-assign]
    return backend


@pytest.mark.parametrize("cls", [live.Postgres, live.ClickHouse, live.MySQL])
def test_a_schema_that_exists_already_is_not_dropped(cls: type[live.Backend]) -> None:
    """The name was taken: the CREATE failed, and someone else's schema stays."""
    recorder = Recorder(fail_on="CREATE")
    backend = _backend(cls, recorder)
    with pytest.raises(RuntimeError):
        backend.create()
    backend.drop()
    assert not any(s.startswith(("DROP", "REVOKE")) for s in recorder.ran)


@pytest.mark.parametrize("cls", [live.Postgres, live.ClickHouse, live.MySQL])
def test_a_schema_loaded_halfway_is_dropped(cls: type[live.Backend]) -> None:
    recorder = Recorder(fail_on="INSERT")
    backend = _backend(cls, recorder)
    with pytest.raises(RuntimeError):
        backend.create()
    backend.drop()
    assert any(s.startswith("DROP") and backend.schema in s for s in recorder.ran)


def test_mysql_takes_back_only_a_grant_it_made() -> None:
    recorder = Recorder(fail_on="GRANT")
    backend = _backend(live.MySQL, recorder)
    with pytest.raises(RuntimeError):
        backend.create()
    backend.drop()
    assert not any(s.startswith("REVOKE") for s in recorder.ran)
    assert recorder.ran[-1].startswith("DROP DATABASE")


def test_a_grant_that_cannot_be_taken_back_is_reported() -> None:
    """The database is dropped all the same, and the failure is not hidden."""
    recorder = Recorder(fail_on="REVOKE")
    backend = _backend(live.MySQL, recorder)
    backend.create()
    with pytest.raises(RuntimeError, match="REVOKE"):
        backend.drop()
    assert recorder.ran[-1].startswith("DROP DATABASE")


def test_dremio_removes_nothing_when_its_source_was_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = live.Dremio()

    def refused() -> None:
        raise RuntimeError("source name taken")

    monkeypatch.setattr(backend, "add_source", refused)
    removed: list[str] = []
    monkeypatch.setattr(backend, "remove_source", lambda: removed.append("source"))
    monkeypatch.setattr(backend, "run", lambda statements: removed.extend(statements))
    with pytest.raises(RuntimeError):
        backend.create()
    backend.drop()
    assert removed == []


def _dremio(monkeypatch: pytest.MonkeyPatch, fail_on: str) -> tuple[Any, Recorder]:
    backend = live.Dremio()
    recorder = Recorder(fail_on=fail_on)
    removed: list[str] = []
    monkeypatch.setattr(backend, "add_source", lambda: None)
    monkeypatch.setattr(backend, "remove_source", lambda: removed.append("source"))
    monkeypatch.setattr(backend, "run", recorder)
    backend.removed = removed
    return backend, recorder


def test_dremio_drops_only_the_tables_it_wrote(monkeypatch: pytest.MonkeyPatch) -> None:
    """A table already in the source's directory is not this run's to drop."""
    backend, recorder = _dremio(monkeypatch, fail_on="")
    recorder.fail_on = f"CREATE TABLE {backend.qualify('products')}"
    with pytest.raises(RuntimeError):
        backend.create()
    backend.drop()
    drops = [s for s in recorder.ran if s.startswith("DROP")]
    assert drops == [f"DROP TABLE {backend.qualify('customers')}"]
    assert backend.removed == ["source"]


def test_dremio_removes_its_source_when_a_drop_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend, recorder = _dremio(monkeypatch, fail_on="DROP TABLE")
    backend.create()
    with pytest.raises(RuntimeError, match="DROP TABLE"):
        backend.drop()
    # Every table was tried, and the source removed all the same.
    assert len([s for s in recorder.ran if s.startswith("DROP")]) == len(live.SHOP)
    assert backend.removed == ["source"]
