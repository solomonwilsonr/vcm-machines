import io
import json

import pytest

from vcm_cli.main import main
from vcm_cli.redfish_fetch import fetch
from vcm_parsers import doctor, merge_observations, parse_redfish

SYSTEMS = "/redfish/v1/Systems"
SYSTEM = f"{SYSTEMS}/1"
MEMORY = f"{SYSTEM}/Memory"
NEXT_LINK = "Members@odata.nextLink"
TOKEN = "$top=1&$skiptoken=opaque%2B%2F/"
PAGE = f"{MEMORY}?{TOKEN}"
BASE = "https://bmc.example.invalid"


def _memory_capture():
    return {
        MEMORY: {"@odata.type": "#MemoryCollection.MemoryCollection",
                 "Members": [{"@odata.id": f"{MEMORY}/DIMM0"}],
                 "Members@odata.count": 2, NEXT_LINK: f"?{TOKEN}"},
        PAGE: {"@odata.type": "#MemoryCollection.MemoryCollection",
               "Members": [{"@odata.id": f"{MEMORY}/DIMM1"}], "Members@odata.count": 2},
        f"{MEMORY}/DIMM0": {"@odata.type": "#Memory.v1_0_0.Memory", "Id": "DIMM0"},
        f"{MEMORY}/DIMM1": {"@odata.type": "#Memory.v1_0_0.Memory", "Id": "DIMM1"},
    }


def test_fetch_redfish_follows_pagination_and_writes_every_page(tmp_path, monkeypatch):
    resources = _memory_capture()
    resources.update({
        "/redfish/v1": {"Systems": {"@odata.id": SYSTEMS}},
        SYSTEMS: {"Members": [{"@odata.id": SYSTEM}]},
        SYSTEM: {"@odata.type": "#ComputerSystem.v1_0_0.ComputerSystem", "Id": "1",
                 "Memory": {"@odata.id": MEMORY}},
    })
    resources[MEMORY][NEXT_LINK] = BASE + PAGE
    requests = []

    def urlopen(request, **kwargs):
        requests.append(request.full_url)
        return io.BytesIO(json.dumps(resources[request.full_url.removeprefix(BASE)]).encode())

    monkeypatch.setattr("vcm_cli.redfish_fetch.urllib.request.urlopen", urlopen)
    monkeypatch.setenv("VCM_BMC_PASSWORD", "test-password")
    out = tmp_path / "redfish.json"
    assert main(["inventory", "fetch-redfish", BASE, "--user", "reader", "--out", str(out)]) == 0

    capture = json.loads(out.read_text())
    assert capture["resources"] == resources
    assert requests.count(BASE + PAGE) == 1
    assert parse_redfish(capture)["covers"] == ["dimm"]


@pytest.mark.parametrize("change", ["missing page", "failed page", "missing member", "cycle",
                                    "short collection", "wrong resource type"])
def test_incomplete_collection_does_not_claim_coverage(change):
    resources = _memory_capture()
    if change == "missing page":
        del resources[PAGE]
    elif change == "failed page":
        resources[PAGE] = {"_error": "timeout"}
    elif change == "missing member":
        del resources[f"{MEMORY}/DIMM1"]
    elif change == "cycle":
        resources[PAGE][NEXT_LINK] = MEMORY
    elif change == "short collection":
        resources[MEMORY]["Members@odata.count"] = 3
    elif change == "wrong resource type":
        resources[PAGE]["@odata.type"] = "#Assembly.v1_0_0.Assembly"

    parsed = parse_redfish(resources)
    assert "dimm" not in parsed["covers"]
    assert any(part["slot"] == "DIMM0" for part in parsed["components"])
    report = doctor(redfish=resources)
    assert not report["ok"]
    assert report["reports"]["redfish"]["collections_incomplete"] == ["dimm"]


def test_fetch_redfish_stops_at_its_resource_limit(monkeypatch):
    resources = {"/redfish/v1": {"Memory": {"@odata.id": MEMORY}}, **_memory_capture()}

    def urlopen(request, **kwargs):
        return io.BytesIO(json.dumps(resources[request.full_url.removeprefix(BASE)]).encode())

    monkeypatch.setattr("vcm_cli.redfish_fetch.urllib.request.urlopen", urlopen)
    capture = fetch(BASE, "reader", "test-password", limit=2)

    assert len(capture["resources"]) == 2
    assert "dimm" not in parse_redfish(capture)["covers"]


def test_partial_collection_does_not_duplicate_a_previously_covered_type():
    resources = _memory_capture()
    complete = parse_redfish(resources)
    del resources[PAGE]
    partial = parse_redfish(resources)

    for observations in ([complete, partial], [partial, complete]):
        combined = merge_observations(observations)
        assert combined["covers"] == ["dimm"]
        assert [part["slot"] for part in combined["components"]] == ["DIMM0", "DIMM1"]
