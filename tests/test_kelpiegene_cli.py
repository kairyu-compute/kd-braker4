"""Comprehensive tests for KelpieGene CLI, memory budgets, Kairyu shims, GeneMark gating, and Snakemake DAG dry-runs."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from kelpiegene import UPSTREAM_COMMIT, UPSTREAM_LICENSE, UPSTREAM_REPO, __version__
from kelpiegene.cli import main as cli_main
from kelpiegene.memory import (
    GIB,
    MIB,
    HostMemory,
    classify_memory_tier,
    compute_workflow_budget,
    detect_linux_memory_in,
    parse_memory_size,
    render_env_overrides,
    render_snakemake_profile_yaml,
)
from kelpiegene.tools import check_genemark, generate_shim_dir, resolve_tools, run_doctor


def _make_exec(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def test_parse_memory_size_units_and_validation() -> None:
    assert parse_memory_size("512M") == 512 * MIB
    assert parse_memory_size("4G") == 4 * GIB
    assert parse_memory_size("1.5GiB") == int(1.5 * GIB)
    assert parse_memory_size(str(16 * MIB)) == 16 * MIB
    with pytest.raises(ValueError):
        parse_memory_size("1M")
    with pytest.raises(ValueError):
        parse_memory_size("not-a-size")
    with pytest.raises(ValueError):
        parse_memory_size("512Q")


def test_linux_cgroup_v2_and_v1_detection(tmp_path: Path) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(
        "MemTotal:       67108864 kB\nMemFree:         4194304 kB\nMemAvailable:   33554432 kB\n",
        encoding="utf-8",
    )
    self_cg = tmp_path / "self_cgroup"
    self_cg.write_text("0::/kubepods/pod42\n4:memory:/docker/c1\n", encoding="utf-8")

    cg_root = tmp_path / "cgroup"
    cg_sub = cg_root / "kubepods" / "pod42"
    cg_sub.mkdir(parents=True)
    (cg_root / "memory" / "docker" / "c1").mkdir(parents=True)

    (cg_root / "memory.max").write_text(f"{8 * GIB}\n", encoding="utf-8")
    (cg_sub / "memory.max").write_text(f"{4 * GIB}\n", encoding="utf-8")
    (cg_sub / "memory.current").write_text(f"{1536 * MIB}\n", encoding="utf-8")

    hm = detect_linux_memory_in(meminfo, self_cg, cg_root)
    assert hm is not None
    assert hm.total_bytes == 4 * GIB
    assert hm.available_bytes == 2560 * MIB
    assert hm.cgroup_limit_bytes == 4 * GIB

    # Tighter cgroup v1 limit (2 GiB, 512 MiB used -> 1.5 GiB available) wins
    (cg_root / "memory" / "docker" / "c1" / "memory.limit_in_bytes").write_text(
        f"{2 * GIB}\n", encoding="utf-8"
    )
    (cg_root / "memory" / "docker" / "c1" / "memory.usage_in_bytes").write_text(
        f"{512 * MIB}\n", encoding="utf-8"
    )
    hm_v1 = detect_linux_memory_in(meminfo, self_cg, cg_root)
    assert hm_v1 is not None
    assert hm_v1.total_bytes == 2 * GIB
    assert hm_v1.available_bytes == 1536 * MIB
    assert hm_v1.cgroup_limit_bytes == 2 * GIB


def test_memory_budget_clamping_and_profile_generation(tmp_path: Path) -> None:
    host_64 = HostMemory(total_bytes=64 * GIB, available_bytes=48 * GIB, cgroup_limit_bytes=None)

    plan_512m = compute_workflow_budget(
        host=host_64, cpus=16, memory_budget="512M", scratch_dir=str(tmp_path)
    )
    assert plan_512m.tier == "8GiB"
    assert plan_512m.mem_mb == 512
    assert plan_512m.safe_cores <= 2
    assert plan_512m.single_thread_min_mem_mb <= 512
    assert plan_512m.augustus_chunksize == 1_000_000
    assert plan_512m.use_dev_shm is False

    plan_4g = compute_workflow_budget(
        host=host_64, cpus=16, memory_budget="4G", scratch_dir=str(tmp_path)
    )
    assert plan_4g.tier == "8GiB"
    assert plan_4g.mem_mb == 4096
    assert plan_4g.safe_cores <= 4
    assert plan_4g.single_thread_min_mem_mb == 1024

    host_8 = HostMemory(total_bytes=8 * GIB, available_bytes=4 * GIB, cgroup_limit_bytes=8 * GIB)
    plan_auto_8 = compute_workflow_budget(
        host=host_8, cpus=12, memory_budget="auto", scratch_dir=str(tmp_path)
    )
    assert plan_auto_8.tier == "8GiB"
    assert plan_auto_8.budget_mode == "enforced"
    assert plan_auto_8.safe_cores <= 4
    assert plan_auto_8.mem_mb <= 4096

    yaml_text = render_snakemake_profile_yaml(plan_4g)
    assert "cores: 4" in yaml_text
    assert "mem_mb=4096" in yaml_text
    assert "run_augustus_hints:mem_mb=4096" in yaml_text

    env_map = render_env_overrides(plan_4g)
    assert env_map["BRAKER4_CPUS_PER_TASK"] == "4"
    assert env_map["BRAKER4_MEM_OF_NODE"] == "4096"
    assert env_map["BRAKER4_USE_DEV_SHM"] == "0"
    assert env_map["KAIRYU_MEMORY_BUDGET"] == "4G"


def test_kairyu_tool_binding_and_shim_dispatch(tmp_path: Path) -> None:
    kairyu_dir = tmp_path / "kairyu_bin"
    upstream_dir = tmp_path / "upstream_bin"

    _make_exec(kairyu_dir / "vizslaprot", "#!/usr/bin/env bash\necho \"VIZSLAPROT:$*\"\n")
    _make_exec(kairyu_dir / "briardgene", "#!/usr/bin/env bash\necho \"BRIARDGENE:$*\"\n")
    _make_exec(kairyu_dir / "sheltiebed", "#!/usr/bin/env bash\necho \"SHELTIEBED:$SHELTIEBED_MEMORY_BUDGET:$*\"\n")
    _make_exec(upstream_dir / "samtools", "#!/usr/bin/env bash\necho \"UPSTREAM_SAMTOOLS:$*\"\n")

    env = {"PATH": str(upstream_dir)}
    resolved = resolve_tools(kairyu_bin_dirs=[kairyu_dir], env=env)
    by_name = {t.upstream_name: t for t in resolved}
    assert by_name["miniprot"].source == "kairyu"
    assert by_name["augustus"].source == "kairyu"
    assert by_name["bedtools"].source == "kairyu"
    assert by_name["samtools"].source == "upstream"
    assert by_name["RepeatMasker"].source == "missing"

    shim_dir = tmp_path / "shims"
    generate_shim_dir(shim_dir, resolved, memory_budget_bytes=512 * MIB, include_posix_flock=True)

    # miniprot shim forwards --memory-budget 512M automatically
    out_mp = subprocess.check_output([str(shim_dir / "miniprot"), "-t", "2"], text=True).strip()
    assert out_mp == "VIZSLAPROT:--memory-budget 512M -t 2"

    # Explicit caller --memory-budget is preserved without duplication
    out_mp2 = subprocess.check_output(
        [str(shim_dir / "miniprot"), "--memory-budget", "1G", "-t", "2"], text=True
    ).strip()
    assert out_mp2 == "VIZSLAPROT:--memory-budget 1G -t 2"

    # bedtools shim sets SHELTIEBED_MEMORY_BUDGET
    out_bt = subprocess.check_output([str(shim_dir / "bedtools"), "intersect"], text=True).strip()
    assert out_bt == "SHELTIEBED:512M:intersect"

    # augustus shim dispatches to briardgene
    out_aug = subprocess.check_output([str(shim_dir / "augustus"), "--version"], text=True).strip()
    assert out_aug == "BRIARDGENE:--version"


def test_genemark_preflight_missing_and_present(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    empty_home = tmp_path / "home_missing"
    empty_home.mkdir()
    gm_missing = check_genemark(env={"PATH": ""}, home_dir=empty_home)
    assert gm_missing.available is False
    assert gm_missing.gm_key_found is False
    assert "strictly_external" in gm_missing.license_boundary
    assert "GENEMARK_PATH" in gm_missing.instructions

    # Mocked external licensed GeneMark directory + key
    gm_dir = tmp_path / "ext_genemark"
    _make_exec(gm_dir / "gmes_petap.pl", "#!/usr/bin/env perl\nprint \"ok\\n\";\n")
    _make_exec(gm_dir / "gmhmme3", "#!/usr/bin/env bash\necho ok\n")
    present_home = tmp_path / "home_present"
    present_home.mkdir()
    (present_home / ".gm_key").write_text("mock-external-key-for-test\n", encoding="utf-8")

    gm_ok = check_genemark(
        env={"PATH": "", "GENEMARK_PATH": str(gm_dir)},
        home_dir=present_home,
    )
    assert gm_ok.available is True
    assert gm_ok.gm_key_found is True
    assert gm_ok.gmes_petap_path is not None

    # Doctor succeeds even when GeneMark is absent
    doc = run_doctor(memory_budget="4G", env={"PATH": ""}, home_dir=empty_home)
    assert doc["status"] == "ok"
    assert doc["genemark"]["available"] is False
    assert any("GeneMark" in w for w in doc["warnings"])

    # CLI run without --dry-run or --genemark-free refuses cleanly with code 2
    cfg = tmp_path / "config.ini"
    cfg.write_text("[paths]\nsamples_file = samples.csv\n", encoding="utf-8")
    rc = cli_main(["run", "--config", str(cfg), "--memory-budget", "512M"])
    captured = capsys.readouterr()
    assert rc == 2
    assert "External GeneMark" in captured.err


def test_cli_doctor_json_and_plan_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = cli_main(["--doctor", "--json", "--memory-budget", "512M"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["package"] == "kelpiegene"
    assert payload["version"] == __version__
    assert payload["upstream"]["commit"] == UPSTREAM_COMMIT
    assert payload["upstream"]["license"] == UPSTREAM_LICENSE
    assert payload["resources"]["mem_mb"] == 512
    assert payload["resources"]["safe_cores"] <= 2

    cfg = tmp_path / "config.ini"
    cfg.write_text("[paths]\nsamples_file = samples.csv\n", encoding="utf-8")
    prof_dir = tmp_path / "prof"
    shim_dir = tmp_path / "shims"
    rc_plan = cli_main(
        [
            "plan",
            "--config",
            str(cfg),
            "--profile-dir",
            str(prof_dir),
            "--shim-dir",
            str(shim_dir),
            "--memory-budget",
            "4G",
            "--json",
        ]
    )
    assert rc_plan == 0
    plan_payload = json.loads(capsys.readouterr().out)
    assert (prof_dir / "config.yaml").is_file()
    assert (prof_dir / "kelpiegene_env.json").is_file()
    assert plan_payload["resources"]["mem_mb"] == 4096


@pytest.mark.skipif(shutil.which("snakemake") is None, reason="snakemake not on PATH")
def test_real_snakemake_dag_dry_run_ep_and_es(tmp_path: Path) -> None:
    """Run an actual Snakemake DAG dry-run against BRAKER4's real Snakefile via KelpieGene."""
    genome = tmp_path / "genome_masked.fa"
    genome.write_text(">chr1\n" + ("ACGTACGTACGT" * 1000) + "\n", encoding="utf-8")
    proteins = tmp_path / "proteins.faa"
    proteins.write_text(">prot1\n" + ("MKTAYIAKQRQISFVKSHFSRQ" * 10) + "\n", encoding="utf-8")

    # EP mode (pre-masked genome + proteins)
    ep_dir = tmp_path / "ep_run"
    ep_dir.mkdir()
    (ep_dir / "samples.csv").write_text(
        "sample_name,genome,genome_masked,protein_fasta,bam_files,fastq_r1,fastq_r2,sra_ids,"
        "varus_genus,varus_species,isoseq_bam,isoseq_fastq,busco_lineage,reference_gtf\n"
        f"canidae_ep,{genome},{genome},{proteins},,,,,,,,,eukaryota_odb12,\n",
        encoding="utf-8",
    )
    ep_cfg = ep_dir / "config.ini"
    ep_cfg.write_text(
        "[paths]\n"
        f"samples_file = {ep_dir / 'samples.csv'}\n"
        f"augustus_config_path = {ep_dir / 'augustus_config'}\n"
        "[PARAMS]\n"
        "skip_busco = 1\n"
        "run_omark = 0\n"
        "run_ncrna = 0\n"
        "skip_optimize_augustus = 1\n"
        "auto_mode_fallback = 0\n"
        "[SLURM_ARGS]\n"
        "cpus_per_task = 4\n"
        "mem_of_node = 4096\n"
        "max_runtime = 60\n",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "bin" / "kelpiegene"),
            "plan",
            "--config",
            str(ep_cfg),
            "--workdir",
            str(ep_dir),
            "--memory-budget",
            "4G",
            "--scratch-dir",
            str(tmp_path),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    combined = proc.stdout + proc.stderr
    assert "Building DAG of jobs" in combined
    assert "run_augustus_hints" in combined
    assert "run_prothint" in combined
    assert "collect_results" in combined

    # ES mode (unmasked genome only -> includes run_masking + run_genemark_es + AUGUSTUS)
    es_dir = tmp_path / "es_run"
    es_dir.mkdir()
    (es_dir / "samples.csv").write_text(
        "sample_name,genome,genome_masked,protein_fasta,bam_files,fastq_r1,fastq_r2,sra_ids,"
        "varus_genus,varus_species,isoseq_bam,isoseq_fastq,busco_lineage,reference_gtf\n"
        f"canidae_es,{genome},,,,,,,,,,,eukaryota_odb12,\n",
        encoding="utf-8",
    )
    es_cfg = es_dir / "config.ini"
    es_cfg.write_text(
        "[paths]\n"
        f"samples_file = {es_dir / 'samples.csv'}\n"
        f"augustus_config_path = {es_dir / 'augustus_config'}\n"
        "[PARAMS]\n"
        "skip_busco = 1\n"
        "run_omark = 0\n"
        "run_ncrna = 0\n"
        "skip_optimize_augustus = 1\n"
        "auto_mode_fallback = 0\n"
        "[SLURM_ARGS]\n"
        "cpus_per_task = 2\n"
        "mem_of_node = 512\n"
        "max_runtime = 60\n",
        encoding="utf-8",
    )
    proc_es = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "bin" / "kelpiegene"),
            "plan",
            "--config",
            str(es_cfg),
            "--workdir",
            str(es_dir),
            "--memory-budget",
            "512M",
            "--scratch-dir",
            str(tmp_path),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_es.returncode == 0, f"STDOUT:\n{proc_es.stdout}\nSTDERR:\n{proc_es.stderr}"
    combined_es = proc_es.stdout + proc_es.stderr
    assert "Building DAG of jobs" in combined_es
    assert "run_masking" in combined_es
    assert "run_augustus_hints" in combined_es


