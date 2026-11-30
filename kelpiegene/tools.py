"""Kairyu native tool bindings, PATH shim generator, external GeneMark preflight, and --doctor."""

from __future__ import annotations

import os
import platform
import shlex
import shutil
import stat
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from . import (
    UPSTREAM_BRANCH,
    UPSTREAM_COMMIT,
    UPSTREAM_LATEST_TAG,
    UPSTREAM_LICENSE,
    UPSTREAM_NAME,
    UPSTREAM_REPO,
    __version__,
)
from .memory import WorkflowResourcePlan, compute_workflow_budget, format_size_flag


@dataclass(frozen=True)
class ToolSpec:
    upstream_name: str
    kairyu_name: str
    role: str
    supports_memory_budget: bool = False
    memory_budget_env: Optional[str] = None
    legacy_kairyu_names: Tuple[str, ...] = ()


TOOL_SPECS: Tuple[ToolSpec, ...] = (
    ToolSpec(
        "augustus",
        "kd-augustus",
        "Ab initio and hint-guided eukaryotic gene prediction",
        legacy_kairyu_names=("briardgene",),
    ),
    ToolSpec(
        "miniprot",
        "kd-miniprot",
        "Protein-to-genome spliced alignment",
        supports_memory_budget=True,
        legacy_kairyu_names=("vizslaprot",),
    ),
    ToolSpec(
        "gffread",
        "kd-gffread",
        "GFF/GTF validation, normalization, and FASTA extraction",
        legacy_kairyu_names=("spitzgff",),
    ),
    ToolSpec(
        "samtools",
        "kd-samtools",
        "BAM/SAM sorting, indexing, and alignment statistics",
        legacy_kairyu_names=("colliebam",),
    ),
    ToolSpec(
        "bedtools",
        "kd-bedtools",
        "Genomic interval operations",
        supports_memory_budget=False,
        memory_budget_env="SHELTIEBED_MEMORY_BUDGET",
        legacy_kairyu_names=("sheltiebed",),
    ),
    ToolSpec(
        "RepeatMasker",
        "kd-repeatmasker",
        "Repeat soft-masking",
        legacy_kairyu_names=("pumimask",),
    ),
    ToolSpec(
        "RepeatModeler",
        "kd-repeatmodeler",
        "De novo repeat family modeling",
        legacy_kairyu_names=("mudirepeat",),
    ),
    ToolSpec(
        "trf",
        "kd-trf",
        "Tandem repeat finding and masking",
        supports_memory_budget=True,
        legacy_kairyu_names=("tollertr",),
    ),
    ToolSpec(
        "minimap2",
        "kd-minimap2",
        "Long-read IsoSeq alignment",
        supports_memory_budget=True,
        legacy_kairyu_names=("whippetmap",),
    ),
    ToolSpec("rmblastn", "rmblastn", "RMBlast repeat search engine"),
)


@dataclass(frozen=True)
class ResolvedTool:
    upstream_name: str
    kairyu_name: str
    role: str
    source: str  # "kairyu", "upstream", "missing"
    executable: Optional[str]
    arch: Optional[str]
    supports_memory_budget: bool
    memory_budget_env: Optional[str]


@dataclass(frozen=True)
class GeneMarkStatus:
    available: bool
    license_boundary: str
    gmes_petap_path: Optional[str]
    gmetp_path: Optional[str]
    gmhmme3_path: Optional[str]
    gm_key_found: bool
    gm_key_location: Optional[str]
    instructions: str


def sanitize_display_path(path_str: Optional[str], home_dir: Optional[Path] = None) -> Optional[str]:
    """Replace the user's home directory prefix with <HOME> for safe report output."""
    if not path_str:
        return None
    home = str((home_dir or Path.home()).resolve())
    try:
        resolved = str(Path(path_str).resolve())
    except OSError:
        resolved = path_str
    for cand in (path_str, resolved):
        if cand == home:
            return "<HOME>"
        if cand.startswith(home + os.sep):
            return "<HOME>" + cand[len(home) :]
    return path_str


