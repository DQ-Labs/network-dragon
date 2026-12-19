import json
import socket
import struct
import threading
from pathlib import Path

import pytest
from conftest import xml
from fastapi.testclient import TestClient
from network_dragon.api.app import create_app
from network_dragon.auth.service import create_token
from network_dragon.config import Config
from network_dragon.domain import hostnames
from network_dragon.persistence.db import engine_for, migrate, transaction
from network_dragon.persistence.models import Device, Event, HostName, Job, Network, Run
from network_dragon.scanner import names
from network_dragon.scanner.names import (
    clean,
    encode_name,
    nbstat_query,
    parse_nbstat,
    parse_ptr,
    reverse_name,
)
from network_dragon.worker.main import run_worker
from sqlalchemy import select
from sqlalchemy.orm import Session


def ptr_response(txid, ip, name, *, flags=0x8180, owner=None):
    question = encode_name(reverse_name(ip)) + struct.pack("!HH", 12, 1)
    rdata = encode_name(name)
    # Owner defaults to a compression pointer at the question name (offset 12).
    owner_bytes = encode_name(owner) if owner else b"\xc0\x0c"
    answer = owner_bytes + struct.pack("!HHIH", 12, 1, 60, len(rdata)) + rdata
    return struct.pack("!HHHHHH", txid, flags, 1, 1, 0, 0) + question + answer


def nbstat_response(txid, entries):
    rdata = bytes([len(entries)])
    for name, suffix, flags in entries:
        rdata += name.encode().ljust(15) + bytes([suffix]) + struct.pack("!H", flags)
    rdata += b"\x00" * 46  # MAC address and statistics, unused
    encoded = nbstat_query(txid)[12:-4]
    answer = encoded + struct.pack("!HHIH", 0x21, 1, 0, len(rdata)) + rdata
    return struct.pack("!HHHHHH", txid, 0x8400, 0, 1, 0, 0) + answer


def test_ptr_answer_must_match_id_and_address():
    packet = ptr_response(7, "192.0.2.1", "nas.lan")
    assert parse_ptr(packet, 7, "192.0.2.1") == "nas.lan"
    with pytest.raises(ValueError):
        parse_ptr(packet, 8, "192.0.2.1")
    # Same id, but an answer about another address is not ours.
    assert parse_ptr(packet, 7, "192.0.2.2") == ""
    other = ptr_response(7, "192.0.2.1", "nas.lan", owner="2.2.0.192.in-addr.arpa")
    assert parse_ptr(other, 7, "192.0.2.1") == ""


def test_error_and_hostile_packets_are_rejected():
    with pytest.raises(ValueError):
        parse_ptr(ptr_response(7, "192.0.2.1", "nas", flags=0x8183), 7, "192.0.2.1")
    with pytest.raises(ValueError):
        parse_ptr(b"\x00\x07", 7, "192.0.2.1")
    # A compression pointer that points at itself must not loop forever.
    looping = struct.pack("!HHHHHH", 7, 0x8180, 0, 1, 0, 0) + b"\xc0\x0c" + b"\x00" * 10
    with pytest.raises(ValueError):
        parse_ptr(looping, 7, "192.0.2.1")
    truncated = ptr_response(7, "192.0.2.1", "nas.lan")[:-3]
    with pytest.raises(ValueError):
        parse_ptr(truncated, 7, "192.0.2.1")


def test_nbstat_picks_unique_workstation_name():
    packet = nbstat_response(
        9,
        [("WORKGROUP", 0x00, 0x8400), ("PIHOLE1", 0x20, 0x0400), ("PIHOLE1", 0x00, 0x0400)],
    )
    assert parse_nbstat(packet, 9) == "PIHOLE1"
    assert parse_nbstat(nbstat_response(9, [("WORKGROUP", 0x00, 0x8400)]), 9) == ""


def test_names_are_validated_and_normalized():
    assert clean("NAS.LAN.", "dns") == "nas.lan"
    assert clean("pihole1", "netbios") == "PIHOLE1"
    assert clean("deb-llm.local", "mdns") == "deb-llm.local"
    for hostile in ["<script>", "a b", "", "-x", "x" * 254, "localhost", "4.3.2.1.in-addr.arpa"]:
        assert clean(hostile, "dns") == ""


@pytest.fixture
def responder(monkeypatch):
    """Answer all three protocols on loopback, on unprivileged ports."""
    answers = {"dns": "nas.lan", "mdns": "NAS.local", "netbios": "NAS"}
    socks = {source: socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for source in answers}
    for source, sock in socks.items():
        sock.bind(("127.0.0.1", 0))
        sock.settimeout(0.1)
        monkeypatch.setitem(names.PORTS, source, sock.getsockname()[1])
    stop = threading.Event()
    seen = []

    def serve():
        while not stop.is_set():
            for source, sock in socks.items():
                try:
                    packet, sender = sock.recvfrom(512)
                except OSError:
                    continue
                txid = struct.unpack("!H", packet[:2])[0]
                seen.append(source)
                if source == "netbios":
                    reply = nbstat_response(txid, [(answers[source], 0, 0x0400)])
                else:
                    reply = ptr_response(txid, "127.0.0.1", answers[source])
                sock.sendto(reply, sender)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield answers, seen
    stop.set()
    thread.join()
    for sock in socks.values():
        sock.close()


