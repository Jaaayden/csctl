import pytest

from csctl.config import ConfigError, CsctlConfig, DefaultsConfig, GpuSharingConfig, MicroscopePreset
from csctl.pipelines import (
    build_abinit_round_specs,
    build_class2d_specs,
    build_global_ctf_specs,
    build_local_specs,
    build_nu_specs,
    build_preproc_specs,
    build_rbmc_specs,
    build_rebalance_specs,
    build_reextract_specs,
    build_template_pick_specs,
    parse_rbmc_hyperparams,
)


def _base_cfg() -> CsctlConfig:
    return CsctlConfig(
        microscopes={
            "scope_a": MicroscopePreset(name="scope_a", extensions=[".tif", ".tiff"], psize_A=1.0),
        }
    )


def _custom_cfg() -> CsctlConfig:
    return CsctlConfig(
        microscopes={
            "scope_a": MicroscopePreset(name="scope_a", extensions=[".tif", ".tiff"], psize_A=1.0),
        },
        defaults=DefaultsConfig(
            output_f16=True,
            use_junk_detector=True,
            use_denoiser=True,
            template_diam=150.0,
            template_use_ctf=False,
            box_size_pix=200,
            bin_size_pix=100,
            reject_junk_min_dist_A=80.0,
            abinit_init_k=3,
            abinit_batch_target_min=3000,
            abinit_batch_target_max=5000,
            nu_do_dynamic_mask=False,
            nu_refine_scale_min=True,
            nu_online_anisomag=False,
            nu_init_res=10.0,
            nu_init_res_fast=6.0,
            rebalance_reject_by="alignments3D/alpha",
            downstream_mask_output="mask_custom",
            recon_bfactor=0.0,
            rbmc_mem_cache_gb=128.0,
            voltools_fill_holes=True,
            voltools_dilation=2.0,
            voltools_pad=8.0,
            local_use_prior=True,
            local_rot_extent=15.0,
            local_shift_extent=6.0,
            local_recenter=True,
            local_half_map_init=False,
            local_init_res=5.0,
        ),
        class2d_presets={
            "preset_a": {"class2D_K": 64, "class2D_max_res": 6.0},
        },
        gpu_sharing=GpuSharingConfig(
            enabled=True,
            max_jobs_per_gpu=2,
            max_box_pix=120,
            allowed_job_types=["homo_abinit"],
        ),
    )


def test_preproc_neutral_defaults() -> None:
    specs = build_preproc_specs(
        _base_cfg(),
        blob_paths="/shared/*.tiff",
        gainref_path="/shared/gain.mrc",
        microscope="scope_a",
        lane="lane-a",
        num_gpus=2,
        until="abinit",
    )
    types = [s.jtype for s in specs]
    assert types == [
        "import_movies",
        "patch_motion_correction_multi",
        "patch_ctf_estimation_multi",
        "curate_exposures_v2",
        "blob_picker_gpu",
        "inspect_picks_v2",
        "extract_micrographs_cpu_parallel",
        "homo_abinit",
    ]
    assert specs[0].params["psize_A"] == 1.0
    assert specs[2].connections["exposures"] == ("patch_motion", "micrographs")
    assert specs[4].connections["micrographs"] == ("curate", "exposures_accepted")
    assert "bin_size_pix" not in specs[6].params
    assert specs[7].params["abinit_K"] == 1


def test_preproc_optional_junk_and_denoiser() -> None:
    specs = build_preproc_specs(
        _custom_cfg(),
        blob_paths="/shared/*.tiff",
        gainref_path="/shared/gain.mrc",
        microscope="scope_a",
        lane="lane-a",
        num_gpus=2,
        until="abinit",
    )
    types = [s.jtype for s in specs]
    assert types == [
        "import_movies",
        "patch_motion_correction_multi",
        "junk_detector_v1",
        "patch_ctf_estimation_multi",
        "curate_exposures_v2",
        "denoise_train",
        "blob_picker_gpu",
        "inspect_picks_v2",
        "extract_micrographs_cpu_parallel",
        "homo_abinit",
    ]
    assert specs[3].params["use_junk_masks"] is True
    assert specs[5].params["use_junk_masks"] is True
    assert specs[6].params["use_junk_masks"] is True
    assert specs[8].params["reject_junk_picks"] is True
    assert specs[8].params["bin_size_pix"] == 100
    assert specs[9].params["abinit_K"] == 3


def test_preproc_from_existing_micrographs_neutral() -> None:
    specs = build_preproc_specs(
        _base_cfg(),
        micrographs_ref="J2:micrographs",
        lane="lane-a",
        num_gpus=2,
        until="abinit",
    )
    types = [s.jtype for s in specs]
    assert types == [
        "patch_ctf_estimation_multi",
        "curate_exposures_v2",
        "blob_picker_gpu",
        "inspect_picks_v2",
        "extract_micrographs_cpu_parallel",
        "homo_abinit",
    ]
    assert specs[0].connections["exposures"] == ("J2", "micrographs")
    assert specs[0].params["compute_num_gpus"] == 2
    assert specs[2].connections["micrographs"] == ("curate", "exposures_accepted")
    assert specs[5].params["abinit_K"] == 1


