from importlib.metadata import PackageNotFoundError

import szl_serve.health as health


def test_health_payload_source_checkout(monkeypatch):
    monkeypatch.setattr(
        health,
        "version",
        lambda _: (_ for _ in ()).throw(PackageNotFoundError()),
    )

    assert health.health_payload() == {
        "status": "ok",
        "service": "szl-serve",
        "version": "0.0.0+source",
        "contract": "szl.wiring.v1",
    }


def test_health_payload_installed_version(monkeypatch):
    monkeypatch.setattr(health, "version", lambda _: "1.2.3")

    assert health.health_payload() == {
        "status": "ok",
        "service": "szl-serve",
        "version": "1.2.3",
        "contract": "szl.wiring.v1",
    }
