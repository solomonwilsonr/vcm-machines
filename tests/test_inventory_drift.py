import json
import shutil
from pathlib import Path

import pytest

from vcm_ai import analyze
from vcm_cli.main import main
from vcm_core import Repository
from vcm_diff import compare_drift, models_match
from vcm_parsers import (
    build_design,
    merge_observations,
    parse_nvidia_smi,
    parse_redfish,
    to_node_manifest,
)
from vcm_parsers.model import Component, Design

ROOT = Path(__file__).resolve().parent.parent
NODE = ROOT / "examples" / "gpu-node"
OBS = NODE / "observed"

NVSMI_XML = """<?xml version="1.0" ?>
<nvidia_smi_log>
  <driver_version>535.129.03</driver_version>
  <cuda_version>12.2</cuda_version>
  <gpu id="00000000:17:00.0">
    <product_name>NVIDIA H100 NVL</product_name>
    <serial>1650123456789</serial>
    <minor_number>0</minor_number>
    <board_part_number>900-21010-0000-000</board_part_number>
    <pci><pci_gpu_link_info><pcie_gen><max_link_gen>5</max_link_gen>
      <current_link_gen>4</current_link_gen></pcie_gen>
      <link_widths><max_link_width>16x</max_link_width></link_widths></pci_gpu_link_info></pci>
    <gpu_power_readings><power_draw>312.40 W</power_draw></gpu_power_readings>
  </gpu>
</nvidia_smi_log>
"""


def _design(version="v1.0"):
    text = (NODE / version / "gpu-node-01.node.json").read_bytes()
    d = build_design({"gpu-node-01.node.json": text})
    return d, d.meta["nodes"][0]


def _observed():
    return merge_observations([parse_redfish((OBS / "redfish-capture.json").read_text()),
                               parse_nvidia_smi((OBS / "nvidia-smi.csv").read_text())])


def test_parse_redfish_capture():
    obs = parse_redfish((OBS / "redfish-capture.json").read_text())
    by_type = {}
    for c in obs["components"]:
        by_type[c["type"]] = by_type.get(c["type"], 0) + 1
    assert by_type == {"cpu": 2, "gpu": 8, "dimm": 15, "psu": 4, "nic": 2, "nvme": 2}
    assert obs["node"] == "gpu-node-01"
    assert obs["firmware"]["bios"] == "3.4" and obs["firmware"]["bmc"] == "1.12.03"
    assert sorted(obs["telemetry"]["node_power_w"]) == [2710.0, 2865.0]
    dimm = next(c for c in obs["components"] if c["type"] == "dimm")
    assert dimm["mpn"] == "M393A4K40DB3-CWE" and dimm["props"]["capacity_gb"] == 32


def test_parse_nvidia_smi_csv_and_xml():
    csv_obs = parse_nvidia_smi((OBS / "nvidia-smi.csv").read_text())
    assert len(csv_obs["components"]) == 8
    assert csv_obs["firmware"] == {"gpu_driver": "470.199.02"}
    assert csv_obs["telemetry"]["gpu_power_w"]["0"] == [231.4]
    assert csv_obs["components"][0]["props"]["power_limit_w"] == 250.0

    xml_obs = parse_nvidia_smi(NVSMI_XML)
    g = xml_obs["components"][0]
    assert g["model"] == "NVIDIA H100 NVL" and g["mpn"] == "900-21010-0000-000"
    assert g["props"]["pcie_gen_max"] == 5 and g["props"]["pcie_gen_current"] == 4
    assert xml_obs["firmware"] == {"gpu_driver": "535.129.03", "cuda": "12.2"}
    assert xml_obs["telemetry"]["gpu_power_w"] == {"0": [312.4]}


def test_csv_samples_without_indices_group_by_pci_bus_id():
    csv = ("name, pci.bus_id, power.draw [W]\n"
           "A100, 00000000:AF:00.0, 150 W\n"
           "H100, 00000000:18:00.0, 160 W\n"
           "A100, 00000000:af:00.0, 170 W\n")

    obs = parse_nvidia_smi(csv)

    assert [gpu["model"] for gpu in obs["components"]] == ["A100", "H100"]
    assert obs["telemetry"]["gpu_power_w"] == {"0": [150.0, 170.0], "1": [160.0]}