def test_lookup_collects_every_source_over_udp(responder):
    found = names.lookup(["127.0.0.1"], resolver="127.0.0.1", timeout=2)
    assert found == {"127.0.0.1": {"dns": "nas.lan", "mdns": "nas.local", "netbios": "NAS"}}


def test_lookup_honours_sources_and_silence(responder):
    _, seen = responder
    found = names.lookup(["127.0.0.1"], sources=["netbios"], resolver="127.0.0.1", timeout=2)
    assert found == {"127.0.0.1": {"netbios": "NAS"}}
    assert set(seen) == {"netbios"}
    # Nobody answers on this address: an empty result, within the time limit.
    assert names.lookup(["127.0.0.2"], sources=["mdns"], timeout=0.2, attempts=1) == {}


def setup_device(env, ingest_run):
    ingest_run(xml())
    with Session(env[0]) as s:
        return s.scalar(select(Device)).id


def apply(env, results, checked=None, at=2000, run_id="1"):
    engine, config, network_id = env
    with transaction(engine) as s:
        device = s.scalar(select(Device))
        hostnames.apply(
            s,
            s.get(Network, network_id),
            s.get(Run, run_id),
            checked or [(device.id, device.ip)],
            results,
            at,
            config,
        )


def test_best_source_wins_and_silence_keeps_the_name(env, ingest_run):
    setup_device(env, ingest_run)
    apply(env, {"192.0.2.1": {"netbios": "NAS", "mdns": "nas.local"}})
    with Session(env[0]) as s:
        device = s.scalar(select(Device))
        assert device.hostname == "nas.local" and device.names_checked_at == 2000
        assert sorted(s.scalars(select(HostName.source))) == ["mdns", "netbios"]
        first = s.scalar(select(Event).where(Event.type == "identity.hostname"))
        assert first.baseline and first.facts == {
            "before": "",
            "after": "nas.local",
            "source": "mdns",
        }
    apply(env, {}, at=3000)
    with Session(env[0]) as s:
        assert s.scalar(select(Device)).hostname == "nas.local"
    ingest_run(xml(at=1240), run_id="2")
    apply(env, {"192.0.2.1": {"dns": "nas.lan", "mdns": "nas.local"}}, at=4000, run_id="2")
    with Session(env[0]) as s:
        assert s.scalar(select(Device)).hostname == "nas.lan"
        changes = s.scalars(select(Event).where(Event.type == "identity.hostname")).all()
        assert [e.facts["after"] for e in sorted(changes, key=lambda e: e.at)] == [
            "nas.local",
            "nas.lan",
        ]
        row = s.scalar(select(HostName).where(HostName.source == "mdns"))
        assert (row.first_seen, row.last_seen) == (2000, 4000)


def test_change_is_a_non_baseline_event_without_delivery(env, ingest_run):
    setup_device(env, ingest_run)
    apply(env, {"192.0.2.1": {"mdns": "old.local"}})
    ingest_run(xml(at=1240), run_id="2")
    apply(env, {"192.0.2.1": {"mdns": "new.local"}}, at=2100, run_id="2")
    with Session(env[0]) as s:
        change = s.scalar(
            select(Event).where(Event.type == "identity.hostname", Event.baseline.is_(False))
        )
        assert change.facts["before"] == "old.local" and change.facts["after"] == "new.local"


def test_moved_address_is_not_named(env, ingest_run):
    device_id = setup_device(env, ingest_run)
    apply(env, {"192.0.2.9": {"mdns": "other.local"}}, checked=[(device_id, "192.0.2.9")])
    with Session(env[0]) as s:
        device = s.get(Device, device_id)
        assert device.hostname == "" and device.names_checked_at is None


def test_due_refreshes_and_address_change_resets(env, ingest_run):
    engine, config, network_id = env
    setup_device(env, ingest_run)
    with Session(engine) as s:
        assert hostnames.due(s, config, network_id, 2000) == [
            (s.scalar(select(Device.id)), "192.0.2.1")
        ]
    apply(env, {}, at=2000)
    with Session(engine) as s:
        assert hostnames.due(s, config, network_id, 2000 + 60) == []
        assert len(hostnames.due(s, config, network_id, 2000 + 3601)) == 1
    ingest_run(xml([("192.0.2.2", "02:00:00:00:00:01", [])], at=1240), run_id="2")
    with Session(engine) as s:
        assert hostnames.due(s, config, network_id, 2060) == [
            (s.scalar(select(Device.id)), "192.0.2.2")
        ]