def test_preproc_from_existing_micrographs_junk_and_denoiser() -> None:
    specs = build_preproc_specs(
        _custom_cfg(),
        micrographs_ref="J2:micrographs",
        lane="lane-a",
        num_gpus=2,
        until="abinit",
    )
    types = [s.jtype for s in specs]
    assert types == [
        "junk_detector_v1",
        "patch_ctf_estimation_multi",
        "curate_exposures_v2",
        "denoise_train",
        "blob_picker_gpu",
        "inspect_picks_v2",
        "extract_micrographs_cpu_parallel",
        "homo_abinit",
    ]
    assert specs[0].connections["exposures"] == ("J2", "micrographs")
    assert specs[1].connections["exposures"] == ("junk", "exposures")
    assert specs[1].params["use_junk_masks"] is True
    assert specs[3].params["use_junk_masks"] is True
    assert specs[4].params["use_junk_masks"] is True
    assert specs[6].params["reject_junk_picks"] is True


def test_preproc_arg_validation() -> None:
    from csctl.pipelines import submit_preproc

    cfg = _base_cfg()
    with pytest.raises(ValueError):
        build_preproc_specs(cfg, lane="lane-a", num_gpus=2)
    with pytest.raises(ValueError):
        build_preproc_specs(
            cfg,
            micrographs_ref="J2:micrographs",
            blob_paths="/shared/*.tiff",
            lane="lane-a",
            num_gpus=2,
        )
    with pytest.raises(ValueError):
        submit_preproc(cfg, "P1", "W1", lane="lane-a", num_gpus=2)
    with pytest.raises(ValueError):
        submit_preproc(
            cfg,
            "P1",
            "W1",
            micrographs_ref="J2:micrographs",
            data_dir="/shared",
            lane="lane-a",
            num_gpus=2,
        )


def test_class2d_presets_and_overrides() -> None:
    cfg = _custom_cfg()
    s1 = build_class2d_specs(cfg, particles_ref="J1:particles", lane="lane-a", preset="preset_a", num_gpus=2)[0]
    assert s1.params["class2D_K"] == 64
    assert s1.params["class2D_max_res"] == 6.0

    s2 = build_class2d_specs(cfg, particles_ref="J1:particles", lane="lane-a", preset="preset_a", k_classes=32, max_res=8.0)[0]
    assert s2.params["class2D_K"] == 32
    assert s2.params["class2D_max_res"] == 8.0

    with pytest.raises(ConfigError):
        build_class2d_specs(cfg, particles_ref="J1:particles", lane="lane-a", preset="missing")


def test_nu_global_ctf_rebalance_rbmc_local_neutral_and_overrides() -> None:
    base = _base_cfg()
    nu_base = build_nu_specs(base, particles_ref="J1:particles", volume_ref="J2:volume", lane="l")[0]
    assert "do_dynamic_mask" not in nu_base.params
    assert "crg_do_anisomag" not in nu_base.params
    assert nu_base.params["refine_ctf_global_refine"] is False

    gctf_base = build_global_ctf_specs(base, nu_job="J10", ref_volume="J2:volume", mode="anisomag", lane="l", followup="recon")
    assert gctf_base[0].connections["mask"] == ("J10", "mask")
    assert gctf_base[0].slots_override == {}
    assert "refine_override_filter_bfactor" not in gctf_base[1].params

    rbmc_base = build_rbmc_specs(base, micrographs_ref="J3:micrographs", nu_job="J10", lane="l", num_gpus=1)
    assert len(rbmc_base) == 1
    assert rbmc_base[0].connections["mask_0"] == ("J10", "mask")
    assert "max_processing_stage" not in rbmc_base[0].params
    assert "override_h1" not in rbmc_base[0].params

    cfg = _custom_cfg()
    nu = build_nu_specs(cfg, particles_ref="J1:particles", volume_ref="J2:volume", lane="l", online_ctf="full")[0]
    assert nu.params["do_dynamic_mask"] is False
    assert nu.params["refine_scale_min"] is True
    assert nu.params["crg_do_anisomag"] is False
    assert nu.params["crg_do_tetrafoil"] is True

    reb = build_rebalance_specs(cfg, nu_job="J10", ref_volume="J2:volume", lane="l")
    assert reb[0].jtype == "rebalance_3D"
    assert reb[0].params["rebalance3D_reject_by"] == "alignments3D/alpha"
    assert reb[1].params["crg_do_anisomag"] is False

    gctf = build_global_ctf_specs(cfg, nu_job="J10", ref_volume="J2:volume", mode="both", lane="l", followup="recon")
    assert len(gctf) == 4
    assert gctf[0].connections["mask"] == ("J10", "mask_custom")
    assert gctf[0].slots_override == {"mask": [("mask", "mask_custom")]}
    assert gctf[3].params["refine_override_filter_bfactor"] == 0.0

    rbmc = build_rbmc_specs(
        cfg,
        micrographs_ref="J3:micrographs",
        nu_job="J10",
        lane="l",
        num_gpus=2,
        max_stage=3,
        hyperparams_from="J11",
        h1=0.01,
        h2=100.0,
        h3=0.001,
        h1_scale=0.5,
    )
    assert rbmc[0].connections["mask_0"] == ("J10", "mask_custom")
    assert rbmc[0].connections["hyperparameters"] == ("J11", "hyperparameters")
    assert rbmc[0].params["max_processing_stage"] == 3
    assert rbmc[0].params["override_h1"] == pytest.approx(0.005)
    assert rbmc[0].params["override_h2"] == pytest.approx(100.0)
    assert rbmc[0].params["override_h3"] == pytest.approx(0.001)

    reext = build_reextract_specs(cfg, micrographs_ref="J3:micrographs", particles_ref="J4:particles", lane="l")
    assert reext[0].jtype == "remove_duplicate_particles"
    assert reext[1].params["do_recenter"] is True

    with pytest.raises(ValueError):
        build_template_pick_specs(base, micrographs_ref="J3:exposures", volume_ref="J2:volume", templates_ref=None, lane="l")

    tpl = build_template_pick_specs(cfg, micrographs_ref="J3:exposures", volume_ref="J2:volume", templates_ref=None, lane="l")
    assert [s.jtype for s in tpl] == ["create_templates", "template_picker_gpu", "inspect_picks_v2", "extract_micrographs_cpu_parallel"]
    assert tpl[1].params["use_ctf"] is False

    loc = build_local_specs(cfg, nu_job="J10", mask_ref="J12:mask", lane="l", threshold=0.25)
    assert [s.jtype for s in loc] == ["volume_tools", "new_local_refine"]
    assert loc[0].params["threshold"] == 0.25
    assert loc[1].params["half_map_init"] is False
    assert loc[1].params["refine_res_init"] == 5.0