def test_csv_missing_index_reuses_known_index_and_keeps_other_gpus_distinct():
    csv = ("index, name, pci.bus_id, power.draw [W]\n"
           "[N/A], A100, 00000000:17:00.0, 150 W\n"
           ", H100, 00000000:18:00.0, 160 W\n"
           "0, A100, 00000000:17:00.0, 170 W\n"
           "1, H200, 00000000:19:00.0, 180 W\n"
           "[N/A], H100, 00000000:18:00.0, 190 W\n")

    obs = parse_nvidia_smi(csv)

    assert [(gpu["model"], gpu["props"]["index"]) for gpu in obs["components"]] == [
        ("A100", "0"), ("H100", "2"), ("H200", "1"),
    ]
    assert obs["telemetry"]["gpu_power_w"] == {"0": [150.0, 170.0], "1": [180.0],
                                                "2": [160.0, 190.0]}


def test_csv_missing_identities_remain_distinct():
    csv = ("index, name, pci.bus_id\n"
           "[N/A], A100, [N/A]\n"
           "[N/A], A100, [N/A]\n")

    obs = parse_nvidia_smi(csv)

    assert [gpu["slot"] for gpu in obs["components"]] == ["GPU0", "GPU1"]


def test_merge_later_source_replaces_covered_types():
    obs = _observed()
    gpus = [c for c in obs["components"] if c["type"] == "gpu"]
    assert len(gpus) == 8 and all(g["slot"].startswith("00000000:") for g in gpus)
    assert obs["sources"] == ["redfish", "nvidia-smi"]
    assert obs["firmware"]["gpu_driver"] == "470.199.02"


@pytest.mark.parametrize("declared,observed,same", [
    ({"model": "Intel Xeon Gold 6338"}, {"model": "Intel(R) Xeon(R) Gold 6338 CPU @ 2.00GHz"}, True),
    ({"model": "NVIDIA A100 PCIe 40GB"}, {"model": "NVIDIA A100-PCIE-40GB"}, True),
    ({"model": "NVIDIA A100 PCIe 40GB"}, {"model": "NVIDIA H100 NVL"}, False),
    ({"model": "x", "mpn": "MZQL23T8HCLS"}, {"model": "y", "mpn": "MZQL23T8HCLS-00A07"}, True),
    ({"model": ""}, {"model": "anything"}, False),
])
def test_models_match(declared, observed, same):
    assert models_match(declared, observed) is same


def test_drift_finds_failed_dimm_and_older_driver():
    design, meta = _design("v1.0")
    res = compare_drift(design, meta, _observed())
    assert res["status"] == "drifted"
    kinds = {(f["kind"], tuple(f["refs"])) for f in res["findings"]}
    assert ("missing", ("DIMM11",)) in kinds          # attributed to the slot that is empty
    drv = next(f for f in res["findings"] if f["kind"] == "firmware")
    assert drv["severity"] == "critical" and "OLDER" in drv["detail"]
    assert all(f["confidence_class"] == "verified" for f in res["findings"])


def test_drift_only_checks_types_the_source_can_see():
    design, meta = _design("v1.0")
    gpu_only = parse_nvidia_smi((OBS / "nvidia-smi.csv").read_text())
    res = compare_drift(design, meta, gpu_only)
    assert res["checked_types"] == ["gpu"]
    assert {"cpu", "dimm", "nic", "psu"} <= set(res["unchecked_types"])
    assert not any(f["kind"] == "missing" for f in res["findings"])


def test_drift_detects_wrong_part_fitted():
    design, meta = _design("v1.1")  # manifest says H100 NVL; the machine still has A100s
    res = compare_drift(design, meta, _observed())
    mism = [f for f in res["findings"] if f["kind"] == "model_mismatch"]
    assert len(mism) == 8 and "A100" in mism[0]["title"]


