"""device_info builds sw_version in, never by item assignment (#36).

Item assignment on a DeviceInfo is deprecated and removed in HA 2027.12, so the
version must be passed at construction, present only when known and absent --
not None -- before that. The DeviceInfo constructor is spied on so the test
checks the kwargs it is built with, which also fails if the item assignment ever
comes back (the key would then be missing from the constructor call).
"""
from types import SimpleNamespace

import pytest

from custom_components.navimow_pro import entity as entity_mod
from custom_components.navimow_pro.entity import NavimowEntity


def _entity(sw_version, data=None):
    co = SimpleNamespace(
        sn="SN1",
        sw_version=sw_version,
        data=data if data is not None else {"name": "My Mower", "model": "i108"},
    )
    ent = NavimowEntity.__new__(NavimowEntity)
    ent._sn = "SN1"
    ent.coordinator = co
    return ent


@pytest.fixture
def built(monkeypatch):
    """Capture the kwargs device_info constructs its DeviceInfo with."""
    captured: dict = {}

    def fake_device_info(**kwargs):
        captured.clear()
        captured.update(kwargs)
        return kwargs

    monkeypatch.setattr(entity_mod, "DeviceInfo", fake_device_info)
    return captured


def test_sw_version_present_once_known(built):
    _entity("1.0.5.D").device_info
    assert built["sw_version"] == "1.0.5.D"
    assert built["identifiers"] == {("navimow_pro", "SN1")}
    assert built["model"] == "i108"
    assert built["serial_number"] == "SN1"


@pytest.mark.parametrize("unknown", ["", None])
def test_sw_version_omitted_when_unknown(built, unknown):
    _entity(unknown).device_info
    assert "sw_version" not in built
    assert built["name"] == "My Mower"


def test_name_and_model_fall_back_without_data(built):
    _entity("", data={}).device_info
    assert built["name"] == "Navimow"
    assert built["model"] is None
    assert "sw_version" not in built
