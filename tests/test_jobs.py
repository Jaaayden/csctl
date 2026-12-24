from types import SimpleNamespace

from csctl.config import CsctlConfig
from csctl.jobs import (
    clear_intermediate,
    job_apply_blueprint,
    job_clear,
    job_clone,
    job_clone_chain,
    job_info,
    job_kill,
    job_logs,
    job_queue,
    job_restart,
    job_set_final,
    job_type_spec,
    list_blueprints,
    list_job_types,
    list_workflows,
)
from csctl.pipelines import build_generic_job_specs, parse_param_value


def test_parse_param_value_types() -> None:
    assert parse_param_value("true") is True
    assert parse_param_value("False") is False
    assert parse_param_value("null") is None
    assert parse_param_value("42") == 42
    assert parse_param_value("3.5") == 3.5
    assert parse_param_value("[1, 2, 3]") == [1, 2, 3]
    assert parse_param_value('{"a": 1}') == {"a": 1}
    assert parse_param_value("plain_text") == "plain_text"


def test_build_generic_job_specs_multi_input_slots_and_params() -> None:
    cfg = CsctlConfig()
    specs = build_generic_job_specs(
        cfg,
        job_type="hetero_refine",
        inputs=["particles=J1:particles", "volume=J2:volume", "volume=J3:volume,J4:volume"],
        slots=["mask=mask:custom_mask"],
        params=["refine_num_classes=3", "compute_use_ssd=true", "title_note=demo"],
        lane="lane-a",
        target_gpus=[0, 2],
        oversubscribe_gpus=True,
        title="Custom Hetero",
    )
    assert len(specs) == 1
    s = specs[0]
    assert s.jtype == "hetero_refine"
    assert s.connections["particles"] == ("J1", "particles")
    assert s.connections["volume"] == [("J2", "volume"), ("J3", "volume"), ("J4", "volume")]
    assert s.slots_override == {"mask": [("mask", "custom_mask")]}
    assert s.params == {"refine_num_classes": 3, "compute_use_ssd": True, "title_note": "demo"}
    assert s.target_gpus == [0, 2]
    assert s.oversubscribe_gpus is True


def test_job_lifecycle_dry_runs() -> None:
    cfg = CsctlConfig()
    assert job_kill(cfg, "p1", "j1", dry_run=True)["action"] == "kill"
    assert job_clear(cfg, "p1", "j1", descendants=True, dry_run=True)["descendants"] is True
    assert job_restart(cfg, "p1", "j1", dry_run=True)["action"] == "restart"
    assert job_clone(cfg, "p1", "j1", workspace_uid="w2", dry_run=True)["workspace"] == "W2"
    assert job_clone_chain(cfg, "p1", "j1", "j4", new_workspace_title="copy", dry_run=True)["new_workspace_title"] == "copy"
    assert job_queue(cfg, "p1", "j1", lane="l1", gpus=[1], dry_run=True)["gpus"] == [1]
    assert job_set_final(cfg, "p1", "j1", final=False, dry_run=True)["final"] is False
    assert clear_intermediate(cfg, "p1", dry_run=True)["job"] is None
    assert job_apply_blueprint(cfg, "p1", "j1", "bp1", dry_run=True)["blueprint_id"] == "bp1"