def test_parse_rbmc_hyperparams() -> None:
    logs = ["Best hyperparameters: spatial prior strength 0.01, spatial correlation distance 100.0, acceleration prior strength 0.001"]
    h1, h2, h3 = parse_rbmc_hyperparams(logs)
    assert h1 == pytest.approx(0.01)
    assert h2 == pytest.approx(100.0)
    assert h3 == pytest.approx(0.001)


def test_abinit_split_remainder_and_gpu_sharing() -> None:
    cfg = _custom_cfg()
    multi = "J1:particles_class_0,J2:particles_class_1"
    specs = build_abinit_round_specs(
        cfg,
        particles_ref=multi,
        total_particles=12_346,
        k_classes=3,
        init_res=20.0,
        max_res=10.0,
        radwn_step=0.02,
        lane="l",
        clean_gpus=[0, 1, 2, 3],
        box_pix=100,
    )
    split = specs[0]
    assert split.jtype == "particle_sets"
    assert split.connections["particles_A"] == [("J1", "particles_class_0"), ("J2", "particles_class_1")]
    assert split.params["set_split_num"] == 3
    assert specs[1].connections["particles"] == [("split", "split_0"), ("split", "remainder")]
    assert specs[2].connections["particles"] == ("split", "split_1")
    assert [s.target_gpus for s in specs if s.jtype == "homo_abinit"] == [[0], [1], [2]]

    # Packing when batches exceed free GPUs
    s_pack = build_abinit_round_specs(
        cfg,
        particles_ref="J1:particles",
        total_particles=25_000,
        k_classes=3,
        lane="l",
        clean_gpus=[1, 3],
        box_pix=100,
    )
    ab_pack = [s.target_gpus for s in s_pack if s.jtype == "homo_abinit"]
    assert len(ab_pack) == 5
    assert ab_pack[:4] == [[1], [3], [1], [3]]
    assert ab_pack[4] is None

    # Box above max_box_pix disables packing
    s_large = build_abinit_round_specs(
        cfg,
        particles_ref="J1:particles",
        total_particles=25_000,
        k_classes=3,
        lane="l",
        clean_gpus=[1, 3],
        box_pix=200,
    )
    assert all(s.target_gpus is None for s in s_large if s.jtype == "homo_abinit")

    # --no-pack disables packing
    s_nopack = build_abinit_round_specs(
        cfg,
        particles_ref="J1:particles",
        total_particles=25_000,
        k_classes=3,
        lane="l",
        clean_gpus=[1, 3],
        box_pix=100,
        no_pack=True,
    )
    assert all(s.target_gpus is None for s in s_nopack if s.jtype == "homo_abinit")

    # Explicit num_splits works even when auto-split threshold is 0
    s_exp = build_abinit_round_specs(
        _base_cfg(),
        particles_ref="J1:particles",
        total_particles=1000,
        num_splits=2,
        lane="l",
    )
    assert s_exp[0].jtype == "particle_sets"
    assert s_exp[0].params["set_split_num"] == 2
