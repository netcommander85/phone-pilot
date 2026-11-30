"""Termux mode: phone-pilot runs on the phone and reaches it over its own Wireless debugging."""

import socket

import pytest

from phone_pilot import adb
from phone_pilot.adb import Phone, PhoneError
from phone_pilot.controller import Controller, Settings

MDNS = "adb-R5CY12ABCDE-x1y2z3\t_adb-tls-connect._tcp\t192.168.1.42:{port}"


def local_ctl():
    return Controller(phone=Phone(local=True), settings=Settings(settle=0))


def test_autoconnects_via_mdns_port(fake):
    fake.update(devices=[], mdns=[MDNS.format(port=41234)], accept_connect=["127.0.0.1:41234"])
    ctl = local_ctl()
    assert ctl.phone.serial() == "127.0.0.1:41234"
    ctl.tap(10, 10, screenshot=False)
    assert fake.inputs()[-1].startswith("input tap")


def test_autoconnects_via_port_sweep_when_mdns_is_silent(fake, monkeypatch):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        monkeypatch.setattr(adb, "LOCAL_PORT_RANGE", range(port - 5, port + 5))
        fake.update(devices=[], mdns=[], accept_connect=[f"127.0.0.1:{port}"])
        assert local_ctl().phone.serial() == f"127.0.0.1:{port}"


def test_reconnects_when_the_port_changes(fake):
    """Wireless debugging was toggled: the old port is gone and a new one is announced."""
    fake.update(devices=[], mdns=[MDNS.format(port=40001)], accept_connect=["127.0.0.1:40001"])
    ctl = local_ctl()
    ctl.screenshot()
    fake.update(devices=[], mdns=[MDNS.format(port=40002)], accept_connect=["127.0.0.1:40002"])
    assert ctl.screenshot().image
    assert ctl.phone.serial() == "127.0.0.1:40002"


def test_prefers_localhost_when_adb_also_autoconnected_by_mdns_name(fake):
    fake.update(devices=[
        {"serial": "adb-R5CY12ABCDE-x1y2z3._adb-tls-connect._tcp", "state": "device"},
        {"serial": "127.0.0.1:41234", "state": "device"},
    ])
    assert local_ctl().phone.serial() == "127.0.0.1:41234"


def test_explains_wireless_debugging_when_unreachable(fake, monkeypatch):
    monkeypatch.setattr(adb, "LOCAL_PORT_RANGE", range(0))
    fake.update(devices=[], mdns=[], accept_connect=[])
    with pytest.raises(PhoneError, match="Wireless debugging is ON"):
        local_ctl().screenshot()


def test_unpaired_phone_says_to_pair(fake):
    fake.update(devices=[], mdns=[MDNS.format(port=41234)], accept_connect=["127.0.0.1:41234"],
                connect_state="unauthorized")
    with pytest.raises(PhoneError, match="phone-pilot pair"):
        local_ctl().phone.serial()


def test_pairing_port_discovery(fake):
    fake.update(mdns=["adb-R5CY12ABCDE-x1y2z3\t_adb-tls-pairing._tcp\t192.168.1.42:39555", MDNS.format(port=41234)])
    assert Phone(local=True).pairing_ports() == [39555]


def test_connect_tool_in_local_mode(fake):
    fake.update(devices=[], mdns=[MDNS.format(port=41234)], accept_connect=["127.0.0.1:41234"])
    assert "connected to 127.0.0.1:41234" in local_ctl().connect().text