def test_job_info_logs_specs_workflows_blueprints(monkeypatch) -> None:
    fake_job = SimpleNamespace(
        uid="J5",
        type="homo_abinit",
        status="completed",
        model=SimpleNamespace(
            title="Test Job",
            started_at=None,
            completed_at=None,
            queued_to_lane="node-a",
            queued_to_hostname="host-a",
            resources_allocated=SimpleNamespace(lane="node-a", hostname="host-a", slots=SimpleNamespace(GPU=[0])),
            is_final_result=True,
            job_dir_size=10 * 1024 * 1024,
            intermediate_results_size_bytes=2 * 1024 * 1024,
            spec=SimpleNamespace(
                inputs=SimpleNamespace(root={"particles": SimpleNamespace(connections=[SimpleNamespace(job_uid="J1", output="particles")])}),
                outputs=SimpleNamespace(root={"volume": SimpleNamespace(num_items=1)}),
                params=SimpleNamespace(model_dump=lambda: {"abinit_K": 2, "unused": None}),
            ),
            errors_run=[],
            build_errors=[],
        ),
    )
    reg_spec = {
        "type": "homo_abinit",
        "category": "reconstruction",
        "title": "Ab-Initio Reconstruction",
        "interactive": False,
        "hidden": False,
        "description": "Demo",
        "inputs": {"particles": {}},
        "outputs": {"volume": {}},
        "params": {"abinit_K": {"type": "integer", "default": 1, "title": "Classes"}},
    }
    fake_cs = SimpleNamespace(
        find_job=lambda _p, _j: fake_job,
        find_projects=lambda: [SimpleNamespace(uid="P1")],
        api=SimpleNamespace(
            jobs=SimpleNamespace(
                find_ancestor_uids=lambda _p, _j: ["J1"],
                find_descendant_uids=lambda _p, _j: ["J6"],
                get_log=lambda _p, _j: "line1\nline2\nline3\n",
                get_event_logs=lambda _p, _j: [
                    SimpleNamespace(created_at="2026-01-01T00:00:00", type="text", text="ok"),
                    SimpleNamespace(created_at="2026-01-01T00:01:00", type="error", text="boom"),
                ],
                get_types=lambda: ["homo_abinit"],
            ),
            projects=SimpleNamespace(get_job_register=lambda _p: {"specs": [reg_spec]}),
            workflows=SimpleNamespace(
                find=lambda: [
                    {"id": "wf1", "title": "WF1", "category": "Default", "pinned": False, "description": ""},
                ]
            ),
            blueprints=SimpleNamespace(find=lambda **kw: [{"id": "bp1", "title": "BP1", "jobType": "homo_abinit", "pinned": False}]),
        ),
    )
    monkeypatch.setattr("csctl.jobs.connect_cryosparc", lambda *a, **kw: fake_cs)
    cfg = CsctlConfig()

    info = job_info(cfg, "p1", "j5")
    assert info["allocated_gpus"] == [0]
    assert info["params"] == {"abinit_K": 2}
    assert info["ancestors"] == ["J1"] and info["descendants"] == ["J6"]

    raw = job_logs(cfg, "p1", "j5", raw=True, tail=2)
    assert raw["lines"] == ["line2", "line3"]

    evs = job_logs(cfg, "p1", "j5", level="error")
    assert len(evs["events"]) == 1 and evs["events"][0]["text"] == "boom"

    jt = list_job_types(cfg, category="reconstruction")
    assert jt["count"] == 1 and jt["job_types"][0]["type"] == "homo_abinit"

    sp = job_type_spec(cfg, "homo_abinit")
    assert sp["params"]["abinit_K"]["default"] == 1

    wfs = list_workflows(cfg)
    assert wfs["count"] == 1 and wfs["workflows"][0]["id"] == "wf1"

    bps = list_blueprints(cfg, job_type="homo_abinit")
    assert bps["count"] == 1 and bps["blueprints"][0]["id"] == "bp1"


def test_job_info_serializes_run_errors(monkeypatch):
    import json
    from types import SimpleNamespace
    from csctl.config import CsctlConfig, InstanceConfig
    from csctl.jobs import job_info

    class FakeRunError:
        def __init__(self, message: str, warning: bool = False):
            self.message = message
            self.warning = warning

        def model_dump(self, mode: str = "json"):
            return {"message": self.message, "warning": self.warning}

    cfg = CsctlConfig(instance=InstanceConfig(base_url="http://127.0.0.1:39000"))
    fake_model = SimpleNamespace(
        title="RBMC",
        queued_to_lane="laneA",
        queued_to_hostname="hostA",
        resources_allocated=None,
        started_at=None,
        completed_at=None,
        is_final_result=False,
        job_dir_size_bytes=0,
        intermediate_size_bytes=0,
        input_slot_groups=[],
        output_result_groups=[],
        params_spec={},
        parents=[],
        children=[],
        errors_run=[FakeRunError("Removing 40 particles", warning=True)],
        build_errors=[],
    )
    fake_job = SimpleNamespace(uid="J99", type="reference_motion_correction", status="running", model=fake_model)
    monkeypatch.setattr(
        "csctl.jobs.connect_cryosparc",
        lambda _cfg: SimpleNamespace(find_job=lambda _p, _j: fake_job),
    )
    info = job_info(cfg, "P1", "J99")
    encoded = json.dumps(info)
    assert '"Removing 40 particles"' in encoded
    assert info["errors_run"] == [{"message": "Removing 40 particles", "warning": True}]