def test_api_and_mcp_show_and_search_every_name(env, ingest_run):
    device_id = setup_device(env, ingest_run)
    apply(env, {"192.0.2.1": {"dns": "nas.lan", "netbios": "STORAGE"}})
    with transaction(env[0]) as s:
        headers = {"Authorization": f"Bearer {create_token(s, 'agent')}"}
    with TestClient(create_app(env[1], env[0])) as client:
        detail = client.get(f"/api/v1/devices/{device_id}", headers=headers).json()
        assert detail["hostname"] == "nas.lan"
        assert {h["source"]: h["name"] for h in detail["hostnames"]} == {
            "dns": "nas.lan",
            "netbios": "STORAGE",
        }
        search = client.get("/api/v1/devices", params={"q": "storage"}, headers=headers).json()
        assert [d["id"] for d in search["items"]] == [device_id]
        # List rows carry every name, for the browser's own filtering.
        assert search["items"][0]["known_names"] == ["STORAGE", "nas.lan"]
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "get_device", "arguments": {"device": "192.0.2.1"}},
        }
        response = client.post(
            "/mcp",
            json=body,
            headers={**headers, "Accept": "application/json, text/event-stream"},
        )
        result = json.loads(response.json()["result"]["content"][0]["text"])
        assert result["hostname"] == "nas.lan"
        assert {h["name"] for h in result["hostnames"]} == {"nas.lan", "STORAGE"}


def queue_discovery(env, ingest_run, monkeypatch, lookup):
    engine, _, network_id = env
    ingest_run(xml())
    with transaction(engine) as s:
        s.add(
            Job(key="manual", network_id=network_id, profile_id="discovery", target="192.0.2.0/29")
        )
    data = xml(at=1500)
    monkeypatch.setattr(
        "network_dragon.worker.main.execute", lambda *a: (data, ["nmap", "fixture"])
    )
    monkeypatch.setattr("network_dragon.worker.main.lookup", lookup)


def test_worker_looks_up_after_discovery(env, ingest_run, monkeypatch):
    calls = []

    def lookup(ips, **kwargs):
        calls.append((ips, kwargs))
        return {"192.0.2.1": {"mdns": "nas.local"}}

    queue_discovery(env, ingest_run, monkeypatch, lookup)
    run_worker(env[0], env[1], once=True)
    assert calls == [(["192.0.2.1"], {"sources": ["dns", "mdns", "netbios"], "resolver": ""})]
    with Session(env[0]) as s:
        assert s.scalar(select(Job)).status == "succeeded"
        assert s.scalar(select(Device)).hostname == "nas.local"


def test_failed_lookup_never_touches_the_scan(env, ingest_run, monkeypatch):
    def lookup(ips, **kwargs):
        raise RuntimeError("resolver exploded")

    queue_discovery(env, ingest_run, monkeypatch, lookup)
    run_worker(env[0], env[1], once=True)
    with Session(env[0]) as s:
        assert s.scalar(select(Job)).status == "succeeded"
        device = s.scalar(select(Device))
        assert device.presence == "online" and device.hostname == ""
        assert device.names_checked_at is None


def test_lookup_can_be_turned_off(env, ingest_run, monkeypatch):
    env[1].hostname_lookup = False
    queue_discovery(env, ingest_run, monkeypatch, lambda *a, **k: pytest.fail("looked up"))
    run_worker(env[0], env[1], once=True)
    with Session(env[0]) as s:
        assert s.scalar(select(Job)).status == "succeeded"


def test_config_validates_sources_and_resolver():
    assert Config(hostname_sources=["netbios", "dns"]).hostname_sources == ["dns", "netbios"]
    with pytest.raises(ValueError):
        Config(hostname_sources=["llmnr"])
    with pytest.raises(ValueError):
        Config(hostname_resolver="dns.example")


def test_hostname_migration_keeps_existing_devices(tmp_path):
    from alembic import command
    from alembic.config import Config as AlembicConfig

    engine = engine_for(str(tmp_path / "old.db"))
    config = AlembicConfig()
    config.set_main_option("script_location", str(Path(__file__).parents[1] / "backend/migrations"))
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "0003")
        connection.exec_driver_sql(
            "INSERT INTO networks VALUES ('n', 'n', '192.0.2.0/29', '', 'live', 1, 0, NULL, 'healthy', '', NULL)"
        )
        connection.exec_driver_sql(
            "INSERT INTO devices (id, network_id, identity, confidence, ip, hostname, name, notes, acknowledged, watched, archived, monitored, presence, first_seen, last_seen, last_evidence, misses) VALUES ('d', 'n', 'ip:192.0.2.1', 'provisional', '192.0.2.1', 'kept', '', '', 0, 0, 0, 1, 'online', 1, 1, 1, 0)"
        )
    migrate(engine)
    with Session(engine) as s:
        device = s.get(Device, "d")
        assert device.hostname == "kept" and device.names_checked_at is None
        assert s.scalar(select(HostName)) is None
    engine.dispose()
