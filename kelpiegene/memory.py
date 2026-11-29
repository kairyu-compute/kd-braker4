"""Host/cgroup memory detection, scratch budgets, and Snakemake profile generation."""

from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, Optional, Tuple

KIB = 1024
MIB = 1024 * KIB
GIB = 1024 * MIB
TIB = 1024 * GIB

MIN_BUDGET_BYTES = 4 * MIB

_SIZE_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([a-zA-Z]*)\s*$")
_UNIT_MULTIPLIERS = {
    "": 1,
    "b": 1,
    "k": KIB,
    "kb": KIB,
    "kib": KIB,
    "m": MIB,
    "mb": MIB,
    "mib": MIB,
    "g": GIB,
    "gb": GIB,
    "gib": GIB,
    "t": TIB,
    "tb": TIB,
    "tib": TIB,
}


@dataclass(frozen=True)
class HostMemory:
    total_bytes: int
    available_bytes: int
    cgroup_limit_bytes: Optional[int] = None


@dataclass(frozen=True)
class ScratchSpace:
    path: str
    total_bytes: int
    free_bytes: int
    effective_budget_bytes: int
    tmp_need_gb: int


@dataclass(frozen=True)
class WorkflowResourcePlan:
    host: HostMemory
    tier: str
    budget_mode: str
    requested_memory_budget: str
    effective_memory_bytes: int
    mem_mb: int
    single_thread_min_mem_mb: int
    logical_cpus: int
    safe_cores: int
    scratch: ScratchSpace
    disk_mb: int
    use_dev_shm: bool
    augustus_chunksize: int
    augustus_overlap: int
    per_rule_mem_mb: Dict[str, int]

    def to_dict(self) -> Dict[str, object]:
        return asdict(self)


def parse_memory_size(raw: str) -> int:
    """Parse a human-readable size (e.g. '512M', '4G', '1.5GiB', '1048576') into bytes."""
    if not isinstance(raw, str):
        raise ValueError(f"memory size must be a string, got {type(raw).__name__}")
    m = _SIZE_RE.match(raw)
    if not m:
        raise ValueError(f"invalid memory size: {raw!r}")
    value = float(m.group(1))
    unit = m.group(2).lower()
    if unit not in _UNIT_MULTIPLIERS:
        raise ValueError(f"unknown memory size unit {unit!r} in {raw!r}")
    total = int(value * _UNIT_MULTIPLIERS[unit])
    if total < MIN_BUDGET_BYTES:
        raise ValueError(
            f"memory budget {total} bytes is smaller than minimum {MIN_BUDGET_BYTES} bytes (4 MiB)"
        )
    return total


