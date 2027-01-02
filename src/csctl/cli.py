"""Command-line interface for csctl."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from csctl import __version__
from csctl.client import (
    connect_cryosparc,
    inspect_auth_session,
    resolve_login_expires,
    resolve_remote_python,
    ssh_run,
)
from csctl.config import ConfigError, CsctlConfig, init_config, load_config, mask_secret, mask_url
from csctl.evaluate import compare_nu, eval_abinit, format_nu_comparison
from csctl.export import export_project, format_export_markdown
from csctl.gpu import format_cluster_text, inspect_cluster, query_lane_gpu, query_lane_gpu_via_api
from csctl.interactive import curate_apply, curate_summary, inspect_apply, inspect_summary
from csctl.jobs import (
    clear_intermediate,
    create_project,
    create_workspace,
    format_blueprints_text,
    format_job_info_text,
    format_job_logs_text,
    format_job_spec_text,
    format_job_types_text,
    format_projects_text,
    format_workflows_text,
    format_workspaces_text,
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
    list_projects,
    list_workflows,
    list_workspaces,
)
from csctl.notify import send_notification
from csctl.pipelines import (
    _execute_specs,
    build_class2d_specs,
    build_exp_split_specs,
    build_generic_job_specs,
    build_global_ctf_specs,
    build_local_specs,
    build_nu_specs,
    build_rebalance_specs,
    build_reextract_specs,
    build_template_pick_specs,
    project_init,
    submit_abinit_round,
    submit_preproc,
    submit_rbmc,
)
from csctl.watch import extract_job_progress, format_duration, run_watch, run_watch_copy


def _print_out(data: Any, as_json: bool, text_fallback: str | None = None) -> None:
    if as_json or text_fallback is None:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(text_fallback)


def _cmd_init(args: argparse.Namespace) -> int:
    path = init_config(args.config, overwrite=args.force)
    _print_out({"created": str(path)}, args.json, f"Created config template: {path}")
    return 0


def _cmd_login(args: argparse.Namespace) -> int:
    from cryosparc import cli as cs_cli

    expires_in = resolve_login_expires(days=args.days, expires=args.expires)
    url = args.url
    email = args.email
    if not url or not email:
        cfg = load_config(args.config, allow_missing=True)
        if not url and cfg.source_path:
            url = cfg.instance.base_url
        if not email and cfg.source_path and cfg.instance.email:
            email = cfg.instance.email
    ns = argparse.Namespace(url=url, email=email, password=None, expires=expires_in)
    cs_cli.login(ns)
    return 0


def _format_auth_line(auth_info: dict[str, Any]) -> str:
    source = auth_info.get("source")
    expires_at = auth_info.get("expires_at")
    exp_date = expires_at[:10] if isinstance(expires_at, str) and len(expires_at) >= 10 else ""
    if source == "cached_token":
        if auth_info.get("expired"):
            return f"- auth: token EXPIRED ({exp_date}) — run 'csctl login' to renew (default 365 days)"
        days_rem = auth_info.get("days_remaining")
        line = f"- auth: token expires in {days_rem}d ({exp_date})"
        if auth_info.get("expiring_soon"):
            line += " [EXPIRING SOON — run 'csctl login' to renew for 365 days]"
        return line
    if source in ("config_password", "env_password", "config_license"):
        return f"- auth: {source} (no token expiry)"
    return "- auth: no cached token — run 'csctl login'"


def _cmd_doctor(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    auth_info = inspect_auth_session(cfg.instance)
    report: dict[str, Any] = {
        "version": __version__,
        "config_path": str(cfg.source_path),
        "instance_url": cfg.instance.base_url,
        "lang": cfg.ui.lang,
        "notify": {
            "provider": cfg.notify.provider,
            "group": cfg.notify.bark_group,
            "endpoint": mask_url(cfg.notify.bark_url if cfg.notify.provider == "bark" else cfg.notify.webhook_url),
        },
        "microscopes": sorted(cfg.microscopes.keys()),
        "disabled_lanes": cfg.scheduler.disabled_lanes,
        "auth_session": auth_info,
        "cryosparc_api": {},
        "lanes": [],
    }
    ok = True
    cs_client: Any = None
    worker_bins: dict[str, str] = {}
    api_nodes: list[Any] = []
    api_active: list[dict[str, Any]] = []
    try:
        cs_client = connect_cryosparc(cfg.instance, timeout=min(cfg.instance.timeout, 15))
        lanes_api = [l.name for l in cs_client.get_lanes()]
        for tgt in cs_client.get_targets():
            t_lane = getattr(tgt, "lane", None)
            t_wbin = getattr(tgt, "worker_bin_path", None)
            if t_lane and t_wbin and t_lane not in worker_bins:
                worker_bins[str(t_lane)] = str(t_wbin)
        report["cryosparc_api"] = {"ok": True, "lanes": lanes_api}
    except Exception as exc:
        ok = False
        report["cryosparc_api"] = {"ok": False, "error": mask_secret(str(exc))}

    for lane in cfg.lanes:
        disabled = lane.name in cfg.scheduler.disabled_lanes
        if not lane.ssh_host:
            if cs_client is not None:
                if not api_nodes:
                    try:
                        api_nodes = list(cs_client.api.resources.find_nodes())
                    except Exception:
                        api_nodes = []
                if not api_active:
                    try:
                        from csctl.gpu import _fetch_active_cs_jobs_with_client

                        api_active = _fetch_active_cs_jobs_with_client(cs_client)
                    except Exception:
                        api_active = []
                st = query_lane_gpu_via_api(lane, api_nodes, api_active)
            else:
                from csctl.gpu import LaneStatus

                st = LaneStatus(name=lane.name, ssh_host="", ok=False, error="CryoSPARC API unavailable", source="cryosparc_api")
            entry: dict[str, Any] = {
                "name": lane.name,
                "ssh_host": "",
                "mode": "api-only",
                "disabled": disabled,
                "ssh_gpu_ok": st.ok,
                "free_gpus": st.free_count if st.ok else None,
                "total_gpus": st.total_gpus if st.ok else None,
            }
            if not st.ok:
                entry["error"] = mask_secret(st.error)
                if not disabled:
                    ok = False
            report["lanes"].append(entry)
            continue

        st = query_lane_gpu(lane, timeout=15)
        entry = {
            "name": lane.name,
            "ssh_host": lane.ssh_host,
            "mode": "ssh+api",
            "disabled": disabled,
            "ssh_gpu_ok": st.ok,
            "free_gpus": st.free_count if st.ok else None,
            "total_gpus": st.total_gpus if st.ok else None,
        }
        if not st.ok:
            entry["error"] = mask_secret(st.error)
            if not disabled:
                ok = False
        else:
            rpy = resolve_remote_python(lane, worker_bin_path=worker_bins.get(lane.name))
            chk = ssh_run(
                lane.ssh_host,
                f"'{rpy}' -c 'import numpy, scipy, matplotlib, PIL; print(\"OK\")'",
                timeout=15,
            )
            entry["remote_python"] = rpy
            entry["remote_python_ok"] = chk.returncode == 0
            if chk.returncode != 0:
                ok = False
                entry["remote_python_error"] = mask_secret((chk.stderr or chk.stdout).strip()[:160])
        report["lanes"].append(entry)

    report["ok"] = ok
    lines = [
        f"csctl {__version__} doctor | ok={ok}",
        f"- config: {report['config_path']} (lang={report['lang']})",
        f"- api: {'OK' if report['cryosparc_api'].get('ok') else 'FAIL'} ({report['cryosparc_api'].get('lanes') or report['cryosparc_api'].get('error')})",
        _format_auth_line(auth_info),
        f"- notify: {report['notify']['provider']} group={report['notify']['group']} ({report['notify']['endpoint'] or 'unset'})",
        f"- microscopes: {', '.join(report['microscopes']) or 'none'}",
    ]
    for l in report["lanes"]:
        tag = " [disabled]" if l["disabled"] else ""
        if l.get("mode") == "api-only":
            if l["ssh_gpu_ok"]:
                lines.append(f"- lane {l['name']}{tag}: {l['free_gpus']}/{l['total_gpus']} free | mode=api-only")
            else:
                lines.append(f"- lane {l['name']}{tag}: API-ONLY FAIL ({l.get('error','')})")
        elif l["ssh_gpu_ok"]:
            py_s = "py=OK" if l.get("remote_python_ok") else f"py=FAIL({l.get('remote_python_error','')})"
            lines.append(f"- lane {l['name']}{tag}: {l['free_gpus']}/{l['total_gpus']} free | {py_s}")
        else:
            lines.append(f"- lane {l['name']}{tag}: SSH FAIL ({l.get('error','')})")
    _print_out(report, args.json, "\n".join(lines))
    return 0 if ok else 1


def _cmd_gpu(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    info = inspect_cluster(
        cfg,
        data_path=args.data_path,
        max_fast=args.max_fast,
        include_jobs=not args.no_jobs,
    )
    _print_out(info, args.json, format_cluster_text(info))
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    cs = connect_cryosparc(cfg.instance)
    proj = cs.find_project(args.project.upper())
    if args.jobs:
        uids = [j.strip().upper() for j in args.jobs.split(",") if j.strip()]
        jobs = [proj.find_job(u) for u in uids]
    else:
        all_j = sorted(list(proj.find_jobs()), key=lambda x: int(x.uid[1:]))
        jobs = all_j[-args.last :]
    rows = [extract_job_progress(cs, proj.uid, j, fetch_tail=True) for j in jobs]
    lines = [f"Project {proj.uid} ({len(rows)} jobs):"]
    for r in rows:
        prog = f" {r['done']}/{r['total']}" if (r.get("done") is not None and r.get("total")) else ""
        lines.append(
            f"- {r['job']:4s} {r['type']:30s} {r['status']:10s} @{r.get('lane') or '-':8s} "
            f"dur={format_duration(r.get('duration_s'))}{prog} | {r.get('last_msg', '')[:70]}"
        )
    _print_out({"project": proj.uid, "jobs": rows}, args.json, "\n".join(lines))
    return 0


def _cmd_watch(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    jobs = [j.strip() for j in args.jobs.split(",") if j.strip()]
    manual = {j.strip() for j in args.manual_jobs.split(",") if j.strip()} if args.manual_jobs else set()
    return run_watch(
        cfg,
        args.project,
        jobs,
        workspace_uid=args.workspace,
        manual_jobs=manual,
        poll_interval=args.poll_interval,
        stall_minutes=args.stall_minutes,
        queue_stall_minutes=args.queue_stall_minutes,
        max_net_errors=args.max_net_errors,
        max_wait_sec=args.max_wait,
        heartbeat_sec=args.heartbeat,
        bark_progress=False if args.no_bark_progress else None,
        bark_done=not args.no_bark_done,
        bark_on_fail=True if args.bark_on_fail else None,
        bark_on_disconnect=True if args.bark_on_disconnect else None,
        no_awake=args.no_awake,
        status_md_path=Path(args.status_md) if args.status_md else None,
        lang=args.lang,
    )


def _cmd_watch_copy(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    return run_watch_copy(
        cfg,
        args.dir,
        args.expected,
        microscope=args.microscope,
        ssh_lane=args.ssh_lane,
        poll_interval=args.poll_interval,
        stable_exact_sec=args.stable_exact,
        stable_near_sec=args.stable_near,
        stall_minutes=args.stall_minutes,
        max_net_errors=args.max_net_errors,
        max_wait_sec=args.max_wait,
        bark_done=not args.no_bark_done,
        bark_on_stall=not args.no_bark_stall,
        no_awake=args.no_awake,
        lang=args.lang,
    )


def _cmd_notify(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    ok, msg = send_notification(cfg.notify, args.title, args.body, group=args.group)
    _print_out({"ok": ok, "detail": msg}, args.json, msg)
    return 0 if ok else 1


def _cmd_project_init(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    res = project_init(cfg, args.project, dry_run=args.dry_run)
    _print_out(res, args.json)
    return 0


def _auto_lane_gpus(cfg: CsctlConfig, data_path: str | None, lane: str | None, gpus: int | None, max_fast: bool) -> tuple[str, int]:
    if lane and gpus is not None:
        return lane, gpus
    info = inspect_cluster(cfg, data_path=data_path, max_fast=max_fast, include_jobs=False)
    rec = info["recommendation"]
    chosen_lane = lane or rec["lane"]
    chosen_gpus = gpus if gpus is not None else max(1, int(rec["num_gpus"] or 1))
    return chosen_lane, chosen_gpus


def _cmd_submit(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    sub = args.submit_cmd

    if sub == "preproc":
        if args.dry_run and (args.lane and args.gpus is not None):
            ln, ng = args.lane, args.gpus
        else:
            ln, ng = _auto_lane_gpus(cfg, args.data_dir, args.lane, args.gpus, args.max_fast)
        res = submit_preproc(
            cfg, args.project, args.workspace,
            data_dir=args.data_dir, microscope=args.microscope,
            micrographs_ref=args.micrographs, lane=ln, num_gpus=ng,
            until=args.until, blob_paths=args.blob_paths, gainref_path=args.gainref,
            blob_diam_min=args.diam_min, blob_diam_max=args.diam_max, dry_run=args.dry_run,
        )
    elif sub == "template-pick":
        ln, _ = (args.lane, 1) if (args.dry_run and args.lane) else _auto_lane_gpus(cfg, None, args.lane, 1, False)
        specs = build_template_pick_specs(
            cfg, micrographs_ref=args.micrographs, volume_ref=args.volume,
            templates_ref=args.templates, lane=ln, diameter=args.diameter,
            with_extract=not args.no_extract,
        )
        res = _execute_specs(cfg, args.project, args.workspace, specs, dry_run=args.dry_run)
    elif sub == "abinit-round":
        clean_gpus: list[int] | None = None
        if args.dry_run and args.lane and args.no_pack:
            ln = args.lane
        else:
            info = inspect_cluster(cfg, data_path=None, max_fast=True, include_jobs=False)
            ln = args.lane or info["recommendation"]["lane"]
            for l_entry in info["lanes"]:
                if l_entry["name"] == ln and l_entry["ok"]:
                    clean_gpus = list(l_entry["clean_free_indices"])
                    break
        res = submit_abinit_round(
            cfg, args.project, args.workspace,
            particles_ref=args.particles, k_classes=args.k,
            init_res=args.init_res, max_res=args.max_res, radwn_step=args.step,
            num_splits=args.splits,
            lane=ln, total_particles=args.total_particles, no_split=args.no_split,
            round_label=args.label, clean_gpus=clean_gpus,
            box_pix=args.box_pix, pack_per_gpu=args.pack_per_gpu, no_pack=args.no_pack,
            dry_run=args.dry_run,
        )
    elif sub == "reextract":
        ln, _ = (args.lane, 1) if (args.dry_run and args.lane) else _auto_lane_gpus(cfg, None, args.lane, 1, False)
        specs = build_reextract_specs(
            cfg, micrographs_ref=args.micrographs, particles_ref=args.particles,
            lane=ln, box_size=args.box_size, dedup=not args.no_dedup,
            recenter=not args.no_recenter,
        )
        res = _execute_specs(cfg, args.project, args.workspace, specs, dry_run=args.dry_run)
    elif sub == "class2d":
        ln, ng = (args.lane, args.gpus or 1) if (args.dry_run and args.lane) else _auto_lane_gpus(cfg, None, args.lane, args.gpus, False)
        specs = build_class2d_specs(
            cfg, particles_ref=args.particles, lane=ln,
            preset=args.preset, k_classes=args.k, max_res=args.max_res, num_gpus=ng,
        )
        res = _execute_specs(cfg, args.project, args.workspace, specs, dry_run=args.dry_run)
    elif sub == "nu":
        ln, _ = (args.lane, 1) if (args.dry_run and args.lane) else _auto_lane_gpus(cfg, None, args.lane, 1, False)
        specs = build_nu_specs(
            cfg, particles_ref=args.particles, volume_ref=args.volume,
            lane=ln, init_res=args.init_res, online_ctf=args.online_ctf,
            title=args.title or "Non-uniform Refinement",
        )
        res = _execute_specs(cfg, args.project, args.workspace, specs, dry_run=args.dry_run)
    elif sub == "rebalance":
        ln, _ = (args.lane, 1) if (args.dry_run and args.lane) else _auto_lane_gpus(cfg, None, args.lane, 1, False)
        specs = build_rebalance_specs(
            cfg, nu_job=args.nu_job, ref_volume=args.ref_volume,
            lane=ln, reject_by=args.reject_by, init_res=args.init_res, online_ctf=args.online_ctf,
        )
        res = _execute_specs(cfg, args.project, args.workspace, specs, dry_run=args.dry_run)
    elif sub == "global-ctf":
        ln, _ = (args.lane, 1) if (args.dry_run and args.lane) else _auto_lane_gpus(cfg, None, args.lane, 1, False)
        specs = build_global_ctf_specs(
            cfg, nu_job=args.nu_job, ref_volume=args.ref_volume,
            mode=args.mode, lane=ln, followup=args.followup,
            mask_output=args.mask_output, recon_bfactor=args.recon_bfactor,
        )
        res = _execute_specs(cfg, args.project, args.workspace, specs, dry_run=args.dry_run)
    elif sub == "exp-split":
        ln, _ = (args.lane, 1) if (args.dry_run and args.lane) else _auto_lane_gpus(cfg, None, args.lane, 1, False)
        specs = build_exp_split_specs(cfg, exposures_ref=args.exposures, lane=ln)
        res = _execute_specs(cfg, args.project, args.workspace, specs, dry_run=args.dry_run)
    elif sub == "rbmc":
        ln, ng = (args.lane, args.gpus or 1) if (args.dry_run and args.lane) else _auto_lane_gpus(cfg, None, args.lane, args.gpus, args.max_fast)
        res = submit_rbmc(
            cfg, args.project, args.workspace,
            micrographs_ref=args.micrographs, nu_job=args.nu_job,
            lane=ln, num_gpus=ng, max_stage=args.max_stage,
            hyperparams_from=args.hyperparams_from,
            read_hyperparams=args.read_hyperparams,
            h1=args.h1, h2=args.h2, h3=args.h3, h1_scale=args.h1_scale,
            box_size=args.box_size, mem_cache_gb=args.mem_cache_gb,
            mask_output=args.mask_output, title=args.title,
            dry_run=args.dry_run,
        )
    elif sub == "local":
        ln, _ = (args.lane, 1) if (args.dry_run and args.lane) else _auto_lane_gpus(cfg, None, args.lane, 1, False)
        specs = build_local_specs(
            cfg, nu_job=args.nu_job, mask_ref=args.mask, lane=ln,
            mask_in_type=args.mask_in_type, threshold=args.threshold,
            dilation=args.dilation, pad=args.pad,
            rot_extent=args.rot_extent, shift_extent=args.shift_extent,
            init_res=args.init_res, skip_voltools=args.skip_voltools,
        )
        res = _execute_specs(cfg, args.project, args.workspace, specs, dry_run=args.dry_run)
    elif sub == "job":
        gpu_list = [int(x.strip()) for x in args.gpus.split(",") if x.strip()] if args.gpus else None
        specs = build_generic_job_specs(
            cfg,
            job_type=args.type,
            inputs=args.inputs or (),
            slots=args.slots or (),
            params=args.params or (),
            lane=args.lane,
            target_gpus=gpu_list,
            oversubscribe_gpus=args.oversubscribe,
            interactive=args.interactive,
            title=args.title or "",
        )
        res = _execute_specs(cfg, args.project, args.workspace, specs, dry_run=args.dry_run)
    else:
        raise ValueError(f"Unknown submit subcommand: {sub}")

    _print_out(res, True)
    return 0


def _cmd_curate(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    if args.curate_cmd == "summary":
        res = curate_summary(cfg, args.project, args.job)
    else:
        parsed: list[tuple[str, float, float]] = []
        for item in args.threshold:
            parts = item.split(":")
            if len(parts) != 3:
                raise ValueError(f"Invalid --threshold {item!r}; expected field:min:max")
            parsed.append((parts[0], float(parts[1]), float(parts[2])))
        res = curate_apply(
            cfg, args.project, args.job, parsed,
            max_reject_pct=args.max_reject_pct, force=args.force,
        )
    _print_out(res, True)
    return 0 if res.get("applied", True) else 2


def _parse_float_list(raw: str | None) -> list[float] | None:
    if raw is None or not raw.strip():
        return None
    parts = [x.strip() for x in raw.split(",") if x.strip()]
    if not parts:
        return None
    return [float(x) for x in parts]


def _cmd_inspect(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    if args.inspect_cmd == "summary":
        res = inspect_summary(
            cfg,
            args.project,
            args.job,
            out_dir=args.out_dir,
            n_mics=args.n_mics,
            stats_mics=args.stats_mics,
            ncc_min=args.ncc_min,
            power_mins=_parse_float_list(args.power_mins),
            power_max=args.power_max,
            ssh_lane=args.ssh_lane,
        )
    else:
        res = inspect_apply(
            cfg, args.project, args.job,
            ncc_min=args.ncc_min, power_min=args.power_min, power_max=args.power_max,
        )
    _print_out(res, True)
    return 0


def _cmd_eval(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    jobs = [j.strip() for j in args.jobs.split(",") if j.strip()]
    if args.eval_cmd == "abinit":
        res = eval_abinit(cfg, args.project, jobs, ref_spec=args.ref, out_dir=args.out_dir, ssh_lane=args.ssh_lane)
        _print_out(res, True)
    else:
        res = compare_nu(cfg, args.project, jobs)
        _print_out(res, args.json, format_nu_comparison(res))
    return 0


def _cmd_projects(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    if args.proj_cmd == "list":
        res = list_projects(cfg)
        _print_out(res, args.json, format_projects_text(res))
    else:
        res = create_project(cfg, args.parent_path, args.title, desc=args.desc, dry_run=args.dry_run)
        _print_out(res, True)
    return 0


def _cmd_workspaces(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    if args.ws_cmd == "list":
        res = list_workspaces(cfg, args.project)
        _print_out(res, args.json, format_workspaces_text(res))
    else:
        res = create_workspace(cfg, args.project, args.title, desc=args.desc, dry_run=args.dry_run)
        _print_out(res, True)
    return 0


def _cmd_job(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    sub = args.job_cmd
    if sub == "info":
        res = job_info(cfg, args.project, args.job)
        _print_out(res, args.json, format_job_info_text(res))
    elif sub == "logs":
        res = job_logs(cfg, args.project, args.job, raw=args.raw, tail=args.tail, level=args.level)
        _print_out(res, args.json, format_job_logs_text(res))
    elif sub == "types":
        res = list_job_types(cfg, project_uid=args.project, category=args.category)
        _print_out(res, args.json, format_job_types_text(res))
    elif sub == "spec":
        res = job_type_spec(cfg, args.job_type, project_uid=args.project)
        _print_out(res, args.json, format_job_spec_text(res))
    elif sub == "kill":
        _print_out(job_kill(cfg, args.project, args.job, dry_run=args.dry_run), True)
    elif sub == "clear":
        _print_out(job_clear(cfg, args.project, args.job, descendants=args.descendants, dry_run=args.dry_run), True)
    elif sub == "restart":
        _print_out(job_restart(cfg, args.project, args.job, dry_run=args.dry_run), True)
    elif sub == "clone":
        _print_out(job_clone(cfg, args.project, args.job, workspace_uid=args.workspace, dry_run=args.dry_run), True)
    elif sub == "clone-chain":
        _print_out(
            job_clone_chain(
                cfg, args.project, args.start_job, args.end_job,
                workspace_uid=args.workspace, new_workspace_title=args.new_workspace_title,
                dry_run=args.dry_run,
            ),
            True,
        )
    elif sub == "queue":
        gpus = [int(x.strip()) for x in args.gpus.split(",") if x.strip()] if args.gpus else None
        _print_out(
            job_queue(
                cfg, args.project, args.job, lane=args.lane, gpus=gpus,
                oversubscribe=args.oversubscribe, dry_run=args.dry_run,
            ),
            True,
        )
    elif sub == "set-final":
        _print_out(job_set_final(cfg, args.project, args.job, final=not args.unset, dry_run=args.dry_run), True)
    elif sub == "clear-intermediate":
        _print_out(
            clear_intermediate(
                cfg, args.project, args.job, always_keep_final=not args.include_final, dry_run=args.dry_run,
            ),
            True,
        )
    elif sub == "apply-blueprint":
        _print_out(
            job_apply_blueprint(cfg, args.project, args.job, args.blueprint_id, dry_run=args.dry_run),
            True,
        )
    else:
        raise ValueError(f"Unknown job subcommand: {sub}")
    return 0


def _cmd_workflows(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    res = list_workflows(cfg)
    _print_out(res, args.json, format_workflows_text(res))
    return 0


def _cmd_blueprints(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    res = list_blueprints(cfg, job_type=args.job_type)
    _print_out(res, args.json, format_blueprints_text(res))
    return 0


def _cmd_export(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    ws_list = [x.strip() for x in args.workspace.split(",") if x.strip()] if args.workspace else None
    final_list = [x.strip() for x in args.final.split(",") if x.strip()] if args.final else None
    fig_jobs = [x.strip() for x in args.figures_jobs.split(",") if x.strip()] if args.figures_jobs else None
    data = export_project(
        cfg,
        args.project,
        workspaces=ws_list,
        final_jobs=final_list,
        final_only=args.final_only,
        include_siblings=args.include_siblings,
        all_statuses=args.all_statuses,
        include_fsc=not args.no_fsc,
        include_logs=not args.no_logs,
        figures_dir=args.figures_dir,
        figures_jobs=fig_jobs,
        redact_paths=args.redact_paths,
    )
    use_json = bool(
        args.json
        or args.format == "json"
        or (args.format is None and args.out and args.out.lower().endswith(".json"))
    )
    rendered = json.dumps(data, ensure_ascii=False, indent=2) if use_json else format_export_markdown(data)
    if args.out:
        out_path = Path(args.out).expanduser()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")
        summary = {
            "written": str(out_path),
            "format": "json" if use_json else "md",
            "project": data["project"]["uid"],
            "jobs": data["selection"]["exported_jobs"],
            "final_maps": len(data["paper_summary"]["final_maps"]),
            "figures": len(data["figures"]),
        }
        _print_out(
            summary,
            args.json,
            f"Exported {summary['project']} ({summary['jobs']} jobs, {summary['final_maps']} final maps, "
            f"{summary['figures']} figures) -> {summary['written']}",
        )
    else:
        print(rendered)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="csctl", description="Cross-platform CryoSPARC v5.1 CLI toolkit.")
    p.add_argument("--version", action="version", version=f"csctl {__version__}")
    p.add_argument("--config", default=None, help="Path to config.toml (default: ~/.config/csctl/config.toml)")
    p.add_argument("--lang", choices=["en", "zh"], default=None, help="Language for notifications/output (overrides CSCTL_LANG and [ui].lang)")
    p.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    sub = p.add_subparsers(dest="cmd", required=True)

    s_init = sub.add_parser("init", help="Create starter config.toml")
    s_init.add_argument("--force", action="store_true", help="Overwrite existing config.toml")
    s_init.set_defaults(func=_cmd_init)

    s_login = sub.add_parser("login", help="Log in to CryoSPARC and cache auth session via cryosparc-tools")
    s_login.add_argument("--url", default=None, help="CryoSPARC URL (defaults to instance.base_url from config.toml)")
    s_login.add_argument("--email", default=None)
    s_login.add_argument("--days", type=float, default=None, help="Session lifetime in days (default: 365, max: 365)")
    s_login.add_argument("--expires", type=int, default=None, help="Session lifetime in seconds (overrides --days; max: 31536000 / 365 days)")
    s_login.set_defaults(func=_cmd_login)

    s_doc = sub.add_parser("doctor", help="Check API, SSH, remote Python, and config health (masked)")
    s_doc.set_defaults(func=_cmd_doctor)

    s_gpu = sub.add_parser("gpu", help="Query lane GPUs and recommend lane/GPU count")
    s_gpu.add_argument("--data-path", default=None)
    s_gpu.add_argument("--max-fast", action="store_true")
    s_gpu.add_argument("--no-jobs", action="store_true")
    s_gpu.set_defaults(func=_cmd_gpu)

    s_st = sub.add_parser("status", help="Show job statuses for a project")
    s_st.add_argument("project")
    s_st.add_argument("jobs", nargs="?", default=None, help="Comma-separated job UIDs (e.g. J2,J4)")
    s_st.add_argument("--last", type=int, default=10)
    s_st.set_defaults(func=_cmd_status)

    s_w = sub.add_parser("watch", help="0-token event-driven CryoSPARC job watcher")
    s_w.add_argument("project")
    s_w.add_argument("jobs", help="Comma-separated job UIDs")
    s_w.add_argument("--workspace", default=None)
    s_w.add_argument("--manual-jobs", default="", help="Comma-separated waiting jobs needing human action (triggers Bark)")
    s_w.add_argument("--poll-interval", type=int, default=None)
    s_w.add_argument("--stall-minutes", type=int, default=None)
    s_w.add_argument(
        "--queue-stall-minutes",
        type=int,
        default=None,
        help="Minutes a job may stay queued waiting for GPUs/resources before waking agent (0 = disable)",
    )
    s_w.add_argument(
        "--max-net-errors",
        type=int,
        default=None,
        help="Consecutive network errors before exiting (0 = unlimited retry with backoff)",
    )
    s_w.add_argument("--max-wait", type=int, default=0, help="Optional bounded wait seconds (0 = unlimited while progressing)")
    s_w.add_argument("--heartbeat", type=int, default=None, help="Optional periodic Bark heartbeat interval (seconds)")
    s_w.add_argument("--no-bark-progress", action="store_true")
    s_w.add_argument("--no-bark-done", action="store_true")
    s_w.add_argument("--bark-on-fail", action="store_true")
    s_w.add_argument("--bark-on-disconnect", action="store_true")
    s_w.add_argument("--no-awake", action="store_true")
    s_w.add_argument("--status-md", default=None)
    s_w.set_defaults(func=_cmd_watch)

    s_wc = sub.add_parser("watch-copy", help="0-token NFS clock-skew-immune movie copy watcher")
    s_wc.add_argument("--dir", required=True)
    s_wc.add_argument("--expected", type=int, required=True)
    s_wc.add_argument("--microscope", default="default")
    s_wc.add_argument("--ssh-lane", default=None)
    s_wc.add_argument("--poll-interval", type=int, default=30)
    s_wc.add_argument("--stable-exact", type=int, default=60)
    s_wc.add_argument("--stable-near", type=int, default=120)
    s_wc.add_argument("--stall-minutes", type=int, default=None)
    s_wc.add_argument(
        "--max-net-errors",
        type=int,
        default=None,
        help="Consecutive SSH errors before exiting (0 = unlimited retry with backoff)",
    )
    s_wc.add_argument("--max-wait", type=int, default=0)
    s_wc.add_argument("--no-bark-done", action="store_true")
    s_wc.add_argument("--no-bark-stall", action="store_true")
    s_wc.add_argument("--no-awake", action="store_true")
    s_wc.set_defaults(func=_cmd_watch_copy)

    s_n = sub.add_parser("notify", help="Send a notification via configured provider")
    s_n.add_argument("--title", required=True)
    s_n.add_argument("--body", required=True)
    s_n.add_argument("--group", default=None)
    s_n.set_defaults(func=_cmd_notify)

    s_pi = sub.add_parser("project-init", help="Apply default project params (output_f16, compute_use_ssd)")
    s_pi.add_argument("project")
    s_pi.add_argument("--dry-run", action="store_true")
    s_pi.set_defaults(func=_cmd_project_init)

    # submit subcommands
    s_sub = sub.add_parser("submit", help="Build and queue verified CryoSPARC pipelines")
    ss = s_sub.add_subparsers(dest="submit_cmd", required=True)

    def _add_pw(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("project")
        sp.add_argument("workspace")
        sp.add_argument("--lane", default=None)
        sp.add_argument("--dry-run", action="store_true")

    sp_pre = ss.add_parser("preproc", help="[Import -> Patch Motion -> | --micrographs] [Junk ->] Patch CTF -> Curate -> [Denoise ->] Blob -> Inspect [-> Extract -> Ab-Initio]")
    _add_pw(sp_pre)
    sp_pre.add_argument("--data-dir", default=None)
    sp_pre.add_argument("--microscope", default=None)
    sp_pre.add_argument("--micrographs", default=None, help="Start from existing motion-corrected micrographs (e.g. J2:micrographs), skipping Import and Patch Motion")
    sp_pre.add_argument("--gpus", type=int, default=None)
    sp_pre.add_argument("--max-fast", action="store_true")
    sp_pre.add_argument("--until", choices=["ctf", "inspect", "extract", "abinit"], default="inspect")
    sp_pre.add_argument("--blob-paths", default=None)
    sp_pre.add_argument("--gainref", default=None)
    sp_pre.add_argument("--diam-min", type=float, default=None)
    sp_pre.add_argument("--diam-max", type=float, default=None)
    sp_pre.set_defaults(func=_cmd_submit)

    sp_tp = ss.add_parser("template-pick", help="[Create Templates ->] Template Picker -> Inspect [-> Extract]")
    _add_pw(sp_tp)
    sp_tp.add_argument("--micrographs", required=True)
    sp_tp.add_argument("--volume", default=None)
    sp_tp.add_argument("--templates", default=None)
    sp_tp.add_argument("--diameter", type=float, default=None)
    sp_tp.add_argument("--no-extract", action="store_true")
    sp_tp.set_defaults(func=_cmd_submit)

    sp_ab = ss.add_parser("abinit-round", help="Queue 1-GPU Ab-Initio job(s) with optional particle splitting")
    _add_pw(sp_ab)
    sp_ab.add_argument("--particles", required=True)
    sp_ab.add_argument("--k", type=int, default=None)
    sp_ab.add_argument("--init-res", type=float, default=None)
    sp_ab.add_argument("--max-res", type=float, default=None)
    sp_ab.add_argument("--step", type=float, default=None)
    sp_ab.add_argument("--splits", type=int, default=None, help="Explicit number of random splits")
    sp_ab.add_argument("--total-particles", type=int, default=None)
    sp_ab.add_argument("--no-split", action="store_true")
    sp_ab.add_argument("--label", default="Ab-Initio")
    sp_ab.add_argument("--box-pix", type=int, default=None, help="Particle box size (px) for gpu_sharing eligibility")
    sp_ab.add_argument("--pack-per-gpu", type=int, default=None, help="Override max concurrent jobs per clean GPU")
    sp_ab.add_argument("--no-pack", action="store_true", help="Disable single-GPU multi-job packing")
    sp_ab.set_defaults(func=_cmd_submit)

    sp_re = ss.add_parser("reextract", help="[Remove Duplicates ->] Re-extract particles")
    _add_pw(sp_re)
    sp_re.add_argument("--micrographs", required=True)
    sp_re.add_argument("--particles", required=True)
    sp_re.add_argument("--box-size", type=int, default=None)
    sp_re.add_argument("--no-dedup", action="store_true")
    sp_re.add_argument("--no-recenter", action="store_true")
    sp_re.set_defaults(func=_cmd_submit)

    sp_2d = ss.add_parser("class2d", help="2D Classification")
    _add_pw(sp_2d)
    sp_2d.add_argument("--particles", required=True)
    sp_2d.add_argument("--preset", "--mode", dest="preset", default=None, help="Named preset from [class2d_presets.<name>] in config.toml")
    sp_2d.add_argument("--k", type=int, default=None, help="Number of 2D classes (overrides preset)")
    sp_2d.add_argument("--max-res", type=float, default=None, help="Maximum resolution (A, overrides preset)")
    sp_2d.add_argument("--gpus", type=int, default=None)
    sp_2d.set_defaults(func=_cmd_submit)

    sp_nu = ss.add_parser("nu", help="Non-uniform Refinement")
    _add_pw(sp_nu)
    sp_nu.add_argument("--particles", required=True)
    sp_nu.add_argument("--volume", required=True)
    sp_nu.add_argument("--init-res", type=float, default=None)
    sp_nu.add_argument("--online-ctf", choices=["none", "default", "full"], default="none")
    sp_nu.add_argument("--title", default=None)
    sp_nu.set_defaults(func=_cmd_submit)

    sp_rb = ss.add_parser("rebalance", help="Rebalance Orientations -> NU Refinement")
    _add_pw(sp_rb)
    sp_rb.add_argument("--nu-job", required=True)
    sp_rb.add_argument("--ref-volume", required=True)
    sp_rb.add_argument("--reject-by", default=None)
    sp_rb.add_argument("--init-res", type=float, default=None)
    sp_rb.add_argument("--online-ctf", choices=["none", "default", "full"], default="none")
    sp_rb.set_defaults(func=_cmd_submit)

    sp_gc = ss.add_parser("global-ctf", help="Global CTF Refinement [-> NU/Recon]")
    _add_pw(sp_gc)
    sp_gc.add_argument("--nu-job", required=True)
    sp_gc.add_argument("--ref-volume", required=True)
    sp_gc.add_argument("--mode", choices=["anisomag", "full", "both"], default="both")
    sp_gc.add_argument("--followup", choices=["none", "nu", "recon"], default="nu")
    sp_gc.add_argument("--mask-output", default=None)
    sp_gc.add_argument("--recon-bfactor", type=float, default=None)
    sp_gc.set_defaults(func=_cmd_submit)

    sp_es = ss.add_parser("exp-split", help="Split exposures by exposure group")
    _add_pw(sp_es)
    sp_es.add_argument("--exposures", required=True)
    sp_es.set_defaults(func=_cmd_submit)

    sp_rm = ss.add_parser("rbmc", help="Reference Based Motion Correction")
    _add_pw(sp_rm)
    sp_rm.add_argument("--micrographs", required=True)
    sp_rm.add_argument("--nu-job", required=True)
    sp_rm.add_argument("--gpus", type=int, default=None)
    sp_rm.add_argument("--max-fast", action="store_true")
    sp_rm.add_argument("--max-stage", type=int, choices=[1, 2, 3, 4], default=None)
    sp_rm.add_argument("--hyperparams-from", default=None, help="Connect hyperparameters output from job UID (or J:OUTPUT)")
    sp_rm.add_argument("--read-hyperparams", default=None, help="Auto-parse h1/h2/h3 from event logs of this job UID")
    sp_rm.add_argument("--h1", type=float, default=None)
    sp_rm.add_argument("--h2", type=float, default=None)
    sp_rm.add_argument("--h3", type=float, default=None)
    sp_rm.add_argument("--h1-scale", type=float, default=1.0, help="Multiply override_h1 by this factor (default: 1.0)")
    sp_rm.add_argument("--box-size", type=int, default=None)
    sp_rm.add_argument("--mask-output", default=None)
    sp_rm.add_argument("--mem-cache-gb", type=float, default=None)
    sp_rm.add_argument("--title", default=None)
    sp_rm.set_defaults(func=_cmd_submit)

    sp_lc = ss.add_parser("local", help="[Volume Tools ->] Local Refinement")
    _add_pw(sp_lc)
    sp_lc.add_argument("--nu-job", required=True)
    sp_lc.add_argument("--mask", required=True)
    sp_lc.add_argument("--mask-in-type", choices=["mask", "map"], default="mask")
    sp_lc.add_argument("--threshold", type=float, default=None)
    sp_lc.add_argument("--dilation", type=float, default=None)
    sp_lc.add_argument("--pad", type=float, default=None)
    sp_lc.add_argument("--rot-extent", type=float, default=None)
    sp_lc.add_argument("--shift-extent", type=float, default=None)
    sp_lc.add_argument("--init-res", type=float, default=None)
    sp_lc.add_argument("--skip-voltools", action="store_true")
    sp_lc.set_defaults(func=_cmd_submit)

    sp_gen = ss.add_parser("job", help="Create and queue any registered CryoSPARC job type")
    _add_pw(sp_gen)
    sp_gen.add_argument("--type", required=True, help="CryoSPARC job type key (see `csctl job types`)")
    sp_gen.add_argument("--in", dest="inputs", action="append", help="Input connection SLOT=JOB:OUTPUT[,JOB2:OUTPUT] (repeatable)")
    sp_gen.add_argument("--slot", dest="slots", action="append", help="Low-level slot override SLOT=IN_RES:OUT_RES (repeatable)")
    sp_gen.add_argument("--param", dest="params", action="append", help="Job parameter KEY=VALUE (repeatable, JSON values supported)")
    sp_gen.add_argument("--title", default=None)
    sp_gen.add_argument("--interactive", action="store_true")
    sp_gen.add_argument("--gpus", default=None, help="Comma-separated GPU indices on target lane (e.g. 0,1)")
    sp_gen.add_argument("--oversubscribe", action="store_true")
    sp_gen.set_defaults(func=_cmd_submit)

    # projects
    s_pr = sub.add_parser("projects", help="List or create CryoSPARC projects")
    spr = s_pr.add_subparsers(dest="proj_cmd", required=True)
    spr_l = spr.add_parser("list")
    spr_l.set_defaults(func=_cmd_projects)
    spr_c = spr.add_parser("create")
    spr_c.add_argument("--parent-path", required=True)
    spr_c.add_argument("--title", required=True)
    spr_c.add_argument("--desc", default=None)
    spr_c.add_argument("--dry-run", action="store_true")
    spr_c.set_defaults(func=_cmd_projects)

    # workspaces
    s_ws = sub.add_parser("workspaces", help="List or create workspaces in a project")
    sws = s_ws.add_subparsers(dest="ws_cmd", required=True)
    sws_l = sws.add_parser("list")
    sws_l.add_argument("project")
    sws_l.set_defaults(func=_cmd_workspaces)
    sws_c = sws.add_parser("create")
    sws_c.add_argument("project")
    sws_c.add_argument("--title", required=True)
    sws_c.add_argument("--desc", default=None)
    sws_c.add_argument("--dry-run", action="store_true")
    sws_c.set_defaults(func=_cmd_workspaces)

    # job inspection & lifecycle
    s_jb = sub.add_parser("job", help="Inspect, query specs, and manage job lifecycle")
    sjb = s_jb.add_subparsers(dest="job_cmd", required=True)
    sjb_i = sjb.add_parser("info")
    sjb_i.add_argument("project"); sjb_i.add_argument("job")
    sjb_i.set_defaults(func=_cmd_job)
    sjb_lg = sjb.add_parser("logs")
    sjb_lg.add_argument("project"); sjb_lg.add_argument("job")
    sjb_lg.add_argument("--raw", action="store_true", help="Fetch raw worker log instead of event logs")
    sjb_lg.add_argument("--tail", type=int, default=50)
    sjb_lg.add_argument("--level", default=None, help="Filter event type (e.g. error, warning, text)")
    sjb_lg.set_defaults(func=_cmd_job)
    sjb_ty = sjb.add_parser("types")
    sjb_ty.add_argument("--project", default=None)
    sjb_ty.add_argument("--category", default=None)
    sjb_ty.set_defaults(func=_cmd_job)
    sjb_sp = sjb.add_parser("spec")
    sjb_sp.add_argument("job_type")
    sjb_sp.add_argument("--project", default=None)
    sjb_sp.set_defaults(func=_cmd_job)
    sjb_k = sjb.add_parser("kill")
    sjb_k.add_argument("project"); sjb_k.add_argument("job"); sjb_k.add_argument("--dry-run", action="store_true")
    sjb_k.set_defaults(func=_cmd_job)
    sjb_cl = sjb.add_parser("clear")
    sjb_cl.add_argument("project"); sjb_cl.add_argument("job")
    sjb_cl.add_argument("--descendants", action="store_true")
    sjb_cl.add_argument("--dry-run", action="store_true")
    sjb_cl.set_defaults(func=_cmd_job)
    sjb_rs = sjb.add_parser("restart")
    sjb_rs.add_argument("project"); sjb_rs.add_argument("job"); sjb_rs.add_argument("--dry-run", action="store_true")
    sjb_rs.set_defaults(func=_cmd_job)
    sjb_cn = sjb.add_parser("clone")
    sjb_cn.add_argument("project"); sjb_cn.add_argument("job")
    sjb_cn.add_argument("--workspace", default=None)
    sjb_cn.add_argument("--dry-run", action="store_true")
    sjb_cn.set_defaults(func=_cmd_job)
    sjb_cc = sjb.add_parser("clone-chain")
    sjb_cc.add_argument("project"); sjb_cc.add_argument("start_job"); sjb_cc.add_argument("end_job")
    sjb_cc.add_argument("--workspace", default=None)
    sjb_cc.add_argument("--new-workspace-title", default=None)
    sjb_cc.add_argument("--dry-run", action="store_true")
    sjb_cc.set_defaults(func=_cmd_job)
    sjb_q = sjb.add_parser("queue")
    sjb_q.add_argument("project"); sjb_q.add_argument("job")
    sjb_q.add_argument("--lane", default=None)
    sjb_q.add_argument("--gpus", default=None, help="Comma-separated GPU indices")
    sjb_q.add_argument("--oversubscribe", action="store_true")
    sjb_q.add_argument("--dry-run", action="store_true")
    sjb_q.set_defaults(func=_cmd_job)
    sjb_sf = sjb.add_parser("set-final")
    sjb_sf.add_argument("project"); sjb_sf.add_argument("job")
    sjb_sf.add_argument("--unset", action="store_true")
    sjb_sf.add_argument("--dry-run", action="store_true")
    sjb_sf.set_defaults(func=_cmd_job)
    sjb_ci = sjb.add_parser("clear-intermediate")
    sjb_ci.add_argument("project"); sjb_ci.add_argument("job", nargs="?", default=None)
    sjb_ci.add_argument("--include-final", action="store_true")
    sjb_ci.add_argument("--dry-run", action="store_true")
    sjb_ci.set_defaults(func=_cmd_job)
    sjb_ab = sjb.add_parser("apply-blueprint")
    sjb_ab.add_argument("project"); sjb_ab.add_argument("job"); sjb_ab.add_argument("blueprint_id")
    sjb_ab.add_argument("--dry-run", action="store_true")
    sjb_ab.set_defaults(func=_cmd_job)

    # workflows & blueprints
    s_wf = sub.add_parser("workflows", help="List CryoSPARC v5 workflows")
    swf = s_wf.add_subparsers(dest="wf_cmd", required=True)
    swf_l = swf.add_parser("list")
    swf_l.set_defaults(func=_cmd_workflows)

    s_bp = sub.add_parser("blueprints", help="List CryoSPARC v5 blueprints")
    sbp = s_bp.add_subparsers(dest="bp_cmd", required=True)
    sbp_l = sbp.add_parser("list")
    sbp_l.add_argument("--job-type", default=None)
    sbp_l.set_defaults(func=_cmd_blueprints)

    # curate
    s_cur = sub.add_parser("curate", help="Curate Exposures v2 interactive helpers")
    sc = s_cur.add_subparsers(dest="curate_cmd", required=True)
    sc_s = sc.add_parser("summary")
    sc_s.add_argument("project"); sc_s.add_argument("job")
    sc_s.set_defaults(func=_cmd_curate)
    sc_a = sc.add_parser("apply")
    sc_a.add_argument("project"); sc_a.add_argument("job")
    sc_a.add_argument("--threshold", action="append", required=True, help="field:min:max (repeatable)")
    sc_a.add_argument("--max-reject-pct", type=float, default=None)
    sc_a.add_argument("--force", action="store_true")
    sc_a.set_defaults(func=_cmd_curate)

    # inspect
    s_ins = sub.add_parser("inspect", help="Inspect Particle Picks v2 interactive helpers")
    si = s_ins.add_subparsers(dest="inspect_cmd", required=True)
    si_s = si.add_parser("summary")
    si_s.add_argument("project"); si_s.add_argument("job")
    si_s.add_argument("--out-dir", default=None)
    si_s.add_argument("--n-mics", type=int, default=4, help="Number of micrographs to render in montage and threshold grid (default: 4)")
    si_s.add_argument("--stats-mics", type=int, default=30, help="Number of micrographs sampled evenly across defocus for global stats (default: 30)")
    si_s.add_argument("--ncc-min", type=float, default=0.3, help="Candidate NCC lower bound for threshold grid and estimates (default: 0.3)")
    si_s.add_argument("--power-mins", default=None, help="Comma-separated candidate power_min values (e.g. 15,25,35); auto-derived from global power percentiles when omitted")
    si_s.add_argument("--power-max", type=float, default=None, help="Candidate power_max upper bound; auto-derived from global power percentiles when omitted")
    si_s.add_argument("--ssh-lane", default=None)
    si_s.set_defaults(func=_cmd_inspect)
    si_a = si.add_parser("apply")
    si_a.add_argument("project"); si_a.add_argument("job")
    si_a.add_argument("--ncc-min", type=float, required=True)
    si_a.add_argument("--power-min", type=float, required=True)
    si_a.add_argument("--power-max", type=float, required=True)
    si_a.set_defaults(func=_cmd_inspect)

    # eval
    s_ev = sub.add_parser("eval", help="Evaluation & comparison helpers")
    se = s_ev.add_subparsers(dest="eval_cmd", required=True)
    se_ab = se.add_parser("abinit")
    se_ab.add_argument("project")
    se_ab.add_argument("jobs", help="Comma-separated Ab-Initio job UIDs")
    se_ab.add_argument("--ref", default=None, help="J:class or P:J:class")
    se_ab.add_argument("--out-dir", default=None)
    se_ab.add_argument("--ssh-lane", default=None)
    se_ab.set_defaults(func=_cmd_eval)
    se_nu = se.add_parser("nu")
    se_nu.add_argument("project")
    se_nu.add_argument("jobs", help="Comma-separated NU/Local Refinement job UIDs")
    se_nu.set_defaults(func=_cmd_eval)

    # export
    s_ex = sub.add_parser("export", help="Read-only project/workspace exporter for methodology & paper reporting")
    s_ex.add_argument("project")
    s_ex.add_argument("--workspace", default=None, help="Comma-separated workspace UIDs (e.g. W1,W2)")
    s_ex.add_argument("--final", default=None, help="Comma-separated target final job UIDs (e.g. J100,J120)")
    s_ex.add_argument("--final-only", action="store_true", help="Trace lineage from jobs marked is_final_result=True")
    s_ex.add_argument("--include-siblings", action="store_true", help="Include 1-hop sibling comparison branches")
    s_ex.add_argument("--all-statuses", action="store_true", help="Include failed/killed/cleared jobs")
    s_ex.add_argument("--no-fsc", action="store_true", help="Skip FSC extraction on refinement jobs")
    s_ex.add_argument("--no-logs", action="store_true", help="Skip targeted event-log parsing (local_res, inspect, RBMC h1/h2/h3)")
    s_ex.add_argument("--figures-dir", default=None, help="Download publication plots (PDF/PNG/TXT) via CryoSPARC API")
    s_ex.add_argument("--figures-jobs", default=None, help="Comma-separated job UIDs to download plots for")
    s_ex.add_argument("--redact-paths", action="store_true", help="Redact absolute paths while preserving basenames/globs")
    s_ex.add_argument("--format", choices=["md", "json"], default=None, help="Output format (default: md, or json when --out *.json)")
    s_ex.add_argument("--out", default=None, help="Write export output to a file path")
    s_ex.set_defaults(func=_cmd_export)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except ConfigError as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"ERROR: {mask_secret(str(exc))}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
