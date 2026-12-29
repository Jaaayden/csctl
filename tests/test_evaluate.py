from csctl.evaluate import _build_remote_eval_script, parse_fsc_txt


SAMPLE_FSC_TXT = """  wave_number\tfrequency\tfsc_nomask\tfsc_sphericalmask\tfsc_loosemask\tfsc_resmask\tfsc_autotight\tfsc_autotight_noisesub\tfsc_autotight_noisesub_raw
  Wave Number\tFrequency (1/A)\tNo Mask\tSpherical Mask\tLoose Mask\tRes Mask\tAuto-tight Mask\tAuto-tight Mask, corrected\tAuto-tight Mask, phase randomized (hidden)
  0.5\t0.100\t1.000\t1.000\t1.000\t1.000\t1.000\t1.000\t1.000
  1.5\t0.200\t0.300\t0.400\t0.500\t0.600\t0.700\t0.650\t0.000
  2.5\t0.300\t0.100\t0.200\t0.250\t0.300\t0.400\t0.350\t0.000
  3.5\t0.400\t0.050\t0.080\t0.100\t0.110\t0.100\t0.050\t0.000
"""


def test_parse_fsc_txt_interpolates_all_six_curves() -> None:
    res = parse_fsc_txt(SAMPLE_FSC_TXT)
    assert set(res.keys()) == {"no_mask", "spherical", "loose", "res_mask", "tight", "corrected"}
    # no_mask drops from 0.300 @ 0.200 to 0.100 @ 0.300 -> f_cross = 0.2 + (0.157/0.2)*0.1 = 0.2785 -> 3.59A
    assert res["no_mask"] == "3.59A"
    # Higher curves should give numerically smaller (better) resolution values
    vals = [float(res[k].rstrip("A")) for k in ["no_mask", "spherical", "loose", "res_mask", "tight"]]
    assert vals[0] > vals[1] > vals[2] > vals[3] > vals[4]


def test_remote_eval_script_syntax_and_generic_output() -> None:
    script = _build_remote_eval_script(
        [{"proj_dir": "/tmp/p", "job": "J1"}],
        {"proj_dir": "/tmp/p", "project": "P1", "job": "J2", "cls": 0},
        "/tmp/out",
    )
    compile(script, "<remote_eval>", "exec")
    assert "resample_volume_to_match" in script
    assert "cap_eval_box" in script
    assert "EVAL_MAX_BOX = 96" in script
    assert "read_mrc_meta" in script
    assert '"pairs":' in script
    assert '"cc_orig":' in script and '"cc_mirror":' in script and '"cc_max":' in script