def test_kd_prefixed_sibling_resolution_and_invalid_memory_budget_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    kd_dir = tmp_path / "kd_only_bin"
    legacy_dir = tmp_path / "legacy_bin"
    for name in (
        "kd-augustus",
        "kd-miniprot",
        "kd-gffread",
        "kd-samtools",
        "kd-bedtools",
        "kd-repeatmasker",
        "kd-repeatmodeler",
        "kd-trf",
        "kd-minimap2",
    ):
        _make_exec(kd_dir / name, "#!/usr/bin/env bash\necho ok\n")
    _make_exec(legacy_dir / "whippetmap", "#!/usr/bin/env bash\necho legacy\n")

    # kd-* names resolve cleanly on a kd-only PATH and take precedence over legacy names
    resolved = resolve_tools(env={"PATH": f"{kd_dir}{os.pathsep}{legacy_dir}"})
    by_name = {t.upstream_name: t for t in resolved}
    for up, kd_bin in (
        ("augustus", "kd-augustus"),
        ("miniprot", "kd-miniprot"),
        ("gffread", "kd-gffread"),
        ("samtools", "kd-samtools"),
        ("bedtools", "kd-bedtools"),
        ("RepeatMasker", "kd-repeatmasker"),
        ("RepeatModeler", "kd-repeatmodeler"),
        ("trf", "kd-trf"),
        ("minimap2", "kd-minimap2"),
    ):
        assert by_name[up].source == "kairyu"
        assert by_name[up].executable is not None
        assert Path(by_name[up].executable).name == kd_bin

    # Invalid --memory-budget exits 2 with a clean stderr error and zero traceback
    for bad_argv in (
        ["--memory-budget", "bogus_xyz", "--doctor"],
        ["--memory-budget", "bogus_xyz"],
    ):
        rc = cli_main(bad_argv)
        captured = capsys.readouterr()
        assert rc == 2
        assert "Traceback" not in captured.err
        assert "ERROR" in captured.err
