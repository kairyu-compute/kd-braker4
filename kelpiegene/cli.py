"""KelpieGene CLI entrypoint (--doctor, plan, run, --memory-budget, GeneMark preflight)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from . import UPSTREAM_COMMIT, UPSTREAM_LICENSE, UPSTREAM_REPO, __version__
from .memory import (
    GIB,
    MIB,
    compute_workflow_budget,
    parse_memory_size,
    render_env_overrides,
    render_snakemake_profile_yaml,
)
from .tools import check_genemark, generate_shim_dir, resolve_tools, run_doctor


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _format_gib(num_bytes: int) -> str:
    return f"{num_bytes / GIB:.2f} GiB"


def _print_doctor_human(report: Dict[str, object]) -> None:
    host = report["host"]
    res = report["resources"]
    gm = report["genemark"]
    smk = report["snakemake"]
    tools = report["tools"]
    warnings = report["warnings"]

    print(f"KelpieGene {report['version']} (upstream BRAKER4 @ {UPSTREAM_COMMIT[:12]}, {UPSTREAM_LICENSE})")
    print(
        f"Host: {host['system']} {host['machine']} | Python {host['python_version']} | "
        f"CPUs: {host['logical_cpus']} | native flock: {host['flock_native']}"
    )
    host_mem = res["host"]
    print(
        f"Memory: total {_format_gib(host_mem['total_bytes'])}, "
        f"available {_format_gib(host_mem['available_bytes'])}, "
        f"tier={res['tier']}, mode={res['budget_mode']}, "
        f"budget={res['mem_mb']} MiB (requested: {res['requested_memory_budget']})"
    )
    print(
        f"Planner caps: safe_cores={res['safe_cores']}, "
        f"single_thread_min_mem_mb={res['single_thread_min_mem_mb']}, "
        f"augustus_chunksize={res['augustus_chunksize']}, use_dev_shm={res['use_dev_shm']}"
    )
    scratch = res["scratch"]
    print(
        f"Scratch: {scratch['path']} | free {_format_gib(scratch['free_bytes'])} | "
        f"disk_mb={res['disk_mb']} | tmp_need_gb={scratch['tmp_need_gb']}"
    )
    print(
        f"Snakemake: {'available (' + str(smk['version']) + ')' if smk['available'] else 'not found on PATH'}"
    )
    print(
        f"External GeneMark: {'DETECTED' if gm['available'] else 'NOT FOUND (strictly external)'} "
        f"| key={'found' if gm['gm_key_found'] else 'missing'}"
    )
    if not gm["available"]:
        print(f"  Notice: {gm['instructions']}")

    print("\nTool bindings (Kairyu native preferred, upstream fallback):")
    for t in tools:
        status = f"{t['source']}"
        if t["arch"]:
            status += f" [{t['arch']}]"
        mb = " +mem-budget" if t["forwards_memory_budget"] else ""
        exe = t["executable"] or "-"
        print(f"  {t['upstream_name']:14s} <- {t['kairyu_name']:12s} : {status:20s}{mb} ({exe})")

    if warnings:
        print("\nWarnings:")
        for w in warnings:
            print(f"  - {w}")


def _write_profile(profile_dir: Path, plan_yaml: str, env_overrides: Dict[str, str]) -> Path:
    profile_dir.mkdir(parents=True, exist_ok=True)
    cfg = profile_dir / "config.yaml"
    cfg.write_text(plan_yaml, encoding="utf-8")
    env_file = profile_dir / "kelpiegene_env.json"
    env_file.write_text(json.dumps(env_overrides, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return cfg


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kelpiegene",
        description=(
            "KelpieGene: ARM64/Apple Silicon and RAM-aware Kairyu Bio wrapper for BRAKER4 "
            "(MIT license; GeneMark remains strictly external)."
        ),
    )
    parser.add_argument("--version", action="version", version=f"kelpiegene {__version__}")
    parser.add_argument(
        "--doctor",
        action="store_true",
        help="Audit host architecture, RAM/cgroup limits, scratch disk, Kairyu tools, and external GeneMark.",
    )
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")
    parser.add_argument(
        "--memory-budget",
        default=os.environ.get("KAIRYU_MEMORY_BUDGET", "auto"),
        help="Memory budget cap ('auto', bytes, or human size like '512M', '4G', '16GiB').",
    )
    parser.add_argument(
        "--scratch-budget",
        default="auto",
        help="Scratch disk budget cap ('auto', bytes, or human size like '2G', '20G').",
    )
    parser.add_argument(
        "--scratch-dir",
        default=None,
        help="Explicit node-local scratch directory (defaults to TMPDIR or system temp dir).",
    )
    parser.add_argument(
        "--kairyu-bin-dir",
        action="append",
        default=[],
        help="Directory containing installed Kairyu Bio binaries (repeatable).",
    )
    parser.add_argument(
        "--max-cores",
        type=int,
        default=None,
        help="Optional hard upper bound on Snakemake cores.",
    )

    subparsers = parser.add_subparsers(dest="subcommand")

    for sub_name, sub_help in (
        ("plan", "Generate resource-bounded Snakemake profile and optionally run a DAG dry-run."),
        ("run", "Run BRAKER4 via Snakemake with Kairyu resource profile and PATH shims."),
    ):
        sub = subparsers.add_parser(sub_name, help=sub_help)
        sub.add_argument("--config", required=True, help="Path to BRAKER4 config.ini.")
        sub.add_argument("--snakefile", default=str(_repo_root() / "Snakefile"), help="Path to Snakefile.")
        sub.add_argument("--workdir", default=".", help="Working directory for Snakemake execution.")
        sub.add_argument("--profile-dir", default=None, help="Output directory for generated Snakemake profile.")
        sub.add_argument("--shim-dir", default=None, help="Output directory for Kairyu PATH shims.")
        sub.add_argument(
            "--dry-run",
            "-n",
            action="store_true",
            help="Execute Snakemake in dry-run mode (builds and validates the DAG without running tools).",
        )
        sub.add_argument(
            "--genemark-free",
            "--allow-missing-genemark",
            dest="genemark_free",
            action="store_true",
            help="Allow dry-run or AUGUSTUS-only targets without an external GeneMark installation.",
        )
        sub.add_argument(
            "--snakemake-bin",
            default="snakemake",
            help="Snakemake executable to invoke (default: 'snakemake' on PATH).",
        )
        sub.add_argument(
            "--target",
            action="append",
            default=[],
            help="Optional explicit Snakemake target rule or file (repeatable).",
        )
        sub.add_argument(
            "--memory-budget",
            default=None,
            help="Override top-level --memory-budget.",
        )
        sub.add_argument(
            "--scratch-budget",
            default=None,
            help="Override top-level --scratch-budget.",
        )
        sub.add_argument(
            "--scratch-dir",
            default=None,
            help="Override top-level --scratch-dir.",
        )
        sub.add_argument(
            "--kairyu-bin-dir",
            action="append",
            default=[],
            help="Additional Kairyu Bio binary search directory (repeatable).",
        )
        sub.add_argument(
            "--max-cores",
            type=int,
            default=None,
            help="Optional hard upper bound on Snakemake cores.",
        )
        sub.add_argument("--json", action="store_true", help="Emit JSON plan summary.")
        sub.add_argument(
            "extra_snakemake_args",
            nargs=argparse.REMAINDER,
            help="Extra arguments passed directly to snakemake after '--'.",
        )

    return parser


def _handle_workflow(args: argparse.Namespace, execute: bool) -> int:
    mem_budget = args.memory_budget if args.memory_budget is not None else "auto"
    scr_budget = args.scratch_budget if args.scratch_budget is not None else "auto"
    scr_dir = args.scratch_dir
    max_cores = args.max_cores
    k_dirs = [Path(d) for d in (args.kairyu_bin_dir or [])]

    plan = compute_workflow_budget(
        memory_budget=mem_budget,
        scratch_budget=scr_budget,
        scratch_dir=scr_dir,
        max_cores=max_cores,
    )
    resolved = resolve_tools(kairyu_bin_dirs=k_dirs)
    gm = check_genemark()

    is_dry = bool(args.dry_run) or (not execute)
    if execute and not args.dry_run and not gm.available and not args.genemark_free:
        print(
            "ERROR: External GeneMark installation is required for full BRAKER4 execution.\n"
            f"{gm.instructions}\n"
            "Pass --dry-run to validate the Snakemake DAG, or --genemark-free for AUGUSTUS-only targets.",
            file=sys.stderr,
        )
        return 2

    config_path = Path(args.config).resolve()
    if not config_path.is_file():
        print(f"ERROR: config.ini not found at {config_path}", file=sys.stderr)
        return 1
    snakefile_path = Path(args.snakefile).resolve()
    if not snakefile_path.is_file():
        print(f"ERROR: Snakefile not found at {snakefile_path}", file=sys.stderr)
        return 1

    temp_root: Optional[tempfile.TemporaryDirectory[str]] = None
    if args.profile_dir:
        profile_dir = Path(args.profile_dir).resolve()
    else:
        temp_root = tempfile.TemporaryDirectory(prefix="kelpiegene_profile_")
        profile_dir = Path(temp_root.name) / "profile"

    if args.shim_dir:
        shim_dir = Path(args.shim_dir).resolve()
    else:
        if temp_root is None:
            temp_root = tempfile.TemporaryDirectory(prefix="kelpiegene_shims_")
        shim_dir = Path(temp_root.name) / "shims"

    try:
        profile_yaml = render_snakemake_profile_yaml(plan)
        env_overrides = render_env_overrides(plan)
        env_overrides["BRAKER4_CONFIG"] = str(config_path)
        _write_profile(profile_dir, profile_yaml, env_overrides)
        generate_shim_dir(
            shim_dir,
            resolved,
            memory_budget_bytes=plan.effective_memory_bytes,
            include_posix_flock=True,
        )

        extra = list(args.extra_snakemake_args or [])
        if extra and extra[0] == "--":
            extra = extra[1:]

        cmd: List[str] = [
            args.snakemake_bin,
            "--snakefile",
            str(snakefile_path),
            "--profile",
            str(profile_dir),
            "--directory",
            str(Path(args.workdir).resolve()),
        ]
        if args.dry_run:
            cmd.append("--dry-run")
        cmd.extend(args.target or [])
        cmd.extend(extra)

        if not execute and not args.dry_run:
            summary = {
                "profile_dir": str(profile_dir),
                "shim_dir": str(shim_dir),
                "command": cmd,
                "env_overrides": env_overrides,
                "resources": plan.to_dict(),
                "genemark_available": gm.available,
            }
            if args.json:
                print(json.dumps(summary, indent=2))
            else:
                print(f"Profile written to: {profile_dir / 'config.yaml'}")
                print(f"Shims written to:   {shim_dir}")
                print(f"Command:            {' '.join(cmd)}")
            return 0

        if shutil.which(args.snakemake_bin) is None and not Path(args.snakemake_bin).is_file():
            print(
                f"ERROR: Snakemake executable {args.snakemake_bin!r} not found. "
                "Install snakemake==8.18.2 (or pass --snakemake-bin).",
                file=sys.stderr,
            )
            return 127

        run_env = dict(os.environ)
        run_env.update(env_overrides)
        run_env["PATH"] = f"{shim_dir}{os.pathsep}{run_env.get('PATH', '')}"
        proc = subprocess.run(cmd, env=run_env, check=False)
        return proc.returncode
    finally:
        if temp_root is not None:
            temp_root.cleanup()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.doctor:
            k_dirs = [Path(d) for d in args.kairyu_bin_dir]
            report = run_doctor(
                memory_budget=args.memory_budget,
                scratch_budget=args.scratch_budget,
                scratch_dir=args.scratch_dir,
                kairyu_bin_dirs=k_dirs,
                sanitize_paths=True,
            )
            if args.json:
                print(json.dumps(report, indent=2))
            else:
                _print_doctor_human(report)
            return 0

        if args.subcommand in ("plan", "run"):
            # Merge top-level defaults when subcommand options are omitted.
            if args.memory_budget is None:
                args.memory_budget = os.environ.get("KAIRYU_MEMORY_BUDGET", "auto")
            if args.scratch_budget is None:
                args.scratch_budget = "auto"
            return _handle_workflow(args, execute=(args.subcommand == "run"))

        if args.memory_budget and str(args.memory_budget).strip().lower() != "auto":
            parse_memory_size(args.memory_budget)
        if args.scratch_budget and str(args.scratch_budget).strip().lower() != "auto":
            parse_memory_size(args.scratch_budget)
    except ValueError as exc:
        print(f"kd-braker4: ERROR: {exc}", file=sys.stderr)
        return 2

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