def format_size_flag(num_bytes: int) -> str:
    """Format byte count into a compact CLI size token like '512M' or '4G'."""
    if num_bytes >= GIB and num_bytes % GIB == 0:
        return f"{num_bytes // GIB}G"
    mib = max(1, num_bytes // MIB)
    return f"{mib}M"


def parse_proc_meminfo(content: str) -> Optional[Tuple[int, int]]:
    """Parse Linux /proc/meminfo text into (total_bytes, available_bytes)."""
    vals: Dict[str, int] = {}
    for line in content.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        key = parts[0]
        if key in ("MemTotal:", "MemAvailable:", "MemFree:", "Buffers:", "Cached:"):
            try:
                vals[key] = int(parts[1])
            except ValueError:
                continue
    if "MemTotal:" not in vals:
        return None
    total = vals["MemTotal:"] * KIB
    if "MemAvailable:" in vals:
        avail_kb = vals["MemAvailable:"]
    else:
        avail_kb = vals.get("MemFree:", 0) + vals.get("Buffers:", 0) + vals.get("Cached:", 0)
    avail = min(avail_kb * KIB, total)
    return (total, avail)


def parse_cgroup_limit_text(text: str, host_total: int) -> Optional[int]:
    """Parse a Linux cgroup v2/v1 memory ceiling text file."""
    trimmed = text.strip()
    if not trimmed or trimmed.lower() == "max":
        return None
    try:
        val = int(trimmed)
    except ValueError:
        return None
    if val <= 0 or val >= (1 << 60) or (host_total > 0 and val >= host_total):
        return None
    return val


def apply_cgroup_limits(
    host_total: int,
    host_avail: int,
    cgroup_limit: Optional[int],
    cgroup_current: Optional[int],
) -> HostMemory:
    if cgroup_limit is not None:
        eff_total = min(host_total, cgroup_limit)
        if cgroup_current is not None:
            eff_avail = min(host_avail, max(0, cgroup_limit - cgroup_current), eff_total)
        else:
            eff_avail = min(host_avail, eff_total)
        return HostMemory(
            total_bytes=eff_total,
            available_bytes=eff_avail,
            cgroup_limit_bytes=cgroup_limit,
        )
    return HostMemory(
        total_bytes=host_total,
        available_bytes=min(host_avail, host_total),
        cgroup_limit_bytes=None,
    )


def detect_linux_memory_in(
    proc_meminfo: Path,
    proc_self_cgroup: Path,
    cgroup_root: Path,
) -> Optional[HostMemory]:
    """Detect Linux memory from configurable /proc and /sys/fs/cgroup paths."""
    try:
        meminfo_text = proc_meminfo.read_text(encoding="utf-8")
    except OSError:
        return None
    parsed = parse_proc_meminfo(meminfo_text)
    if parsed is None:
        return None
    host_total, host_avail = parsed

    v2_dirs = []
    v1_dirs = []
    try:
        cg_text = proc_self_cgroup.read_text(encoding="utf-8")
    except OSError:
        cg_text = ""

    for line in cg_text.splitlines():
        if line.startswith("0::"):
            rel = line[3:].strip().lstrip("/")
            if rel:
                cur = cgroup_root / rel
                while True:
                    v2_dirs.append(cur)
                    if cur == cgroup_root or cur.parent == cur:
                        break
                    cur = cur.parent
        else:
            fields = line.split(":", 2)
            if len(fields) == 3:
                controllers = fields[1].split(",")
                rel = fields[2].strip().lstrip("/")
                if "memory" in controllers and rel:
                    v1_base = cgroup_root / "memory"
                    cur = v1_base / rel
                    while True:
                        v1_dirs.append(cur)
                        if cur == v1_base or cur.parent == cur:
                            break
                        cur = cur.parent

    if cgroup_root not in v2_dirs:
        v2_dirs.append(cgroup_root)
    v1_root = cgroup_root / "memory"
    if v1_root not in v1_dirs:
        v1_dirs.append(v1_root)

    tightest_limit: Optional[int] = None
    matching_current: Optional[int] = None

    for d in v2_dirs:
        try:
            lim_txt = (d / "memory.max").read_text(encoding="utf-8")
        except OSError:
            continue
        lim = parse_cgroup_limit_text(lim_txt, host_total)
        if lim is not None and (tightest_limit is None or lim < tightest_limit):
            tightest_limit = lim
            try:
                matching_current = int((d / "memory.current").read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                matching_current = None

    for d in v1_dirs:
        try:
            lim_txt = (d / "memory.limit_in_bytes").read_text(encoding="utf-8")
        except OSError:
            continue
        lim = parse_cgroup_limit_text(lim_txt, host_total)
        if lim is not None and (tightest_limit is None or lim < tightest_limit):
            tightest_limit = lim
            try:
                matching_current = int(
                    (d / "memory.usage_in_bytes").read_text(encoding="utf-8").strip()
                )
            except (OSError, ValueError):
                matching_current = None

    return apply_cgroup_limits(host_total, host_avail, tightest_limit, matching_current)


def detect_macos_memory() -> HostMemory:
    """Detect physical and estimated available memory on macOS via sysctl and vm_stat."""
    total_bytes = 8 * GIB
    try:
        out = subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True).strip()
        parsed_total = int(out)
        if parsed_total > 0:
            total_bytes = parsed_total
    except (OSError, ValueError, subprocess.SubprocessError):
        pass

    avail_bytes = total_bytes // 2
    try:
        vm_out = subprocess.check_output(["vm_stat"], text=True)
        page_size = 16384
        first_line = vm_out.splitlines()[0] if vm_out else ""
        m_page = re.search(r"page size of (\d+) bytes", first_line)
        if m_page:
            page_size = int(m_page.group(1))
        counts = {}
        for line in vm_out.splitlines()[1:]:
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            digits = re.sub(r"[^0-9]", "", v)
            if digits:
                counts[k.strip()] = int(digits)
        avail_pages = (
            counts.get("Pages free", 0)
            + counts.get("Pages inactive", 0)
            + counts.get("Pages speculative", 0)
        )
        if avail_pages > 0:
            avail_bytes = min(avail_pages * page_size, total_bytes)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass

    return HostMemory(total_bytes=total_bytes, available_bytes=avail_bytes, cgroup_limit_bytes=None)


def detect_host_memory() -> HostMemory:
    sys_name = platform.system().lower()
    if sys_name == "darwin":
        return detect_macos_memory()
    if sys_name == "linux":
        detected = detect_linux_memory_in(
            Path("/proc/meminfo"),
            Path("/proc/self/cgroup"),
            Path("/sys/fs/cgroup"),
        )
        if detected is not None:
            return detected
    return HostMemory(total_bytes=8 * GIB, available_bytes=2 * GIB, cgroup_limit_bytes=None)


def classify_memory_tier(host: HostMemory, explicit_budget_bytes: Optional[int]) -> str:
    """Classify memory tier matching Kairyu Core kairyu-mem-budget."""
    eff_total = min(explicit_budget_bytes, host.total_bytes) if explicit_budget_bytes else host.total_bytes
    eff_avail = min(explicit_budget_bytes, host.available_bytes) if explicit_budget_bytes else host.available_bytes
    if eff_total <= 8 * GIB or eff_avail <= 2 * GIB:
        return "8GiB"
    if eff_total <= 16 * GIB or eff_avail <= 6 * GIB:
        return "16GiB"
    if eff_total <= 32 * GIB or eff_avail <= 12 * GIB:
        return "32GiB"
    return "64GiB+"


def detect_scratch_space(
    scratch_dir: Optional[str] = None,
    scratch_budget: str = "auto",
) -> ScratchSpace:
    chosen = scratch_dir or os.environ.get("TMPDIR") or tempfile.gettempdir()
    path_obj = Path(chosen)
    probe = path_obj
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    usage = shutil.disk_usage(probe)
    if scratch_budget.strip().lower() == "auto":
        # Conservative cap: 60% of currently free scratch space, bounded to at least 256 MiB if free allows.
        eff = min(usage.free, max(min(256 * MIB, usage.free), int(usage.free * 0.60)))
    else:
        req = parse_memory_size(scratch_budget)
        eff = min(req, usage.free) if usage.free > 0 else req
    tmp_need_gb = max(1, min(5, eff // GIB)) if eff >= GIB else 0
    return ScratchSpace(
        path=str(path_obj),
        total_bytes=usage.total,
        free_bytes=usage.free,
        effective_budget_bytes=eff,
        tmp_need_gb=tmp_need_gb,
    )


def compute_workflow_budget(
    host: Optional[HostMemory] = None,
    cpus: Optional[int] = None,
    memory_budget: str = "auto",
    scratch_budget: str = "auto",
    scratch_dir: Optional[str] = None,
    max_cores: Optional[int] = None,
) -> WorkflowResourcePlan:
    """Compute conservative Snakemake memory, CPU, and scratch caps."""
    host_mem = host if host is not None else detect_host_memory()
    logical_cpus = max(1, cpus if cpus is not None else (os.cpu_count() or 2))

    raw_budget = memory_budget.strip() if memory_budget else "auto"
    explicit_bytes: Optional[int] = None
    if raw_budget.lower() != "auto":
        explicit_bytes = parse_memory_size(raw_budget)

    tier = classify_memory_tier(host_mem, explicit_bytes)
    budget_mode = "enforced" if host_mem.cgroup_limit_bytes is not None else "advisory"

    # Conservative auto RAM cap: 50% of available RAM (max 75% of total on 8-16 GiB tiers).
    auto_bytes = max(min(256 * MIB, host_mem.total_bytes), host_mem.available_bytes // 2)
    if tier in ("8GiB", "16GiB"):
        auto_bytes = min(auto_bytes, (host_mem.total_bytes * 65) // 100)
    effective_memory_bytes = (
        min(explicit_bytes, host_mem.total_bytes) if explicit_bytes is not None else auto_bytes
    )
    if explicit_bytes is not None and explicit_bytes < host_mem.total_bytes:
        effective_memory_bytes = explicit_bytes

    mem_mb = max(64, effective_memory_bytes // MIB)

    tier_caps = {
        "8GiB": (4, 1_000_000, 250_000, 1024),
        "16GiB": (6, 2_000_000, 500_000, 2048),
        "32GiB": (8, 3_000_000, 500_000, 4096),
        "64GiB+": (16, 3_000_000, 500_000, 8000),
    }
    tier_cores, chunksize, overlap, single_min = tier_caps[tier]
    if explicit_bytes is not None:
        if explicit_bytes <= 512 * MIB:
            tier_cores = min(tier_cores, 2)
        elif explicit_bytes <= 2 * GIB:
            tier_cores = min(tier_cores, 4)

    safe_cores = max(1, min(logical_cpus, tier_cores))
    if max_cores is not None and max_cores > 0:
        safe_cores = min(safe_cores, max_cores)

    single_thread_min_mem_mb = min(single_min, mem_mb)

    scratch = detect_scratch_space(scratch_dir=scratch_dir, scratch_budget=scratch_budget)
    disk_mb = max(256, scratch.effective_budget_bytes // MIB)
    use_dev_shm = False  # Disabled on macOS and conservative 8-16 GiB hosts to avoid RAM-disk pressure

    per_rule_mem_mb = {
        "run_masking": mem_mb,
        "minimap2_isoseq_align": min(mem_mb, max(single_thread_min_mem_mb, int(mem_mb * 0.75))),
        "run_augustus_hints": mem_mb,
        "run_augustus_hints_iter2": mem_mb,
        "check_bam_sorted": min(mem_mb, max(single_thread_min_mem_mb, int(mem_mb * 0.50))),
        "run_compleasm": min(mem_mb, max(single_thread_min_mem_mb, int(mem_mb * 0.65))),
        "run_busco": min(mem_mb, max(single_thread_min_mem_mb, int(mem_mb * 0.75))),
        "run_tsebra": min(mem_mb, max(single_thread_min_mem_mb, int(mem_mb * 0.50))),
    }

    return WorkflowResourcePlan(
        host=host_mem,
        tier=tier,
        budget_mode=budget_mode,
        requested_memory_budget=raw_budget,
        effective_memory_bytes=effective_memory_bytes,
        mem_mb=mem_mb,
        single_thread_min_mem_mb=single_thread_min_mem_mb,
        logical_cpus=logical_cpus,
        safe_cores=safe_cores,
        scratch=scratch,
        disk_mb=disk_mb,
        use_dev_shm=use_dev_shm,
        augustus_chunksize=chunksize,
        augustus_overlap=overlap,
        per_rule_mem_mb=per_rule_mem_mb,
    )


def render_snakemake_profile_yaml(plan: WorkflowResourcePlan) -> str:
    """Render a Snakemake 8 profile config.yaml enforcing Kairyu resource budgets."""
    lines = [
        "# Generated by KelpieGene (Kairyu Bio resource-bounded Snakemake profile)",
        f"cores: {plan.safe_cores}",
        "printshellcmds: true",
        "rerun-incomplete: true",
        "resources:",
        f"  - mem_mb={plan.mem_mb}",
        f"  - disk_mb={plan.disk_mb}",
        "set-resources:",
    ]
    for rule_name, rule_mem in plan.per_rule_mem_mb.items():
        lines.append(f"  - {rule_name}:mem_mb={rule_mem}")
        lines.append(f"  - {rule_name}:disk_mb={plan.disk_mb}")
    return "\n".join(lines) + "\n"


def render_env_overrides(plan: WorkflowResourcePlan) -> Dict[str, str]:
    """Render BRAKER4 and Kairyu environment overrides matching the resource plan."""
    return {
        "BRAKER4_CPUS_PER_TASK": str(plan.safe_cores),
        "BRAKER4_MEM_OF_NODE": str(plan.mem_mb),
        "BRAKER4_SINGLE_THREAD_MIN_MEM_MB": str(plan.single_thread_min_mem_mb),
        "BRAKER4_USE_DEV_SHM": "1" if plan.use_dev_shm else "0",
        "BRAKER4_AUGUSTUS_CHUNKSIZE": str(plan.augustus_chunksize),
        "BRAKER4_AUGUSTUS_OVERLAP": str(plan.augustus_overlap),
        "BRAKER4_TMP_DIR": plan.scratch.path,
        "BRAKER4_TMP_NEED_GB": str(plan.scratch.tmp_need_gb),
        "KAIRYU_MEMORY_BUDGET": format_size_flag(plan.effective_memory_bytes),
    }