@pytest.mark.parametrize("observed_slots, expected_refs", [
    (("pcie-slot-1", "pcie-slot-2"), ["GPU0", "GPU1"]),
    (("00000000:17:00.0", "00000000:18:00.0"), []),
    (("pcie-slot-1", "pcie-slot-1"), []),
])
def test_drift_compares_models_in_unambiguous_shared_slots(observed_slots, expected_refs):
    design = Design(components={
        "GPU0": Component("GPU0", value="NVIDIA A100", lib_id="gpu",
                          props={"slot": "PCIE_SLOT1"}),
        "GPU1": Component("GPU1", value="NVIDIA H100", lib_id="gpu",
                          props={"slot": "PCIE_SLOT2"}),
    })
    observed = {"covers": ["gpu"], "components": [
        {"type": "gpu", "model": "NVIDIA H100", "slot": observed_slots[0]},
        {"type": "gpu", "model": "NVIDIA A100", "slot": observed_slots[1]},
    ]}

    report = compare_drift(design, {}, observed)

    assert report["status"] == ("drifted" if expected_refs else "in_sync")
    assert [f["refs"] for f in report["findings"]] == [[ref] for ref in expected_refs]
    for finding, slot in zip(report["findings"], observed_slots, strict=False):
        assert finding["kind"] == "model_mismatch"
        assert finding["observed"]["slot"] == slot


def test_in_sync_when_machine_matches():
    design, meta = _design("v1.0")
    obs = _observed()
    obs["firmware"]["gpu_driver"] = meta["firmware"]["gpu_driver"]
    obs["components"].append({"type": "dimm", "model": "", "mpn": "M393A4K40DB3-CWE",
                              "serial": "", "slot": "DIMM_B3", "props": {}})
    res = compare_drift(design, meta, obs)
    assert res["status"] == "in_sync", res["findings"]


def test_manifest_draft_leaves_unobservable_fields_empty():
    draft = to_node_manifest(_observed())
    assert draft["schema"] == "vcm-node/1" and draft["power"]["domains"] == {}
    assert all(c["connections"] == {} for c in draft["components"])
    assert sum(c["type"] == "gpu" for c in draft["components"]) == 8


@pytest.fixture
def node_repo(tmp_path):
    r = Repository.init(tmp_path / "node")
    for v in ("v1.0", "v1.1"):
        for p in list(r.root.iterdir()):
            if p.name != ".vcm":
                shutil.rmtree(p) if p.is_dir() else p.unlink()
        shutil.copytree(NODE / v, r.root, dirs_exist_ok=True)
        r.commit(v, author="t", timestamp="2026-01-01T00:00:00Z")
        r.tag(v)
    return r


def test_impact_cites_observed_base(node_repo, capsys):
    before = analyze(node_repo, "v1.0", "v1.1")
    assert not any("machine" in f["title"] for f in before["findings"])
    code = main(["-C", str(node_repo.root), "drift", "--rev", "v1.0", "--attach",
                 "--redfish", str(OBS / "redfish-capture.json"),
                 "--nvidia-smi", str(OBS / "nvidia-smi.csv")])
    assert code == 1  # drifted
    rep = analyze(node_repo, "v1.0", "v1.1")
    by_title = {f["title"]: f for f in rep["findings"]}
    mismatch = by_title["The base configuration does not match the machine it describes"]
    assert mismatch["confidence_class"] == "verified" and mismatch["severity"] == "critical"
    measured = next(f for f in rep["findings"] if f["title"].startswith("Measured base draw"))
    assert measured["confidence_class"] == "verified" and "2865 W" in measured["title"]
    proj = next(f for f in rep["findings"] if f["title"].startswith("Projected draw"))
    assert proj["confidence_class"] == "speculative" and proj["derived_from"] == [measured["id"]]
    assert node_repo.audit.events()[-1]["action"] == "observe"


def test_cli_inventory_import_and_manifest(tmp_path, capsys):
    out = tmp_path / "obs.json"
    assert main(["inventory", "import", "--redfish", str(OBS / "redfish-capture.json"),
                 "--out", str(out)]) == 0
    assert json.loads(out.read_text())["schema"] == "vcm-observed/1"
    draft = tmp_path / "node.json"
    assert main(["inventory", "manifest", "--observed", str(out), "--out", str(draft)]) == 0
    assert json.loads(draft.read_text())["node"] == "gpu-node-01"


def test_redfish_capture_of_the_wrong_shape_is_a_clear_error():
    """A string where a nested object belongs used to surface as a raw AttributeError."""
    import pytest

    from vcm_parsers import parse_redfish
    bad = {"/redfish/v1/Systems/1/Processors/1": {
        "@odata.type": "#Processor.v1_10_0.Processor", "Status": "oops", "Model": "X"}}
    with pytest.raises(ValueError, match="redfish capture") as e:
        parse_redfish(bad)
    assert "doctor" in str(e.value)
    assert isinstance(parse_redfish({"resources": {}}), dict)   # an empty capture still parses
