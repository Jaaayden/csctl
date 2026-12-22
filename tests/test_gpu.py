from types import SimpleNamespace

from csctl.config import CsctlConfig, LaneConfig, SchedulerConfig
from csctl.gpu import (
    GpuInfo,
    LaneStatus,
    choose_gpu_count,
    parse_nvidia_smi_output,
    query_lane_gpu_via_api,
    recommend_lane,
)


SAMPLE_SMI = """0, GPU-AAA, 0 %, 2 MiB, 16384 MiB, 10.5 W
1, GPU-BBB, 98 %, 12000 MiB, 16384 MiB, 250.0 W
2, GPU-CCC, 0 %, 10 MiB, 16384 MiB, 11.0 W
3, GPU-DDD, 0 %, 1200 MiB, 16384 MiB, 15.0 W
===SPLIT===
GPU-BBB, 1234, python, 12000 MiB
===SPLIT===
               total        used        free      shared  buff/cache   available
Mem:             256          50         180           1          26         128
"""


def test_parse_nvidia_smi_output() -> None:
    gpus, tot_gb, avail_gb = parse_nvidia_smi_output(SAMPLE_SMI)
    assert len(gpus) == 4
    assert [g.index for g in gpus if g.clean_free] == [0, 2]
    assert tot_gb == 256 and avail_gb == 128


def _make_status(name: str, free_idx: list[int], total: int = 8) -> LaneStatus:
    gpus = [
        GpuInfo(i, f"GPU-{i}", 0 if i in free_idx else 99, 10 if i in free_idx else 14000, 16384, 10.0, i in free_idx)
        for i in range(total)
    ]
    return LaneStatus(name=name, ssh_host=f"u@{name}", ok=True, gpus=gpus, clean_free_indices=free_idx)


def test_lane_routing_local_vs_shared_and_disabled() -> None:
    l1 = LaneConfig(
        name="n1", ssh_host="u@n1", local_paths=["/local-data"], shared_paths=["/shared-nas"],
        shared_priority=1, gpus_idle=4, gpus_busy=2, max_gpus=4,
    )
    l2 = LaneConfig(
        name="n2", ssh_host="u@n2", local_paths=[], shared_paths=["/shared-nas"],
        shared_priority=2, gpus_idle=4, gpus_busy=2, max_gpus=4,
    )
    l_bad = LaneConfig(name="disabled-lane", ssh_host="u@bad", shared_paths=["/shared-nas"], shared_priority=99)
    cfg = CsctlConfig(lanes=[l1, l2, l_bad], scheduler=SchedulerConfig(disabled_lanes=["disabled-lane"]))

    # Shared path prefers n2 (priority 2) when both idle
    st = {"n1": _make_status("n1", list(range(8))), "n2": _make_status("n2", list(range(8)))}
    rec = recommend_lane(cfg, st, data_path="/shared-nas/run1")
    assert rec["lane"] == "n2" and rec["num_gpus"] == 4

    # Shared path with --max-fast caps at max_gpus
    rec_fast = recommend_lane(cfg, st, data_path="/shared-nas/run1", max_fast=True)
    assert rec_fast["lane"] == "n2" and rec_fast["num_gpus"] == 4

    # Shared path switches to n1 when n2 is busy (1 free vs 7 free)
    st_busy = {"n1": _make_status("n1", [0, 1, 2, 3, 4, 5, 6]), "n2": _make_status("n2", [7])}
    rec2 = recommend_lane(cfg, st_busy, data_path="/shared-nas/run1")
    assert rec2["lane"] == "n1" and rec2["num_gpus"] == 2

    # Local path prefers n1 unless full -> spillover to n2
    rec_loc = recommend_lane(cfg, st, data_path="/local-data/run1")
    assert rec_loc["lane"] == "n1"
    st_n1_full = {"n1": _make_status("n1", []), "n2": _make_status("n2", [0, 1, 2, 3])}
    rec_spill = recommend_lane(cfg, st_n1_full, data_path="/local-data/run1")
    assert rec_spill["lane"] == "n2" and rec_spill["num_gpus"] == 2

    # Busy node caps requested GPUs to actually free GPUs
    assert choose_gpu_count(l1, _make_status("n1", [5])) == 1


def test_default_lane_switches_when_much_busier() -> None:
    l1 = LaneConfig(name="lane-a", ssh_host="u@n1", shared_priority=1, gpus_idle=4, gpus_busy=2, max_gpus=4)
    l2 = LaneConfig(name="lane-b", ssh_host="u@n2", shared_priority=2, gpus_idle=4, gpus_busy=2, max_gpus=4)
    cfg = CsctlConfig(lanes=[l1, l2], scheduler=SchedulerConfig(default_lane="lane-b"))
    st = {
        "lane-a": _make_status("lane-a", [3, 4, 6, 7]),
        "lane-b": _make_status("lane-b", [1]),
    }
    rec = recommend_lane(cfg, st, data_path=None)
    assert rec["lane"] == "lane-a" and rec["num_gpus"] == 2


def test_query_lane_gpu_via_api_fallback() -> None:
    lane = LaneConfig(name="api-lane", ssh_host="")
    nodes = [
        SimpleNamespace(
            lane="api-lane",
            config=SimpleNamespace(
                gpus=[
                    SimpleNamespace(id=0, mem=16 * 1024 ** 3),
                    SimpleNamespace(id=1, mem=16 * 1024 ** 3),
                    SimpleNamespace(id=2, mem=16 * 1024 ** 3),
                ],
                resource_slots=SimpleNamespace(GPU=[0, 1, 2]),
            ),
        )
    ]
    active_jobs = [
        {"lane": "api-lane", "status": "running", "allocated_gpus": [1]},
        {"lane": "api-lane", "status": "queued", "allocated_gpus": [2]},
    ]
    st = query_lane_gpu_via_api(lane, nodes, active_jobs)
    assert st.ok is True
    assert st.source == "cryosparc_api"
    assert st.total_gpus == 3
    assert st.clean_free_indices == [0, 2]