def detect_binary_arch(path_str: Optional[str]) -> Optional[str]:
    """Inspect an executable's architecture (arm64, x86_64, script, or unknown)."""
    if not path_str:
        return None
    p = Path(path_str)
    if not p.is_file():
        return None
    try:
        head = p.read_bytes()[:4]
    except OSError:
        return None
    if head.startswith(b"#!"):
        return "script"
    try:
        out = subprocess.check_output(["file", "-b", str(p)], text=True, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    lower = out.lower()
    if "arm64" in lower or "aarch64" in lower:
        if "x86_64" in lower:
            return "universal(arm64+x86_64)"
        return "arm64"
    if "x86_64" in lower or "x86-64" in lower:
        return "x86_64"
    if "script" in lower or "text" in lower:
        return "script"
    return "unknown"


def _find_in_dirs(name: str, search_dirs: Sequence[Path], env_path: str) -> Optional[str]:
    for d in search_dirs:
        cand = d / name
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return shutil.which(name, path=env_path)


def resolve_tools(
    kairyu_bin_dirs: Sequence[Path] = (),
    env: Optional[Mapping[str, str]] = None,
) -> List[ResolvedTool]:
    """Resolve Kairyu native tools first, falling back to upstream binaries on PATH."""
    env_map = dict(os.environ if env is None else env)
    env_path = env_map.get("PATH", "")

    extra_dirs: List[Path] = list(kairyu_bin_dirs)
    env_kairyu_dir = env_map.get("KAIRYU_BIN_DIR", "").strip()
    if env_kairyu_dir:
        for entry in env_kairyu_dir.split(os.pathsep):
            if entry:
                extra_dirs.append(Path(entry))

    resolved: List[ResolvedTool] = []
    for spec in TOOL_SPECS:
        k_exec: Optional[str] = None
        if spec.kairyu_name != spec.upstream_name:
            for cand_name in (spec.kairyu_name,) + spec.legacy_kairyu_names:
                k_exec = _find_in_dirs(cand_name, extra_dirs, env_path)
                if k_exec:
                    break
        if k_exec and spec.kairyu_name != spec.upstream_name:
            resolved.append(
                ResolvedTool(
                    upstream_name=spec.upstream_name,
                    kairyu_name=spec.kairyu_name,
                    role=spec.role,
                    source="kairyu",
                    executable=k_exec,
                    arch=detect_binary_arch(k_exec),
                    supports_memory_budget=spec.supports_memory_budget,
                    memory_budget_env=spec.memory_budget_env,
                )
            )
            continue

        u_exec = _find_in_dirs(spec.upstream_name, extra_dirs, env_path)
        if u_exec:
            source = "kairyu" if (spec.kairyu_name == spec.upstream_name and any(str(d) in u_exec for d in extra_dirs)) else "upstream"
            resolved.append(
                ResolvedTool(
                    upstream_name=spec.upstream_name,
                    kairyu_name=spec.kairyu_name,
                    role=spec.role,
                    source=source,
                    executable=u_exec,
                    arch=detect_binary_arch(u_exec),
                    supports_memory_budget=False,
                    memory_budget_env=None,
                )
            )
        else:
            resolved.append(
                ResolvedTool(
                    upstream_name=spec.upstream_name,
                    kairyu_name=spec.kairyu_name,
                    role=spec.role,
                    source="missing",
                    executable=None,
                    arch=None,
                    supports_memory_budget=spec.supports_memory_budget,
                    memory_budget_env=spec.memory_budget_env,
                )
            )
    return resolved


def check_genemark(
    env: Optional[Mapping[str, str]] = None,
    home_dir: Optional[Path] = None,
) -> GeneMarkStatus:
    """Audit external licensed GeneMark installation without ever downloading or bundling it."""
    env_map = dict(os.environ if env is None else env)
    home = Path(home_dir) if home_dir is not None else Path.home()

    gm_dirs: List[Path] = []
    gm_env = env_map.get("GENEMARK_PATH", "").strip()
    if gm_env:
        for entry in gm_env.split(os.pathsep):
            if entry:
                gm_dirs.append(Path(entry))
    env_path = env_map.get("PATH", "")

    gmes_petap = _find_in_dirs("gmes_petap.pl", gm_dirs, env_path)
    gmetp = _find_in_dirs("gmetp.pl", gm_dirs, env_path)
    gmhmme3 = _find_in_dirs("gmhmme3", gm_dirs, env_path)

    key_candidates: List[Path] = []
    if env_map.get("GM_KEY"):
        key_candidates.append(Path(env_map["GM_KEY"]))
    key_candidates.extend([home / ".gm_key", home / ".gm_key_64"])
    gm_key_path: Optional[str] = None
    for cand in key_candidates:
        if cand.is_file():
            gm_key_path = str(cand)
            break

    available = bool((gmes_petap or gmetp) and gm_key_path)
    instructions = (
        "GeneMark (GeneMark-ES/ET/EP+/ETP) carries an academic-only, non-commercial, "
        "no-redistribution license and is strictly excluded from KelpieGene. "
        "To run full BRAKER4 GeneMark rules, obtain a licensed GeneMark installation "
        "directly from Georgia Tech (http://topaz.gatech.edu/GeneMark/), install your "
        "license key at ~/.gm_key, and export GENEMARK_PATH=/path/to/genemark/bin. "
        "You can run --doctor, Snakemake DAG dry-runs (--dry-run), and AUGUSTUS-focused "
        "validation without GeneMark."
    )
    return GeneMarkStatus(
        available=available,
        license_boundary="strictly_external_academic_non_redistribution",
        gmes_petap_path=gmes_petap,
        gmetp_path=gmetp,
        gmhmme3_path=gmhmme3,
        gm_key_found=gm_key_path is not None,
        gm_key_location=gm_key_path,
        instructions=instructions,
    )


def generate_shim_dir(
    target_dir: Path,
    resolved_tools: Sequence[ResolvedTool],
    memory_budget_bytes: Optional[int] = None,
    include_posix_flock: bool = True,
) -> Path:
    """Create executable shims mapping upstream tool names to Kairyu binaries."""
    target_dir.mkdir(parents=True, exist_ok=True)
    budget_flag = format_size_flag(memory_budget_bytes) if memory_budget_bytes else None

    for tool in resolved_tools:
        if tool.source != "kairyu" or not tool.executable:
            continue
        shim_path = target_dir / tool.upstream_name
        lines = ["#!/usr/bin/env bash", "set -euo pipefail"]
        if budget_flag:
            lines.append(f"export KAIRYU_MEMORY_BUDGET={shlex.quote(budget_flag)}")
        if tool.memory_budget_env and budget_flag:
            lines.append(f'export {tool.memory_budget_env}="${{{tool.memory_budget_env}:-{budget_flag}}}"')

        if tool.supports_memory_budget and budget_flag:
            lines.extend(
                [
                    "has_budget=0",
                    'for arg in "$@"; do',
                    '  case "$arg" in',
                    '    --memory-budget|--memory-budget=*) has_budget=1 ;;',
                    "  esac",
                    "done",
                    'if [ "$has_budget" -eq 0 ]; then',
                    f'  exec {shlex.quote(tool.executable)} --memory-budget {shlex.quote(budget_flag)} "$@"',
                    "else",
                    f'  exec {shlex.quote(tool.executable)} "$@"',
                    "fi",
                ]
            )
        else:
            lines.append(f'exec {shlex.quote(tool.executable)} "$@"')

        shim_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        shim_path.chmod(shim_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    # Provide portable flock shim when host lacks flock (e.g. macOS)
    if include_posix_flock and shutil.which("flock") is None:
        flock_shim = target_dir / "flock"
        flock_code = """#!/usr/bin/env python3
import fcntl, sys

args = sys.argv[1:]
unlock = False
nonblock = False
shared = False
fd_arg = None
for a in args:
    if a in ("-u", "--unlock"):
        unlock = True
    elif a in ("-n", "--nonblock"):
        nonblock = True
    elif a in ("-s", "--shared"):
        shared = True
    elif a in ("-x", "--exclusive"):
        shared = False
    elif a.isdigit():
        fd_arg = int(a)

if fd_arg is None:
    sys.exit(0)

op = fcntl.LOCK_UN if unlock else (fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
if nonblock and not unlock:
    op |= fcntl.LOCK_NB
try:
    fcntl.flock(fd_arg, op)
except OSError:
    sys.exit(1)
"""
        flock_shim.write_text(flock_code, encoding="utf-8")
        flock_shim.chmod(flock_shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    return target_dir


def run_doctor(
    memory_budget: str = "auto",
    scratch_budget: str = "auto",
    scratch_dir: Optional[str] = None,
    kairyu_bin_dirs: Sequence[Path] = (),
    env: Optional[Mapping[str, str]] = None,
    home_dir: Optional[Path] = None,
    sanitize_paths: bool = True,
) -> Dict[str, object]:
    """Run full host, memory, scratch, Snakemake, Kairyu tool, and GeneMark audit."""
    plan: WorkflowResourcePlan = compute_workflow_budget(
        memory_budget=memory_budget,
        scratch_budget=scratch_budget,
        scratch_dir=scratch_dir,
    )
    resolved = resolve_tools(kairyu_bin_dirs=kairyu_bin_dirs, env=env)
    gm = check_genemark(env=env, home_dir=home_dir)

    env_path = (env if env is not None else os.environ).get("PATH", "")
    snakemake_bin = shutil.which("snakemake", path=env_path)
    snakemake_ver = None
    if snakemake_bin:
        try:
            snakemake_ver = subprocess.check_output(
                [snakemake_bin, "--version"], text=True, stderr=subprocess.DEVNULL
            ).strip()
        except (OSError, subprocess.SubprocessError):
            snakemake_ver = "unknown"

    def _fmt_path(p: Optional[str]) -> Optional[str]:
        return sanitize_display_path(p, home_dir=home_dir) if sanitize_paths else p

    tools_report = [
        {
            "upstream_name": t.upstream_name,
            "kairyu_name": t.kairyu_name,
            "role": t.role,
            "source": t.source,
            "executable": _fmt_path(t.executable),
            "arch": t.arch,
            "forwards_memory_budget": bool(t.source == "kairyu" and (t.supports_memory_budget or t.memory_budget_env)),
        }
        for t in resolved
    ]

    warnings: List[str] = []
    if not gm.available:
        warnings.append(
            "External GeneMark installation not found (doctor passes; full GeneMark-ES/ET/EP+/ETP rules require an externally licensed GeneMark install)."
        )
    if snakemake_bin is None:
        warnings.append("snakemake not found on PATH (install with pip/uv extra 'kelpiegene[workflow]' or snakemake==8.18.2).")

    plan_dict = plan.to_dict()
    if sanitize_paths:
        plan_dict["scratch"]["path"] = _fmt_path(plan.scratch.path)  # type: ignore[index]

    return {
        "package": "kelpiegene",
        "version": __version__,
        "upstream": {
            "name": UPSTREAM_NAME,
            "repo": UPSTREAM_REPO,
            "branch": UPSTREAM_BRANCH,
            "commit": UPSTREAM_COMMIT,
            "latest_tag": UPSTREAM_LATEST_TAG,
            "license": UPSTREAM_LICENSE,
        },
        "host": {
            "system": platform.system(),
            "machine": platform.machine(),
            "python_version": platform.python_version(),
            "logical_cpus": plan.logical_cpus,
            "flock_native": shutil.which("flock", path=env_path) is not None,
        },
        "resources": plan_dict,
        "snakemake": {
            "available": snakemake_bin is not None,
            "executable": _fmt_path(snakemake_bin),
            "version": snakemake_ver,
        },
        "genemark": {
            "available": gm.available,
            "license_boundary": gm.license_boundary,
            "gmes_petap": _fmt_path(gm.gmes_petap_path),
            "gmetp": _fmt_path(gm.gmetp_path),
            "gmhmme3": _fmt_path(gm.gmhmme3_path),
            "gm_key_found": gm.gm_key_found,
            "gm_key_location": _fmt_path(gm.gm_key_location),
            "instructions": gm.instructions,
        },
        "tools": tools_report,
        "warnings": warnings,
        "status": "ok",
    }
